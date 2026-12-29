"""Серверный движок вкусов — зеркало мобильного ML (ml_service + ml_store).

Мобилу не трогаем: сюда прилетают события/оценки (POST events/rate), а сервер
считает ТОЧНО по тем же формулам и отдаёт профиль для веба и обмена:

  Track score (mobile calculateTrackScore + инкрементные правила):
    like=true  → +100            (Favorite)
    like=false → -100            (TrackDislike)
    play (PlayHistory) → +10
    complete → +15               (бонус за >90%, как completedBonus)
    replay → +50, seek_back → +30, abandon → -8
    skip: ранний (<30с) → -15, иначе → -5   (позиция из PlayEvent)
    skipCount>1 → дополнительно -skipCount*10
  Profile weights (mobile rateSong/seekBack/abandon):
    Favorite → artist +1.0, genre +1.0
    Dislike  → artist -0.5, genre -0.3
    seek_back → +0.3/+0.2 ; abandon → -0.2/-0.1
  Правила:
    3 скипа трека → автодизлайк (source=skip3): трек вылетает из кандидатов,
        но артист не режется — скипаются часто волны «не под настроение»
    3 ЯВНЫХ дизлайка треков артиста (rate/events/синк) → автобан (reason=auto3)
    ручной разбан = надгробие: автобан и старые списки устройств его не
        воскрешают; ручной бан надгробие снимает
    banned/disliked исключаются из cold-start (см. ml.cold_start_playlist)
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.db.models import ArtistBan, Favorite, PlayEvent, PlayHistory, TasteArm, Track, TrackDislike, TrackTimeStat

logger = get_logger("taste")

ACTIONS = ("play", "complete", "skip", "replay", "seek_back", "abandon")

# Point 1 telemetry helpers. All additive fields are optional; old clients keep working.
def _pick(mapping: dict, *names: str, default: Any = None) -> Any:
    for name in names:
        value = mapping.get(name)
        if value is not None:
            return value
    return default


def _to_float(value: Any, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    try:
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return default
        return number
    except (TypeError, ValueError):
        return default


def _str(value: Any, max_len: int = 128) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_len] or None


def _event_seconds(event: dict, *names: str) -> float | None:
    value = _pick(event, *names)
    return _to_float(value)


def _event_timestamp(event: dict) -> datetime | None:
    value = _pick(event, "event_timestamp", "eventTimestamp", "timestamp", "occurred_at", "occurredAt", "created_at", "createdAt")
    return _parse_dt(value)


_SENSITIVE_EVENT_KEY_RE = re.compile(
    r"(authorization|oauth|cookie|token|secret|password|passwd|api.?key|private.?key|csrf|xsrf|"
    r"sec.?websocket.?protocol|x.?yandex.*|signature|sign$|download.*key|key$|url$|urls$|signed.*url)",
    re.I,
)


def _scrub_event(value: Any, key: str = "", depth: int = 0) -> Any:
    """Keep an extra diagnostic copy, but don't persist obvious secrets."""
    if depth > 8:
        return None
    if key and _SENSITIVE_EVENT_KEY_RE.search(str(key)):
        return None
    if isinstance(value, dict):
        return {
            str(k): _scrub_event(v, str(k), depth + 1)
            for k, v in list(value.items())[:200]
            if k and not _SENSITIVE_EVENT_KEY_RE.search(str(k))
        }
    if isinstance(value, list):
        return [_scrub_event(item, key, depth + 1) for item in value[:100]]
    return value


def _feedback_provenance(event: dict) -> dict:
    """Shared optional fields for recommendation outcomes (explicit ratings included)."""
    track_duration_sec = _event_seconds(
        event, "track_duration_sec", "track_duration", "trackDuration",
        "trackLength", "trackLengthSeconds", "duration_sec", "duration",
    )
    return {
        "listened_seconds": _event_seconds(
            event, "listened_seconds", "listenedSeconds", "totalPlayedSeconds",
            "total_played_seconds", "played_seconds", "playedSeconds",
        ),
        "end_position_sec": _event_seconds(
            event, "end_position_sec", "end_position", "endPosition",
            "endPositionSeconds", "end_position_seconds",
        ),
        "track_duration_sec": track_duration_sec,
        "change_reason": _str(_pick(event, "change_reason", "changeReason", "changed_reason")),
        "event_id": _str(_pick(event, "event_id", "eventId", "id")),
        "play_id": _str(_pick(event, "play_id", "playId")),
        "session_id": _str(_pick(event, "session_id", "sessionId")),
        "radio_session_id": _str(_pick(event, "radio_session_id", "radioSessionId")),
        "batch_id": _str(_pick(event, "batch_id", "batchId")),
        "sequence": _to_optional_int(_pick(event, "sequence", "batchSequence", "batch_sequence")),
        "rendered_position": _to_optional_int(_pick(event, "rendered_position", "renderedPosition", "rendered", "rank")),
        "reason_code": _str(_pick(event, "reason_code", "reasonCode")),
        "id_for_from": _str(_pick(event, "id_for_from", "idForFrom")),
        "rebuild_reason": _str(_pick(event, "rebuild_reason", "rebuildReason")),
        "settings_snapshot": _settings_snapshot(event),
    }


def _settings_snapshot(event: dict) -> dict | None:
    value = _pick(event, "settings_snapshot", "settingsSnapshot", "settings")
    if value is None:
        value = {
            k: event.get(k)
            for k in (
                "mood", "activity", "characteristic", "language", "country",
                "settingDiversity", "settingMoodEnergy", "settingLanguage",
                "setting_diversity", "setting_mood_energy", "setting_language",
            )
            if event.get(k) is not None
        }
    if not isinstance(value, dict) or not value:
        return None
    scrubbed = _scrub_event(value)
    return scrubbed if isinstance(scrubbed, dict) else None


# Источники полного синка вкусов (payload["source"]). Без поля = мобила
# (старые сборки мобилы метку не шлют). Известные — mobile/desktop, остальные
# клиенты шлют своё имя ([a-z0-9_-], до 16) — иначе схлопнутся в «мобилу»
# и карточка автообновления их не покажет.
SYNC_SOURCES = ("mobile", "desktop", "yandex")

_sync_cols_ok: bool | None = None

# Кэш на одну SQLAlchemy-сессию, а сессия из get_db() живёт ровно один
# HTTP-запрос (database.py: get_db закрывает её в finally). Поэтому запись
# здесь сама собой исчезает на следующем запросе — инвалидация не нужна
# и протухшие данные нельзя увидеть.
_REQ_CACHE_KEY = "kumaflow_req_cache"


def _req_store(db, bucket: str) -> dict:
    """Словарь-хранилище на текущую сессию. Любая ошибка → пустой dict.

    Тихо деградируем (как и остальной код taste.py): если Session.info
    недоступен, функции ниже просто считают по-старому.
    """
    try:
        return db.info.setdefault(_REQ_CACHE_KEY, {}).setdefault(bucket, {})
    except Exception:
        return {}


# 0.5.11: кросс-запросный кэш профиля вкуса (user_profile). В wave_continue
# select_seeds зовёт user_profile(top_n=200), и каждый запрос заново читал
# PlayHistory/PlayEvent/Favorite/TrackFeatures всех треков пользователя —
# по логам это основная часть фазы seeds (14-35 с). TTL 90 с; сбрасывается при
# изменениях вкуса (оценки/события/синк). Храним JSON-строку, чтобы разные
# вызывающие не делили один мутабельный dict.
_PROFILE_CACHE_TTL_SEC = 90.0
_PROFILE_CACHE_MEM: dict[str, tuple[float, str]] = {}
_PROFILE_CACHE_LOCK = threading.Lock()


def _profile_cache_key(user_id: str) -> str:
    return f"taste:profile:v1:{user_id}"


def invalidate_profile_cache(user_id: str | None = None) -> None:
    uid = str(user_id) if user_id else None
    with _PROFILE_CACHE_LOCK:
        if uid is None:
            _PROFILE_CACHE_MEM.clear()
        else:
            _PROFILE_CACHE_MEM.pop(uid, None)
    try:
        from app.services import queue as _q

        r = getattr(_q, "_redis_client", None)
        if r is not None:
            if uid is None:
                keys = list(r.scan_iter("taste:profile:v1:*", count=100))
                if keys:
                    r.delete(*keys)
            else:
                r.delete(_profile_cache_key(uid))
    except Exception:
        pass


def _profile_cache_get(user_id: str) -> dict | None:
    uid = str(user_id)
    now = time.time()
    raw: str | None = None
    with _PROFILE_CACHE_LOCK:
        item = _PROFILE_CACHE_MEM.get(uid)
        if item and now - float(item[0] or 0) < _PROFILE_CACHE_TTL_SEC:
            raw = item[1]
        elif item:
            _PROFILE_CACHE_MEM.pop(uid, None)
    if raw is None:
        try:
            from app.services import queue as _q

            r = getattr(_q, "_redis_client", None)
            if r is not None:
                v = r.get(_profile_cache_key(uid))
                if v:
                    raw = v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
                    with _PROFILE_CACHE_LOCK:
                        _PROFILE_CACHE_MEM[uid] = (now, raw)
        except Exception:
            raw = None
    if not raw:
        return None
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _profile_cache_put(user_id: str, full: dict) -> None:
    if not isinstance(full, dict) or not full.get("ok"):
        return
    uid = str(user_id)
    try:
        raw = json.dumps(full, ensure_ascii=False, default=str)
    except Exception:
        return
    now = time.time()
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE_MEM[uid] = (now, raw)
        if len(_PROFILE_CACHE_MEM) > 64:
            for k, _ in sorted(_PROFILE_CACHE_MEM.items(), key=lambda kv: kv[1][0])[:16]:
                _PROFILE_CACHE_MEM.pop(k, None)
    try:
        from app.services import queue as _q

        r = getattr(_q, "_redis_client", None)
        if r is not None:
            r.setex(_profile_cache_key(uid), int(_PROFILE_CACHE_TTL_SEC), raw)
    except Exception:
        pass


def _ensure_sync_cols(db) -> bool:
    """Самопочинка схемы: taste_profiles.mobile_sync_source / desktop_synced_at.

    Миграций пока нет (папка пустая, схема через create_all — он колонки
    в существующие таблицы НЕ добавляет). Поэтому перед первым обращением
    проверяем наличие колонок через инспектор и добавляем ALTER TABLE.
    Возвращает True если новые колонки точно есть. Ошибки гасит (False) —
    тогда работают фолбеки на старое поле, а проблема видна в логе, а не 500.
    """
    global _sync_cols_ok
    if _sync_cols_ok is not None:
        return _sync_cols_ok
    try:
        from sqlalchemy import inspect as _insp
        from sqlalchemy import text as _txt

        cols = {c["name"] for c in _insp(db.get_bind()).get_columns("taste_profiles")}
        ddl: dict[str, str] = {
            "mobile_sync_source": "VARCHAR(16) DEFAULT ''",
            "desktop_synced_at": "TIMESTAMP",
            "sync_sources": "JSON",
            "sync_profiles": "JSON",
        }
        added = False
        for name, col_ddl in ddl.items():
            if name not in cols:
                try:
                    db.execute(_txt(f"ALTER TABLE taste_profiles ADD COLUMN {name} {col_ddl}"))
                except Exception:
                    # SQLite не знает JSON-тип — TEXT тоже годится (JSONCol сериализует сам).
                    if name in ("sync_sources", "sync_profiles"):
                        db.execute(_txt(f"ALTER TABLE taste_profiles ADD COLUMN {name} TEXT"))
                    else:
                        raise
                added = True
        if added:
            db.commit()
            cols = {c["name"] for c in _insp(db.get_bind()).get_columns("taste_profiles")}
        _sync_cols_ok = "mobile_sync_source" in cols and "desktop_synced_at" in cols
        if not _sync_cols_ok:
            logger.warning("taste sync cols still missing after ensure (fallback mode)")
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("taste sync cols ensure failed (fallback mode)")
        _sync_cols_ok = False
    return bool(_sync_cols_ok)


def daypart_of(hour: int | None) -> str:
    """Часть суток (порт mobile day-part контекста бандита)."""
    try:
        h = int(hour)
    except (TypeError, ValueError):
        return "day"
    if 5 <= h <= 10:
        return "morning"
    if 11 <= h <= 17:
        return "day"
    if 18 <= h <= 23:
        return "evening"
    return "night"


def context_of(hour: int | None, dow: int | None) -> str:
    """Контекст руки: daypart × будни/выходные (8 корзин как в мобиле)."""
    try:
        we = "we" if int(dow) in (0, 6) else "wd"
    except (TypeError, ValueError):
        we = "wd"
    return f"{daypart_of(hour)}_{we}"


# Награды руки (порт mobile multi_armed_bandit).
def action_reward(action: str, pos: int | None, listened_seconds: float | None = None) -> float:
    if action == "replay":
        return 15.0
    # Явные оценки. Раньше для like/dislike не было ветки вообще — они
    # проваливались в return 0.0, то есть самый явный сигнал пользователя
    # («нравится» / «не нравится») давал бандиту ровно ноль и в ранжировании
    # не участвовал. Отсюда «ЛАЙК В ВОЛНЕ 2.1%» при живых лайках.
    # Шкала: лайк выше обычного дослуха (5.0), но ниже переигрывания (15.0);
    # дизлайк — явно сильнее скипа (-5.0), но не настолько, чтобы одно
    # нажатие перебивало всю историю трека.
    if action == "like":
        return 10.0
    if action == "dislike":
        return -8.0
    if action == "seek_back":
        return 8.0
    if action == "complete":
        return 5.0
    if action == "play":
        listened = listened_seconds if listened_seconds is not None else pos
        return 5.0 if (listened is not None and listened >= 180) else 0.0
    if action == "skip":
        listened = listened_seconds if listened_seconds is not None else pos
        return -5.0 if (listened is not None and listened < 30) else -2.0
    if action == "abandon":
        return -3.0
    return 0.0


def update_taste_signals(db, user_id: str, track, action: str,
                         pos: int | None, hour: int | None,
                         dow: int | None,
                         listened_seconds: float | None = None) -> None:
    """Часовые паттерны + руки бандита по событию плеера. Никогда не падает."""
    try:
        tid = str(getattr(track, "id", "") or "")
        if not tid:
            return
        now = datetime.utcnow()
        # Паттерн «часто в этот час».
        try:
            row = db.get(TrackTimeStat, (str(user_id), tid, int(hour)))
        except Exception:
            row = None
        if row is None:
            _new_row = None
            try:
                _new_row = TrackTimeStat(user_id=str(user_id), track_id=tid,
                                         hour=int(hour), plays=0, likes=0, skips=0)
                db.add(_new_row)
                # сессия autoflush=False: последующие события пакета должны
                # видеть строку через db.get, иначе двойной INSERT (как скипы).
                # flush — в savepoint, чтобы чужая гонка не валила весь пакет.
                try:
                    with db.begin_nested():
                        db.flush()
                except Exception:
                    try:
                        db.expunge(_new_row)
                    except Exception:
                        pass
                    try:
                        _new_row = db.get(TrackTimeStat,
                                          (str(user_id), tid, int(hour)))
                    except Exception:
                        _new_row = None
                row = _new_row
            except Exception:
                row = None
        if row is not None:
            try:
                if action in ("play", "complete", "replay"):
                    row.plays = int(row.plays or 0) + 1
                    row.last_played = now
                elif action == "like":
                    # Поле объявлено в модели и описано в её докстринге
                    # («play/complete/replay — plays, like — likes, skip —
                    # skips»), но нигде не писалось: создавалось как likes=0
                    # и оставалось нулём навсегда.
                    row.likes = int(row.likes or 0) + 1
                elif action == "skip":
                    row.skips = int(row.skips or 0) + 1
            except Exception:
                pass
        # Руки бандита: артист + жанр + настроение в текущем контексте.
        reward = action_reward(action, pos, listened_seconds=listened_seconds)
        ctx = context_of(hour, dow)
        _mood_name = ""
        try:
            from app.db.models import TrackFeatures as _TF

            _mf = db.get(_TF, tid)
            _ml = list(getattr(_mf, "mood_labels", None) or []) if _mf else []
            if _ml:
                _mood_name = str(_ml[0]).lower().strip()
        except Exception:
            _mood_name = ""
        for kind, name, prior in (
                ("artist", (getattr(track, "artist_name", None) or "").strip(), 2.0),
                ("genre", (getattr(track, "genre", None) or "").strip().lower(), 1.0),
                ("mood", _mood_name, 0.5)):
            if not name:
                continue
            try:
                arm = db.get(TasteArm, (str(user_id), kind, name[:512], ctx))
            except Exception:
                arm = None
            if arm is None:
                _new_arm = None
                try:
                    _new_arm = TasteArm(user_id=str(user_id), kind=kind,
                                        name=name[:512], context=ctx,
                                        pulls=1, reward=float(prior))
                    db.add(_new_arm)
                    try:
                        with db.begin_nested():
                            db.flush()
                    except Exception:
                        try:
                            db.expunge(_new_arm)
                        except Exception:
                            pass
                        try:
                            _new_arm = db.get(TasteArm, (str(user_id), kind,
                                                         name[:512], ctx))
                        except Exception:
                            _new_arm = None
                    arm = _new_arm
                except Exception:
                    arm = None
                if arm is None:
                    continue
            try:
                arm.pulls = int(arm.pulls or 0) + 1
                arm.reward = float(arm.reward or 0.0) + float(reward)
            except Exception:
                pass
    except Exception:
        pass

# правим именами — артисты в нашей схеме идентифицируются именем
def _artist_of(db, track_id: str) -> str | None:
    t = db.get(Track, track_id)
    return (t.artist_name or "").strip() or None if t else None


def _decade_of(year) -> str | None:
    """Год -> «2020s». Мусор/пусто/вне диапазона 1930–2030 -> None."""
    try:
        y = int(float(year))
    except (TypeError, ValueError):
        return None
    if y < 1930 or y > 2030:
        return None
    return f"{(y // 10) * 10}s"


def _write_tombstone(db, user_id: str, kind: str, key: str,
                     aux: str | None = None) -> None:
    """Надгробие удаления (разбан/анлайк/снятие дизлайка).

    Пишем всегда новым рядом (монотонный id = порядок для LWW),
    коммитит вызывающий. Пустые ключи не пишем.
    """
    try:
        from app.db.models import TasteTombstone as _TT

        k = str(key or "").strip()
        if not k:
            return
        db.add(_TT(user_id=user_id, kind=str(kind),
                   key=k[:512], aux=(str(aux or "").strip()[:512] or None)))
        invalidate_profile_cache(user_id)
    except Exception:
        pass


def _clear_tombstones(db, user_id: str, kind: str,
                      key: str | None = None, aux: str | None = None) -> None:
    """Снять надгробие(я) того же вкуса: юзер вернул действие на место
    (передизлайкал/перелайкал/забанил вручную). Иначе защита «не
    воскрешать удалённое» навсегда заблокирует свежее действие и на
    сервере, и на других устройствах.
    """
    vals = [str(v or "").strip() for v in (key, aux)]
    vals = [v for v in vals if v]
    if not vals:
        return
    try:
        from app.db.models import TasteTombstone as _TT

        _qp = db.query(_TT).filter(_TT.user_id == user_id, _TT.kind == str(kind))
        _qp.filter(_TT.key.in_(vals) | _TT.aux.in_(vals)).delete(
            synchronize_session=False)
    except Exception:
        pass


def artist_dislike_count(db, user_id: str, artist_name: str) -> int:
    """Сколько дизлайков у треков артиста (порт artistDislikeCounts)."""
    if not artist_name:
        return 0
    return (
        db.query(TrackDislike)
        .join(Track, Track.id == TrackDislike.track_id)
        .filter(TrackDislike.user_id == user_id, Track.artist_name == artist_name)
        .count()
    )


def _dislike_tombstones(db, user_id: str) -> tuple[set[str], set[str]]:
    """Надгробия 'юзер снял дизлайк': (ключи=external_id, aux=track_id).

    Плеер/мобила держат свои списки в локальном состоянии и гоняют их в синк
    снова и снова; без проверки сервер заново создавал бы стёртый крестиком
    дизлайк — на странице казалось, что крестик «не работает».
    """
    try:
        from app.db.models import TasteTombstone as _TT

        _rows = db.query(_TT.key, _TT.aux).filter_by(
            user_id=user_id, kind="dislike").all()
        return (
            {str(r.key or "").strip() for r in _rows if r.key},
            {str(r.aux or "").strip() for r in _rows if r.aux},
        )
    except Exception:
        return (set(), set())


def _maybe_autoban(db, user_id: str, artist_name: str | None) -> bool:
    """Правило: 3 ЯВНЫХ дизлайка треков артиста = бан. True если только что забанен.

    Явные — юзер сам поставил дизлайк (rate/events/син профиля).
    Авто-дизлайки skip3 (3 скипа трека) в бан не идут: скипается часто
    целая волна, не попавшая в настроение, и скипнутыми треками вырезались
    артисты целиком. С	auto-дизлайка трек вылетает из кандидатов,
    но остаётся доступен для другого настроения.

    Защита от бана любимых: если у артиста есть лайки (любимый артист с
    парой дизлайков) — автобан не стреляет, только явный ручной бан
    через API. Это чинит «любимые артисты постоянно банятся».
    """
    if not artist_name:
        return False
    exists = (
        db.query(ArtistBan)
        .filter_by(user_id=user_id, artist_name=artist_name)
        .first()
    )
    if exists:
        # Активный ручной бан или активный cooldown — не создаём новый.
        if exists.expires_at is None:
            return False
        if exists.expires_at > datetime.utcnow():
            # активный cooldown уже есть; дадим шанс продлить ниже по логике
            pass
        else:
            # истёкший cooldown — можно пересоздать/продлить
            exists = None
    if exists and (exists.reason or "").lower() == "manual" and exists.expires_at is None:
        return False
    # Ручной разбан — окончательный: надгробие ban ставится в unban_artist.
    # Иначе синк с устройств (старый список у плеера) и автобан
    # мгновенно воскресили бы то, что юзер только что разбанил.
    try:
        from app.db.models import TasteTombstone as _TT

        _tombs = {
            str(r.key or "").strip().lower()
            for r in db.query(_TT.key).filter_by(
                user_id=user_id, kind="ban").all()
        }
        if artist_name.strip().lower() in _tombs:
            return False
    except Exception:
        pass
    # Считаем ТОЛЬКО явные дизлайки (sources manual/mobile — юзер сам
    # поставил 👎). Авто-дизлайки skip3 (3 скипа трека) в бан не идут:
    # юзер часто скипает целую волну не под настроение («спокойная»
    # крутит рок) — и так резались ни в чём не виноватые артисты.
    # С	auto-дизлайка трек из кандидатов убирается сам, артист остаётся.
    _disc_n = (
        db.query(TrackDislike)
        .join(Track, Track.id == TrackDislike.track_id)
        .filter(TrackDislike.user_id == user_id,
                Track.artist_name == artist_name,
                TrackDislike.source != "skip3")
        .count()
    )
    if _disc_n >= 3:
        # Любимый артист: есть лайки треков этого артиста — не баним автоматом.
        # Иначе несколько дизлайков банят весь топ (17 ♥ / 400+ plays).
        try:
            _fav_n = (
                db.query(Favorite)
                .join(Track, Track.id == Favorite.track_id)
                .filter(Favorite.user_id == user_id,
                        Track.artist_name == artist_name)
                .count()
            )
        except Exception:
            _fav_n = 0
        if _fav_n:
            # Баним автоматом только если дизлайков явно больше, чем любви:
            # минимум 5 дизлайков и их больше, чем лайков. Иначе — нет.
            if _disc_n < 5 or _disc_n <= _fav_n:
                return False
        # ID подтягиваем сразу (точный матч в волне), имя — как раньше.
        _aid = None
        try:
            _h = db.query(Track.artist_external_id).filter(
                Track.artist_name == artist_name,
                ~Track.external_id.like("disk:%"),
                ~Track.external_id.like("demo-%")).first()
            _aid = str((_h[0] if _h else "") or "")[:128] or None
        except Exception:
            pass
        try:
            from datetime import timedelta
            now = datetime.utcnow()
            expires = now + timedelta(days=14)
            existing = db.query(ArtistBan).filter_by(user_id=user_id, artist_name=artist_name).first()
            if existing:
                # Ручной постоянный бан не трогаем.
                if (existing.reason or "").lower() == "manual" and existing.expires_at is None:
                    return False
                existing.reason = "cooldown_auto"
                existing.expires_at = expires
                if _aid and not existing.artist_external_id:
                    existing.artist_external_id = _aid
            else:
                db.add(ArtistBan(user_id=user_id, artist_name=artist_name,
                                 artist_external_id=_aid, reason="cooldown_auto",
                                 expires_at=expires))
            db.flush()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        logger.info("auto-cooldown artist '{}' for user {} (14d)", artist_name, user_id[:8])
        return True
    return False


def _add_dislike(db, user_id: str, track_id: str, source: str) -> bool:
    """Поставить дизлайк (убрать лайк). True если новый."""
    db.query(Favorite).filter_by(user_id=user_id, track_id=track_id).delete()
    exists = db.query(TrackDislike).filter_by(user_id=user_id, track_id=track_id).first()
    if exists:
        return False
    db.add(TrackDislike(user_id=user_id, track_id=track_id, source=source))
    return True


def record_rate(db, user_id: str, track_id: str, like: bool | None) -> dict:
    """Оценка трека (порт mobile rateSong): True/False/None(снять).

    Возвращает {like, auto_banned_artist}.
    """
    t = db.get(Track, track_id)
    if not t:
        return {"ok": False, "error": "track not found"}
    invalidate_profile_cache(user_id)
    auto_banned = None
    _ext = str(t.external_id or "")
    if like is True:
        if db.query(TrackDislike).filter_by(
                user_id=user_id, track_id=track_id).delete():
            _write_tombstone(db, user_id, "dislike", _ext or track_id, track_id)
        if db.query(Favorite).filter_by(user_id=user_id, track_id=track_id).first() is None:
            db.add(Favorite(user_id=user_id, track_id=track_id))
    elif like is False:
        if db.query(Favorite).filter_by(
                user_id=user_id, track_id=track_id).delete():
            _write_tombstone(db, user_id, "like", _ext or track_id, track_id)
        _add_dislike(db, user_id, track_id, "manual")
        # Юзер передизлайкал вручную → снимаем надгробие «дизлайк стёрт»,
        # иначе синк и защита автобана считали бы его по-прежнему стёртым.
        _clear_tombstones(db, user_id, "dislike", _ext or track_id, track_id)
        if _maybe_autoban(db, user_id, (t.artist_name or "").strip() or None):
            auto_banned = (t.artist_name or "").strip()
    else:
        if db.query(Favorite).filter_by(
                user_id=user_id, track_id=track_id).delete():
            _write_tombstone(db, user_id, "like", _ext or track_id, track_id)
        if db.query(TrackDislike).filter_by(
                user_id=user_id, track_id=track_id).delete():
            _write_tombstone(db, user_id, "dislike", _ext or track_id, track_id)
    db.commit()
    # Метрики рекомендаций: лайк с волны — самый ценный сигнал, что предложение
    # попало в точку. Без учёта «лайков с волны» в статистике не осталось бы
    # ничего, кроме скипов.
    if like is not None:
        try:
            from app.services import rec_feedback as _rfb

            _rfb.mark_outcome(db, user_id, track_id, "like" if like else "dislike")
        except Exception:
            pass
    return {"ok": True, "like": like, "auto_banned_artist": auto_banned}


def record_events(db, user_id: str, events: list[dict], limit: int = 500) -> dict:
    """Пакет событий плеера (порт incrementPlay/Skip/Replay/SeekBack/Abandon).

    Событие: {track_id, action, position_sec?}. Play идёт в паттерны час/день;
    скоринг play — через PlayHistory (см. модуль), 'play'-события в счёт не идут
    (иначе двойной подсчёт с PlayHistory). Возвращает сводку применённых правил.
    limit: защита от гигантских пакетов (мобила шлёт историю страницами).
    """
    from app.services.track_resolve import get_track as _gt

    invalidate_profile_cache(user_id)

    # Час/день недели — по «домашнему» времени сервера (иначе ночные скипы
    # падали не в те паттерны при APP_TIMEZONE != UTC).
    try:
        from app.core.time import server_now as _server_now

        _snow = _server_now()
        _hour, _dow = _snow.hour, _snow.isoweekday() % 7
    except Exception:
        _hour, _dow = datetime.utcnow().hour, datetime.utcnow().isoweekday() % 7
    auto_dislikes: list[str] = []
    auto_bans: list[str] = []
    stored = 0
    skipped = 0
    # сессия autoflush=False: проверки НЕ видят pending-строки этого же пакета,
    # поэтому дубли/пороги считаем ещё и в памяти (иначе UNIQUE на flush
    # и несработанное правило "3 скипа" внутри одного пакета)
    pend_skips: Counter = Counter()
    pend_dis: set[str] = set()
    # Снятые(крестиком) дизлайки — надгробия: skip-правило их не возвращает.
    _dis_tomb_aux, _ = _dislike_tombstones(db, user_id)
    for e in (events or [])[:max(1, limit)]:
        raw_tid = str(e.get("track_id") or "")
        action = str(e.get("action") or "")
        # Мобила шлёт external_id (Navidrome song id) — резолвим в наш uuid.
        _t = _gt(db, raw_tid) if raw_tid else None
        if _t is None:
            skipped += 1
            continue
        tid = str(_t.id)
        try:
            pos = e.get("position_sec")
            pos = int(pos) if pos is not None else None
        except (TypeError, ValueError):
            pos = None
        # Явные оценки из плеера (♥/👎 на треке волны): раньше валились
        # в skipped — их нет в ACTIONS. Итог: лайк не создавал Favorite и не
        # закрывал «показ» в метриках, отсюда «ЛАЙК С ВОЛНЫ 0%» при живых
        # лайках. Теперь — как rate: оценка + исход рекомендации.
        if action in ("like", "favorite"):
            if db.query(TrackDislike).filter_by(
                    user_id=user_id, track_id=tid).delete():
                _write_tombstone(db, user_id, "dislike",
                                 str(_t.external_id or "") or tid, tid)
            if db.query(Favorite).filter_by(user_id=user_id, track_id=tid).first() is None:
                db.add(Favorite(user_id=user_id, track_id=tid))
            update_taste_signals(
                db, user_id, _t, "like" if action == "favorite" else action, pos, _hour, _dow,
                listened_seconds=_event_seconds(
                    e, "listened_seconds", "listenedSeconds", "totalPlayedSeconds",
                    "total_played_seconds", "played_seconds", "playedSeconds",
                ),
            )
            try:
                from app.services import rec_feedback as _rfb

                _rfb.mark_outcome(
                    db, user_id, tid, "like", pos,
                    _t.duration_sec if _t else None,
                    **_feedback_provenance(e),
                )
            except Exception:
                pass
            stored += 1
            continue
        if action in ("dislike", "ban"):
            _add_dislike(db, user_id, tid, "mobile" if action == "dislike" else "ban")
            _clear_tombstones(db, user_id, "dislike",
                              str(_t.external_id or "") or tid, tid)
            # Явный дизлайк с плеера — единственный источник автобана
            # из событий (скипы в бан не идут).
            _an = (getattr(_t, "artist_name", "") or "").strip()
            if _maybe_autoban(db, user_id, _an or None):
                auto_bans.append(_an)
            update_taste_signals(
                db, user_id, _t, "dislike" if action == "ban" else action, pos, _hour, _dow,
                listened_seconds=_event_seconds(
                    e, "listened_seconds", "listenedSeconds", "totalPlayedSeconds",
                    "total_played_seconds", "played_seconds", "playedSeconds",
                ),
            )
            try:
                from app.services import rec_feedback as _rfb2

                _rfb2.mark_outcome(
                    db, user_id, tid, "ban" if action == "ban" else "dislike", pos,
                    _t.duration_sec if _t else None,
                    **_feedback_provenance(e),
                )
            except Exception:
                pass
            stored += 1
            continue
        if action not in ACTIONS:
            skipped += 1
            continue
        listened_seconds = _event_seconds(
            e, "listened_seconds", "listenedSeconds", "totalPlayedSeconds",
            "total_played_seconds", "played_seconds", "playedSeconds",
        )
        end_position_sec = _event_seconds(
            e, "end_position_sec", "end_position", "endPosition",
            "endPositionSeconds", "end_position_seconds",
        )
        track_duration_sec = _event_seconds(
            e, "track_duration_sec", "track_duration", "trackDuration",
            "trackDurationSeconds", "trackLength", "trackLengthSeconds", "track_length_seconds",
            "duration_sec", "duration", "durationSeconds",
        )
        if track_duration_sec is None:
            track_duration_ms = _to_float(_pick(e, "trackDurationMs", "track_duration_ms", "durationMs", "duration_ms"))
            if track_duration_ms is not None:
                track_duration_sec = track_duration_ms / 1000.0

        event_id = _str(_pick(e, "event_id", "eventId", "id"))
        play_id = _str(_pick(e, "play_id", "playId"))
        session_id = _str(_pick(e, "session_id", "sessionId"))
        radio_session_id = _str(_pick(e, "radio_session_id", "radioSessionId"))
        batch_id = _str(_pick(e, "batch_id", "batchId"))
        sequence = _to_optional_int(_pick(e, "sequence", "batchSequence", "batch_sequence"))
        reason = _str(_pick(e, "reason", "reasonCode", "reason_code", "skip_reason", "skipReason"))
        change_reason = _str(_pick(e, "change_reason", "changeReason", "changed_reason"))
        event_source = _str(_pick(e, "event_source", "source", "from_source"))
        context = _str(_pick(e, "context"), max_len=256)
        context_item = _str(_pick(e, "context_item", "contextItem"), max_len=512)
        event_from = _str(_pick(e, "event_from", "from", "idForFromSource"))
        id_for_from = _str(_pick(e, "id_for_from", "idForFrom"))
        event_timestamp = _event_timestamp(e)
        settings_snapshot = _settings_snapshot(e)
        event_data = _scrub_event(dict(e))
        event_data = event_data if isinstance(event_data, dict) else None

        db.add(PlayEvent(
            user_id=user_id, track_id=tid, action=action,
            position_sec=pos, hour=_hour, day_of_week=_dow,
            event_id=event_id, play_id=play_id, session_id=session_id,
            radio_session_id=radio_session_id, batch_id=batch_id,
            sequence=sequence,
            rendered_position=_to_optional_int(_pick(e, "rendered_position", "renderedPosition", "rendered", "rank")),
            listened_seconds=listened_seconds, end_position_sec=end_position_sec,
            track_duration_sec=track_duration_sec, event_timestamp=event_timestamp,
            reason=reason, change_reason=change_reason, event_source=event_source,
            context=context, context_item=context_item, event_from=event_from,
            id_for_from=id_for_from, settings_snapshot=settings_snapshot,
            event_data=event_data,
        ))
        update_taste_signals(
            db, user_id, _t, action, pos, _hour, _dow,
            listened_seconds=listened_seconds,
        )
        # Метрики рекомендаций: закрываем «показ» исходом. Без этого треки,
        # предложенные волной, и треки, найденные юзером самому, в статистике
        # выглядели бы одинаково.
        try:
            from app.services import rec_feedback as _rfb

            _rfb.mark_outcome(
                db, user_id, tid, action, pos,
                track_duration_sec or (_t.duration_sec if _t else None),
                listened_seconds=listened_seconds,
                end_position_sec=end_position_sec,
                track_duration_sec=track_duration_sec,
                change_reason=change_reason,
                event_id=event_id,
                play_id=play_id,
                session_id=session_id,
                radio_session_id=radio_session_id,
                batch_id=batch_id,
                sequence=sequence,
                rendered_position=_to_optional_int(_pick(e, "rendered_position", "renderedPosition", "rendered", "rank")),
                reason_code=_str(_pick(e, "reason_code", "reasonCode")),
                id_for_from=id_for_from,
                rebuild_reason=_str(_pick(e, "rebuild_reason", "rebuildReason")),
                settings_snapshot=settings_snapshot,
            )
        except Exception:
            pass
        stored += 1
        if action == "skip":
            # Надгробие dislike: юзер крестиком снял ранее созданный
            # авто-дизлайк — скиповое правило не восстанавливает его.
            if tid in _dis_tomb_aux:
                continue
            n_skips = db.query(PlayEvent).filter_by(
                user_id=user_id, track_id=tid, action="skip").count()
            n_skips += pend_skips[tid]  # pending этого пакета
            pend_skips[tid] += 1
            # +1 за только что добавленное
            if n_skips + 1 >= 3 and tid not in pend_dis:
                already = db.query(TrackDislike).filter_by(
                    user_id=user_id, track_id=tid).first() is not None
                if not already:
                    # Только авто-дизлайк трека: скип ≠ «артист не нравится»,
                    # поэтому _maybe_autoban здесь НЕ вызываем (умный
                    # автобан — только по явным дизлайкам).
                    _add_dislike(db, user_id, tid, "skip3")
                    pend_dis.add(tid)
                    auto_dislikes.append(tid)
    # Защита от повторной отправки recent_events и гонки двух воркеров:
    # авто-дизлайк 'skip3' мог оказаться и в БД, и в pending этого пакета —
    # flush падал UniqueViolation и ронял весь wave/continue (500).
    # Убираем дубли до flush; последний TrackDislike остаётся.
    try:
        from app.db.models import TrackDislike as _TD

        pending = [o for o in list(db.new) if isinstance(o, _TD)]
        if pending:
            seen: set[str] = set()
            for o in pending:
                key = f"{o.user_id}|{o.track_id}"
                if key in seen:
                    db.expunge(o)
                else:
                    seen.add(key)
            existing = {
                str(r.track_id) for r in db.query(_TD).filter(
                    _TD.user_id == user_id,
                    _TD.track_id.in_([o.track_id for o in pending])).all()
            }
            for o in list(db.new):
                if isinstance(o, _TD) and str(o.track_id) in existing:
                    db.expunge(o)
    except Exception:
        pass
    db.commit()
    return {"ok": True, "stored": stored, "skipped": skipped,
            "auto_dislikes": auto_dislikes, "auto_bans": auto_bans}


def _user_track_aggregates(db, user_id: str) -> dict[str, dict]:
    """Агрегаты по трекам пользователя: plays/favs/dislikes/события/статы.

    TrackStat (bulk-синк с мобилы) складывается с локальными рядами.

    Результат кэшируется на сессию. За один HTTP-запрос функцию звали три
    раза (user_profile → score_candidates → user_profile), и каждый вызов
    делал 6 выборок, дважды полностью сканируя PlayHistory. Теперь считаем
    один раз; на следующий запрос кэш пуст сам собой.
    """
    store = _req_store(db, "agg")
    uid = str(user_id)
    hit = store.get("a:" + uid)
    if hit is not None:
        return hit
    agg: dict[str, dict] = defaultdict(
        lambda: {"plays": 0, "fav": False, "dislike": False, "dislike_source": None,
                 "skips": 0, "early_skips": 0, "replays": 0, "seek_backs": 0,
                 "abandons": 0, "completes": 0, "mobile_score": 0, "last_played": None,
                 # 0.5.16: происхождение сигнала (визард cold-start vs клиент).
                 "fav_source": None, "onboarding_fav": False,
                 "onboarding_plays": 0})
    # Один проход по PlayHistory: и счётчик plays, и last_played.
    # Раньше это были два одинаковых .all() — полный скан таблицы дважды.
    plays_rows = db.query(PlayHistory.track_id, PlayHistory.played_at,
                          PlayHistory.source).filter(
        PlayHistory.user_id == user_id).all()
    for tid, when, src in plays_rows:
        a = agg[str(tid)]
        a["plays"] += 1
        if str(src or "") == "onboarding":
            a["onboarding_plays"] += 1
        cur = a["last_played"]
        if when and (cur is None or when > cur):
            a["last_played"] = when
    for tid, fsrc in db.query(Favorite.track_id, Favorite.source).filter(
            Favorite.user_id == user_id).all():
        a = agg[str(tid)]
        a["fav"] = True
        a["fav_source"] = fsrc
        if str(fsrc or "") == "onboarding":
            a["onboarding_fav"] = True
    for row in db.query(TrackDislike).filter(TrackDislike.user_id == user_id).all():
        agg[str(row.track_id)]["dislike"] = True
        agg[str(row.track_id)]["dislike_source"] = row.source
    event_rows = db.query(PlayEvent).filter(PlayEvent.user_id == user_id).all()
    # Гистограмма часов/дней — из тех же строк, что уже загружены. Раньше
    # user_profile ради неё ещё раз сканировал PlayEvent (дважды).
    hours = [0] * 24
    days = [0] * 7
    for row in event_rows:
        a = agg[str(row.track_id)]
        if row.action == "skip":
            a["skips"] += 1
            listened = getattr(row, "listened_seconds", None)
            if listened is None:
                listened = row.position_sec
            if listened is not None and listened < 30:
                a["early_skips"] += 1
        elif row.action == "replay":
            a["replays"] += 1
        elif row.action == "seek_back":
            a["seek_backs"] += 1
        elif row.action == "abandon":
            a["abandons"] += 1
        elif row.action == "complete":
            a["completes"] += 1
        h = row.hour
        if isinstance(h, int) and 0 <= h < 24:
            hours[h] += 1
        d = row.day_of_week
        if isinstance(d, int) and 0 <= d < 7:
            days[d] += 1
    # TrackStat с мобилы: складываем счётчики, mobile_score — отдельно
    from app.db.models import TrackStat as _TS

    for st in db.query(_TS).filter(_TS.user_id == user_id).all():
        tid = str(st.track_id)
        a = agg[tid]
        a["plays"] += st.plays or 0
        a["skips"] += st.skips or 0
        a["early_skips"] += st.early_skips or 0
        a["replays"] += st.replays or 0
        a["seek_backs"] += st.seek_backs or 0
        a["abandons"] += st.abandons or 0
        a["completes"] += st.completes or 0
        a["mobile_score"] = st.mobile_score or 0
        if st.last_played and (a["last_played"] is None or st.last_played > a["last_played"]):
            a["last_played"] = st.last_played
    store["a:" + uid] = agg
    # Размеры таблиц для user_profile.counts — из уже загруженных строк,
    # чтобы не делать ещё два COUNT по большим таблицам.
    store["c:" + uid] = {"plays": len(plays_rows), "events": len(event_rows)}
    store["h:" + uid] = (hours, days)
    return agg


def track_score(a: dict) -> float:
    """Счёт трека по формулам mobile (calculateTrackScore + инкременты).

    mobile_score с телефона подмешивается ×0.5: лайки/плеи оттуда уже учтены
    у нас (иначе двойной подсчёт), половина — за уникальные нюансы (replay/seek
    на устройстве, которых сервер не видел).
    """
    s = 0.0
    if a["fav"]:
        s += 100
    if a["dislike"]:
        s -= 100
    s += a["plays"] * 10
    s += a["completes"] * 15
    s += a["replays"] * 50
    s += a["seek_backs"] * 30
    s -= a["abandons"] * 8
    s -= (a["early_skips"] * 15 + (a["skips"] - a["early_skips"]) * 5)
    if a["skips"] > 1:
        s -= a["skips"] * 10
    s += (a.get("mobile_score") or 0) * 0.5
    return round(s, 1)


def _snap_sources(tp, mob_at: str | None, desk_at: str | None) -> list[dict]:
    """[{source, synced_at}] новые свежие сверху. Фолбек — две колонки."""
    out: dict[str, str] = {}
    try:
        for k, v in (dict(getattr(tp, "sync_sources", None) or {}).items()):
            if k and v:
                out[str(k)] = str(v)
    except Exception:
        pass
    if mob_at and "mobile" not in out:
        out["mobile"] = mob_at
    if desk_at and "desktop" not in out:
        out["desktop"] = desk_at
    items = [{"source": k, "synced_at": v} for k, v in out.items()]
    items.sort(key=lambda d: d["synced_at"], reverse=True)
    return items


def _slice_top(full: dict, top_n: int) -> dict:
    """Отдаём профиль с нужным срезом top_tracks, не трогая общий кэш.

    Поверхностная копия — чтобы вызывающий случайно не дописал в top_tracks
    и не испортил кэш для следующего вызова в этом же запросе.
    """
    out = dict(full)
    top = full.get("top_tracks")
    out["top_tracks"] = top[:top_n] if isinstance(top, list) else top
    return out


def user_profile(db, user_id: str, top_n: int = 50) -> dict[str, Any]:
    """Производный профиль вкусов (аналог mobile MLProfile + паттерны).

    preferredGenres/Artists — веса по формулам rateSong/seekBack/abandon.
    Плюс: облако жанров, топ треков со скором, часы/дни, настроения.

    Кроме среза top_tracks результат от top_n не зависит, поэтому полный
    профиль считается один раз на сессию и переиспользуется. За HTTP-запрос
    функцию звали дважды (top_n=200 из select_seeds, top_n=0 из
    score_candidates), и каждый раз она заново перечитывала всю историю
    пользователя из БД.
    """
    _full = _req_store(db, "profile").get(str(user_id))
    if _full is not None:
        return _slice_top(_full, top_n)
    _cached = _profile_cache_get(str(user_id))
    if _cached is not None:
        _req_store(db, "profile")[str(user_id)] = _cached
        return _slice_top(_cached, top_n)
    from app.db.models import MediaUser, TrackFeatures

    u = db.get(MediaUser, user_id)
    if not u:
        return {"ok": False, "error": "not found"}
    agg = _user_track_aggregates(db, user_id)
    # мета треков одним запросом
    tids = list(agg)
    meta: dict[str, Track] = {}
    if tids:
        for t in db.query(Track).filter(Track.id.in_(tids)).all():
            meta[str(t.id)] = t
    feat_map: dict[str, Any] = {}
    if tids:
        for f in db.query(TrackFeatures).filter(TrackFeatures.track_id.in_(tids)).all():
            feat_map[str(f.track_id)] = f

    genre_w: Counter = Counter()
    genre_likes: Counter = Counter()
    genre_plays: Counter = Counter()
    artist_w: Counter = Counter()
    artist_likes: Counter = Counter()
    artist_plays: Counter = Counter()
    mood_c: Counter = Counter()
    # Эпоха: любимые десятилетия (по году трека). Без года — мимо счётчиков:
    # «—»-ведро собрало бы все дыры метаданных и задавило реальные декады.
    decade_w: Counter = Counter()
    decade_likes: Counter = Counter()
    decade_plays: Counter = Counter()
    # Часы/дни уже посчитаны в _user_track_aggregates по тем же строкам
    # PlayEvent, что и aggregate counters. Раньше ради них шёл ещё полный
    # скан PlayEvent. Фолбэк на PlayHistory — если событий нет вовсе.
    _agg_store = _req_store(db, "agg")
    _hd = _agg_store.get("h:" + str(user_id))
    hours = [0] * 24
    days = [0] * 7
    if _hd is not None:
        hours, days = list(_hd[0]), list(_hd[1])
    if not any(hours):
        # fallback: часы из PlayHistory
        for row in db.query(PlayHistory).filter(PlayHistory.user_id == user_id).all():
            if row.played_at:
                hours[row.played_at.hour] += 1
                days[row.played_at.isoweekday() % 7] += 1
    scored: list[dict] = []
    liked_ids: list[str] = []
    disliked_ids: list[str] = []

    for tid, a in agg.items():
        t = meta.get(tid)
        # жанры — в нижнем регистре (как mobile: seedTaste/explainable lowercase),
        # иначе 'Jazz' и 'jazz' не сливаются ни в облаке, ни в обмене
        genre = ((t.genre or "").strip().lower() or "—") if t else "—"
        artist = (t.artist_name or "—") if t else "—"
        decade = _decade_of(t.year if t else None)
        if a["fav"]:
            genre_w[genre] += 1.0
            artist_w[artist] += 1.0
            genre_likes[genre] += 1
            artist_likes[artist] += 1
            liked_ids.append(tid)
            if decade:
                decade_w[decade] += 1.0
                decade_likes[decade] += 1
        if a["dislike"]:
            genre_w[genre] -= 0.3
            artist_w[artist] -= 0.5
            disliked_ids.append(tid)
            if decade:
                decade_w[decade] -= 0.3
        plays = a["plays"] + a["completes"]
        genre_plays[genre] += plays
        artist_plays[artist] += plays
        if decade:
            decade_plays[decade] += plays
        genre_w[genre] += a["seek_backs"] * 0.2 - a["abandons"] * 0.1
        artist_w[artist] += a["seek_backs"] * 0.3 - a["abandons"] * 0.2
        f = feat_map.get(tid)
        if f and f.mood_labels:
            for m in f.mood_labels[:2]:
                mood_c[str(m).lower()] += 1
        s = track_score(a)
        scored.append({
            "track_id": tid,
            "title": t.title if t else "—",
            "artist_name": t.artist_name if t else None,
            "score": s,
            "like": True if a["fav"] else (False if a["dislike"] else None),
            "plays": a["plays"],
            "skips": a["skips"],
            "replays": a["replays"],
            "last_played": a["last_played"].isoformat() if a["last_played"] else None,
        })

    from datetime import datetime as _dt
    _now = _dt.utcnow()
    _ban_rows = db.query(ArtistBan).filter_by(user_id=user_id).order_by(ArtistBan.created_at.desc()).all()
    _active_ban_rows = [r for r in _ban_rows if (r.expires_at is None or r.expires_at > _now)]
    bans = [str(r.artist_name) for r in _active_ban_rows]
    bans_detailed = [{
        "artist_name": str(r.artist_name),
        "reason": str(r.reason or "manual"),
        "expires_at": r.expires_at.isoformat() + "Z" if r.expires_at else None,
        "permanent": r.expires_at is None,
    } for r in _active_ban_rows]
    # счётчики дизлайков по артистам (порт artistDislikeCounts)
    artist_dislike_counts: dict[str, int] = {}
    for row in db.query(TrackDislike).filter(TrackDislike.user_id == user_id).all():
        t = meta.get(str(row.track_id))
        an = (t.artist_name or "—") if t else "—"
        artist_dislike_counts[an] = artist_dislike_counts.get(an, 0) + 1

    scored.sort(key=lambda x: x["score"], reverse=True)
    genres = [{"name": g, "weight": round(w, 2), "likes": genre_likes.get(g, 0),
               "plays": genre_plays.get(g, 0)}
              for g, w in genre_w.most_common(40)]
    artists = [{"name": an, "weight": round(w, 2), "likes": artist_likes.get(an, 0),
                "plays": artist_plays.get(an, 0),
                "dislikes": artist_dislike_counts.get(an, 0),
                "banned": an in set(bans)}
               for an, w in artist_w.most_common(40)]
    decades = [{"name": d, "weight": round(w, 2), "likes": decade_likes.get(d, 0),
                "plays": decade_plays.get(d, 0)}
               for d, w in decade_w.most_common(12)]

    # подмешиваем слепок с мобилы ×0.5 (волна и плейлисты точнее)
    mobile_snap: dict = {}
    try:
        from app.db.models import TasteProfile as _TP

        _ensure_sync_cols(db)
        _tp = db.get(_TP, user_id)
        if _tp:
            for g, w in (dict(_tp.mobile_genres or {}).items()):
                try:
                    genre_w[str(g)] += float(w) * 0.5
                except (TypeError, ValueError):
                    pass
            for an, w in (dict(_tp.mobile_artists or {}).items()):
                try:
                    artist_w[str(an)] += float(w) * 0.5
                except (TypeError, ValueError):
                    pass
            _mob_at = _tp.mobile_synced_at.isoformat() if _tp.mobile_synced_at else None
            try:
                _desk_at = _tp.desktop_synced_at.isoformat() if _tp.desktop_synced_at else None
            except Exception:
                _desk_at = None
            try:
                _last_src = str(getattr(_tp, "mobile_sync_source", "") or "")
            except Exception:
                _last_src = ""
            mobile_snap = {
                "synced_at": _mob_at,
                "mobile_synced_at": _mob_at,
                "desktop_synced_at": _desk_at,
                "last_source": _last_src or ("mobile" if _mob_at else ""),
                # Все источники синка (для пилюль в карточке автообновления).
                # Старые строки без sync_sources собираем из двух колонок.
                "sync_sources": _snap_sources(_tp, _mob_at, _desk_at),
                "counts": dict(_tp.mobile_counts or {}),
                "genres_top": sorted((dict(_tp.mobile_genres or {})).items(),
                                     key=lambda kv: kv[1], reverse=True)[:10],
                "artists_top": sorted((dict(_tp.mobile_artists or {})).items(),
                                      key=lambda kv: kv[1], reverse=True)[:10],
            }
            # пересобираем топы с учётом подмеса
            genres = [{"name": g, "weight": round(w, 2), "likes": genre_likes.get(g, 0),
                       "plays": genre_plays.get(g, 0)}
                      for g, w in genre_w.most_common(40)]
            artists = [{"name": an, "weight": round(w, 2), "likes": artist_likes.get(an, 0),
                        "plays": artist_plays.get(an, 0),
                        "dislikes": artist_dislike_counts.get(an, 0),
                        "banned": an in set(bans)}
                       for an, w in artist_w.most_common(40)]
    except Exception:
        pass

    # counts берём из уже загруженных строк, а не двумя COUNT-запросами по
    # большим таблицам. Если кэша нет (нештатный вызов в обход агрегатов) —
    # считаем как раньше, чтобы не вернуть нули вместо реального числа.
    _cnt = _agg_store.get("c:" + str(user_id)) or {}

    def _count_of(key: str, model) -> int:
        v = _cnt.get(key)
        if v is not None:
            return int(v)
        return int(db.query(model).filter_by(user_id=user_id).count())

    full = {
        "ok": True,
        "user_id": user_id,
        "username": u.username,
        "preferredGenres": {g["name"]: g["weight"] for g in genres},
        "preferredArtists": {a["name"]: a["weight"] for a in artists},
        "preferredDecades": {d["name"]: d["weight"] for d in decades},
        "likedSongs": liked_ids,
        "dislikedSongs": disliked_ids,
        "bannedArtists": bans,
        "bannedArtistsDetailed": [
            {"name": str(r.artist_name),
             "external_id": str(r.artist_external_id or ""),
             "reason": str(getattr(r, "reason", "") or ""),
             "created_at": (r.created_at.isoformat() + "Z")
                           if getattr(r, "created_at", None) else None}
            for r in db.query(ArtistBan).filter_by(user_id=user_id)
            .order_by(ArtistBan.created_at.desc()).all()
        ],
        "artistDislikeCounts": artist_dislike_counts,
        "genres": genres,
        "artists": artists,
        "decades": decades,
        "moods": [{"name": m, "count": c} for m, c in mood_c.most_common(12)],
        "hours": hours,
        "days": days,
        "top_tracks": scored,
        "mobile": mobile_snap,
        "counts": {"likes": len(liked_ids), "dislikes": len(disliked_ids),
                   "banned": len(bans), "events": _count_of("events", PlayEvent),
                   "plays": _count_of("plays", PlayHistory),
                   # 0.5.16: сколько из лайков/плеев — синтетика визарда
                   # холодного старта (source='onboarding').
                   "onboarding_likes": sum(
                       1 for _a in agg.values() if _a.get("onboarding_fav")),
                   "onboarding_plays": sum(
                       int(_a.get("onboarding_plays") or 0)
                       for _a in agg.values()),
                   "real_likes": sum(
                       1 for _a in agg.values()
                       if _a.get("fav") and not _a.get("onboarding_fav"))},
    }
    # 0.5.17: плавный прогрев cold→warm (ramp/effective_likes/stage) — чтобы
    # веб мог показать прогресс без знания внутренних формул волны.
    try:
        from app.services import rec_tuning as _rt_w
        _cnt_w = full["counts"]
        _cnt_w["warm"] = _rt_w.warm_progress(
            _cnt_w.get("real_likes", 0), _cnt_w.get("onboarding_likes", 0),
            db=db, user_id=str(user_id))
    except Exception:
        pass
    _req_store(db, "profile")[str(user_id)] = full
    _profile_cache_put(str(user_id), full)
    return _slice_top(full, top_n)


def _parse_dt(v) -> datetime | None:
    if not v:
        return None
    try:
        s = str(v).replace("Z", "")
        if "." in s:
            s = s.split(".")[0]
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _to_int(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _to_optional_int(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _merged_taste_view(profs: dict) -> dict:
    """Слияние корзин источников в общий вид (его читает скоринг).

    Жанры/артисты — по максимуму веса (шкала не разъезжается: сумма весов
    из разных клиентов иначе ломала бы нормировку в скоринге), списки —
    объединение, счётчики — сумма (один и тот же дизлайк с двух клиентов).
    """
    genres: dict = {}
    artists: dict = {}
    liked: list[str] = []
    disliked: list[str] = []
    banned: list[str] = []
    counts: dict = {}
    seen_liked: set[str] = set()
    seen_disliked: set[str] = set()
    seen_banned: set[str] = set()
    for _src, sp in (profs or {}).items():
        if not isinstance(sp, dict):
            continue
        for g, w in (sp.get("genres") or {}).items():
            g = str(g).strip().lower()
            if not g:
                continue
            try:
                fv = float(w)
            except (TypeError, ValueError):
                continue
            cur = genres.get(g)
            if cur is None or fv > float(cur):
                genres[g] = w
        for a, w in (sp.get("artists") or {}).items():
            a = str(a)
            if not a:
                continue
            try:
                fv = float(w)
            except (TypeError, ValueError):
                continue
            cur = artists.get(a)
            if cur is None or fv > float(cur):
                artists[a] = w
        for key, bucket, seen in (("liked", liked, seen_liked),
                                  ("disliked", disliked, seen_disliked),
                                  ("banned", banned, seen_banned)):
            for x in (sp.get(key) or []):
                x = str(x)
                if x and x not in seen:
                    seen.add(x)
                    bucket.append(x)
        for a, c in (sp.get("counts") or {}).items():
            try:
                a = str(a)
                counts[a] = int(counts.get(a, 0)) + _to_int(c)
            except (TypeError, ValueError):
                continue
    return {"genres": genres, "artists": artists,
            "liked": liked[:10000], "disliked": disliked[:10000],
            "banned": banned[:1000], "counts": counts}


def sync_from_mobile(db, user_id: str, payload: dict) -> dict:
    """Полный синк истории с мобилы: рейтинги + профиль + свежие события.

    payload: {
      ratings: [{external_id, like, playCount, skipCount, replayCount,
                 seekBackCount, abandonCount, score, lastPlayed}],
      profile: {preferredGenres{}, preferredArtists{}, likedSongs[ext],
                dislikedSongs[ext], bannedArtists[names], artistDislikeCounts{}},
      events: [{track_id|external_id, action, position_sec}]  (track_id优先)
    }
    Счётчики — max-семантика (повторный синк идемпотентен).
    Возвращает сводку (для веба и отладки обмена).
    """
    from app.db.models import Favorite as _Fav
    from app.db.models import MediaUser as _MU
    from app.db.models import TasteProfile as _TP
    from app.db.models import TrackDislike as _TD
    from app.db.models import TrackStat as _TS

    u = db.get(_MU, user_id)
    if not u:
        return {"ok": False, "error": "not found"}
    invalidate_profile_cache(user_id)
    payload = payload or {}
    # Источник синка: mobile | desktop | своё имя клиента. Без поля = mobile
    # (старые сборки). Своё имя нормализуем, мусор — в mobile (как раньше).
    raw_source = str(payload.get("source") or "mobile").strip().lower()
    if raw_source in SYNC_SOURCES:
        source = raw_source
    else:
        cleaned = "".join(c for c in raw_source if c.isalnum() or c in ("-", "_"))[:16]
        source = cleaned or "mobile"
    _ensure_sync_cols(db)

    # external_id -> track_id (один запрос)
    ext_map: dict[str, str] = {}
    for t in db.query(Track.id, Track.external_id).all():
        ext_map[str(t.external_id)] = str(t.id)

    def _resolve(item: dict) -> str | None:
        if item.get("track_id"):
            return str(item["track_id"]) if db.get(Track, str(item["track_id"])) else None
        ext = str(item.get("external_id") or "")
        return ext_map.get(ext)

    ratings = (payload.get("ratings") or [])[:20000]
    r_seen = r_fav = r_dis = r_stats = 0
    # pending-множества: сессия autoflush=False, проверки не видят свои же вставки
    pend_fav: set[str] = set()
    pend_dis: set[str] = set()
    touched_artists: set[str] = set()
    dis_tomb_aux, _ = _dislike_tombstones(db, user_id)
    for r in ratings:
        if not isinstance(r, dict):
            continue
        tid = _resolve(r)
        if not tid:
            continue
        r_seen += 1
        like = r.get("like")
        if like is True:
            if tid not in pend_fav and db.query(_Fav).filter_by(
                    user_id=user_id, track_id=tid).first() is None:
                db.query(_TD).filter_by(user_id=user_id, track_id=tid).delete()
                pend_dis.discard(tid)
                db.add(_Fav(user_id=user_id, track_id=tid))
                pend_fav.add(tid)
                r_fav += 1
        elif like is False:
            # Юзер снимал дизлайк (крестик) → надгробие: устаревший
            # список устройства дизлайк не воскрешает. Статы ниже всё
            # равно примем — пропускаем только сам дизлайк.
            if tid in dis_tomb_aux:
                pass
            elif tid not in pend_dis and db.query(_TD).filter_by(
                    user_id=user_id, track_id=tid).first() is None:
                db.query(_Fav).filter_by(user_id=user_id, track_id=tid).delete()
                pend_fav.discard(tid)
                db.add(_TD(user_id=user_id, track_id=tid, source="mobile"))
                pend_dis.add(tid)
                r_dis += 1
            artist = _artist_of(db, tid)
            if artist:
                touched_artists.add(artist)
        st = db.get(_TS, {"user_id": user_id, "track_id": tid})
        if st is None:
            st = _TS(user_id=user_id, track_id=tid)
            db.add(st)
        st.plays = max(st.plays or 0, _to_int(r.get("playCount")))
        st.skips = max(st.skips or 0, _to_int(r.get("skipCount")))
        st.replays = max(st.replays or 0, _to_int(r.get("replayCount")))
        st.seek_backs = max(st.seek_backs or 0, _to_int(r.get("seekBackCount")))
        st.abandons = max(st.abandons or 0, _to_int(r.get("abandonCount")))
        st.mobile_score = _to_int(r.get("score"))
        lp = _parse_dt(r.get("lastPlayed"))
        if lp and (not st.last_played or lp > st.last_played):
            st.last_played = lp
        r_stats += 1
    db.flush()

    # профиль-слепок + баны/списки как external ids
    prof = payload.get("profile") or {}
    m_liked = m_disliked = m_banned = 0
    if isinstance(prof, dict):
        for ext in (prof.get("likedSongs") or [])[:10000]:
            tid = ext_map.get(str(ext))
            if tid and tid not in pend_fav and db.query(_Fav).filter_by(
                    user_id=user_id, track_id=tid).first() is None:
                if db.query(_TD).filter_by(
                        user_id=user_id, track_id=tid).delete():
                    _write_tombstone(db, user_id, "dislike",
                                     str(ext), tid)
                pend_dis.discard(tid)
                db.add(_Fav(user_id=user_id, track_id=tid))
                pend_fav.add(tid)
                m_liked += 1
        for ext in (prof.get("dislikedSongs") or [])[:10000]:
            tid = ext_map.get(str(ext))
            # Надгробие dislike: юзер снимал дизлайк — не воскрешаем.
            if tid and tid in dis_tomb_aux:
                continue
            if tid and tid not in pend_dis and db.query(_TD).filter_by(
                    user_id=user_id, track_id=tid).first() is None:
                if db.query(_Fav).filter_by(
                        user_id=user_id, track_id=tid).delete():
                    _write_tombstone(db, user_id, "like",
                                     str(ext), tid)
                pend_fav.discard(tid)
                db.add(_TD(user_id=user_id, track_id=tid, source="mobile"))
                pend_dis.add(tid)
                m_disliked += 1
                artist = _artist_of(db, tid)
                if artist:
                    touched_artists.add(artist)
        # Баны: мобила шлёт имена строками, десктоп — пары {id, name}
        # (у него в bannedArtists лежат Navidrome-ID). Принимаем оба формата;
        # старые именные строки резолвим в ID через backfill ниже.
        #
        # Идемпотентность (сессия autoflush=False, проверки не видят pending):
        # без pend-множества дубль "Linkin Park" дважды в одном пакете давал
        # двойной INSERT → UniqueViolation artist_bans_pkey → вся сессия
        # в rollback и все следующие синки падали с
        # "This Session's transaction has been rolled back".
        # Плюс уважаем надгробия: разбанённый артист не должен воскресать
        # от старого списка с другого устройства.
        try:
            _have_bans = {str(r.artist_name) for r in
                          db.query(ArtistBan).filter_by(user_id=user_id).all()}
        except Exception:
            _have_bans = set()
        pend_bans: set[str] = set(_have_bans)
        pend_bans_lower: set[str] = {str(b).strip().lower() for b in pend_bans}
        try:
            from app.db.models import TasteTombstone as _TTb
            _ban_tombs = {str(r.key or "").strip().lower() for r in
                          db.query(_TTb).filter_by(user_id=user_id, kind="ban").all()}
        except Exception:
            _ban_tombs = set()
        for _ban in (prof.get("bannedArtists") or [])[:1000]:
            _bname, _bid = "", ""
            if isinstance(_ban, dict):
                _bname = str(_ban.get("name") or _ban.get("artist_name")
                             or _ban.get("artist") or "").strip()
                _bid = str(_ban.get("id") or _ban.get("external_id")
                           or _ban.get("artist_id")
                           or _ban.get("artist_external_id") or "").strip()
            else:
                _s = str(_ban or "").strip()
                _bname, _bid = _s, ""
                if _s:
                    # Голый ID от старого десктопа? Имя резолвим сразу по трекам,
                    # чтобы в artist_name не оседал мусор вместо имени.
                    try:
                        _h = db.query(Track.artist_name).filter(
                            Track.artist_external_id == _s).first()
                        if _h and _h[0]:
                            _bname = str(_h[0]).strip()
                            _bid = _s
                    except Exception:
                        pass
            if not _bname and _bid:
                # Имени нет — пробуем взять его у треков по ID, иначе сам ID
                # (матч по ID всё равно сработает, имя подтянется бэкфиллом).
                try:
                    from app.services.artist_names import resolve_artist_name_by_id as _rn
                    _bname = (_rn(db, _bid) or "").strip() or _bid
                except Exception:
                    _bname = _bid
            # 30.12: старые клиенты шлют name = сырой Navidrome-ID (иногда
            # «name:<ID>» или id=name). Резолвим настоящее имя, иначе бан
            # сохраняется под ID и не ловит составные треки по имени.
            if _bname:
                if _bname.lower().startswith("name:"):
                    _bname = _bname[5:].strip()
                _was_id = bool(_bname) and (
                    _bname == _bid or bool(re.match(r"^[A-Za-z0-9_-]{16,}$", _bname)))
                if _was_id:
                    try:
                        from app.services.artist_names import resolve_artist_name_by_id as _rn2
                        _real = (_rn2(db, _bid or _bname) or "").strip()
                        if _real:
                            _bid = _bid or _bname
                            _bname = _real
                    except Exception:
                        pass
            if not _bname:
                continue
            _bkey = _bname[:512]
            _blow = _bkey.strip().lower()
            # Дубль в том же пакете (включая разный регистр) — пропускаем.
            if _bkey in pend_bans or _blow in pend_bans_lower:
                # ID всё равно подтягиваем, если его не было.
                if _bid:
                    try:
                        _ex = db.query(ArtistBan).filter_by(
                            user_id=user_id, artist_name=_bkey).first()
                        if _ex is not None and not getattr(
                                _ex, "artist_external_id", None):
                            _ex.artist_external_id = _bid[:128]
                    except Exception:
                        pass
                continue
            # Разбанённый ранее: старый список с другого устройства
            # не должен воскрешать бан. Клиент подтянет removed по курсору
            # и вычистит у себя; серверная истина — надгробие.
            if _blow in _ban_tombs:
                continue
            try:
                with db.begin_nested():
                    db.add(ArtistBan(user_id=user_id, artist_name=_bkey,
                                     artist_external_id=(_bid[:128] or None),
                                     reason="mobile"))
                    db.flush()
                pend_bans.add(_bkey)
                pend_bans_lower.add(_blow)
                m_banned += 1
            except Exception:
                # Дубль/гонка — бан уже есть, это не ошибка синка.
                try:
                    db.rollback()
                except Exception:
                    pass
                pend_bans.add(_bkey)
                pend_bans_lower.add(_blow)
                try:
                    _ex2 = db.query(ArtistBan).filter_by(
                        user_id=user_id, artist_name=_bkey).first()
                    if _ex2 is not None and _bid and not getattr(
                            _ex2, "artist_external_id", None):
                        _ex2.artist_external_id = _bid[:128]
                except Exception:
                    pass
        try:
            from app.services.artist_names import backfill_ban_ids as _bb
            _bb(db, user_id)
        except Exception:
            pass
        tp = db.get(_TP, user_id)
        if tp is None:
            tp = _TP(user_id=user_id)
            db.add(tp)
        # Слепок вкуса: обновляем ТОЛЬКО те поля, которые клиент реально
        # прислал. Раньше отсутствующий ключ считался «пустым» и затирал
        # снапшот (жанры/артисты/лайки/дизлайки/баны/счётчики) — а
        # apply_delta звал sync_from_mobile с профилем {} на каждой волне
        # с дельтой оценок. Итог: мобильный вкус стирался на ровном месте.
        # «Не прислал» = «не трогаем»; «прислал пустым» = «очисти».
        #
        # С 0.3.23 слепок РАЗДЕЛЁН ПО ИСТОЧНИКАМ: своя корзина у мобилы,
        # десктопа, яндекса и т.д. Раньше корзина была одна на всех, и
        # последний записавший затирал предыдущего (яндекс-импорт шёл как
        # «mobile» и стирал мобильный профиль целиком). Теперь mobile_* —
        # это СЛИЯНИЕ всех корзин, его и читает скоринг.
        _profs = dict(getattr(tp, "sync_profiles", None) or {})
        if not _profs:
            # Данные без разбивки по источникам (пишущий до 0.3.23).
            # Относим их к тому, кто писал последним, — чтобы первый же
            # новый синк не съел накопленный вкус.
            _legacy_src = str(getattr(tp, "mobile_sync_source", "") or "") or "mobile"
            _profs[_legacy_src] = {
                "genres": dict(getattr(tp, "mobile_genres", None) or {}),
                "artists": dict(getattr(tp, "mobile_artists", None) or {}),
                "liked": [str(x) for x in (getattr(tp, "mobile_liked", None) or [])],
                "disliked": [str(x) for x in (getattr(tp, "mobile_disliked", None) or [])],
                "banned": [str(x) for x in (getattr(tp, "mobile_banned", None) or [])],
                "counts": dict(getattr(tp, "mobile_counts", None) or {}),
            }
        _bucket = dict(_profs.get(source) or {})
        if "preferredGenres" in prof:
            _bucket["genres"] = {
                str(k).strip().lower(): v
                for k, v in (dict(prof.get("preferredGenres") or {}).items())}
        if "preferredArtists" in prof:
            _bucket["artists"] = dict(prof.get("preferredArtists") or {})
        if "likedSongs" in prof:
            _bucket["liked"] = [str(x) for x in (prof.get("likedSongs") or [])][:10000]
        if "dislikedSongs" in prof:
            _bucket["disliked"] = [str(x) for x in (prof.get("dislikedSongs") or [])][:10000]
        if "bannedArtists" in prof:
            _bucket["banned"] = list(prof.get("bannedArtists") or [])[:1000]
        if "artistDislikeCounts" in prof:
            _bucket["counts"] = dict(prof.get("artistDislikeCounts") or {})
        _profs[source] = _bucket
        try:
            tp.sync_profiles = _profs
        except Exception:
            # Колонки нет (fallback-режим) — работаем как раньше: слитое
            # значение всё равно попадёт в legacy-поля.
            pass
        _merged = _merged_taste_view(_profs)
        tp.mobile_genres = _merged["genres"]
        tp.mobile_artists = _merged["artists"]
        tp.mobile_liked = _merged["liked"]
        tp.mobile_disliked = _merged["disliked"]
        tp.mobile_banned = _merged["banned"]
        tp.mobile_counts = _merged["counts"]
        # Штамп времени — по источнику: mobile_synced_at только для мобилы,
        # desktop_synced_at только для десктопа. mobile_sync_source = кто
        # последним писал слепок (старые записи без метки = мобила).
        # Плюс sync_sources {source: iso} для ВСЕХ клиентов — карточка
        # автообновления показывает каждый источник своей пилюлей.
        now = datetime.utcnow()
        if _ensure_sync_cols(db):
            tp.mobile_sync_source = source
            if source == "desktop":
                tp.desktop_synced_at = now
            else:
                tp.mobile_synced_at = now
            try:
                _srcs = dict(getattr(tp, "sync_sources", None) or {})
            except Exception:
                _srcs = {}
            _srcs[source] = now.isoformat()
            # не расти бесконечно: держим 10 свежих
            if len(_srcs) > 10:
                _srcs = dict(sorted(_srcs.items(), key=lambda kv: kv[1],
                                    reverse=True)[:10])
            try:
                tp.sync_sources = _srcs
            except Exception:
                pass
        else:
            # Колонок нет и добавить не смогли — пишем только в старое поле,
            # чтобы синк не падал целиком (источник тогда не различаем).
            tp.mobile_synced_at = now
    db.flush()

    # свежие события (большой лимит — это синк истории).
    # Мобила шлёт external_id — резолвим в track_id, чужие отбрасываем.
    sync_events: list[dict] = []
    for e in (payload.get("events") or [])[:5000]:
        if not isinstance(e, dict):
            continue
        if e.get("track_id"):
            sync_events.append(e)
            continue
        tid = ext_map.get(str(e.get("external_id") or ""))
        if tid:
            sync_events.append({**e, "track_id": tid})
    ev_res = record_events(db, user_id, sync_events, limit=5000)
    # финальный проход автобана по затронутым артистам (с учётом всего пакета)
    auto_bans_extra: list[str] = []
    for artist in touched_artists:
        if _maybe_autoban(db, user_id, artist):
            auto_bans_extra.append(artist)
    db.commit()
    return {"ok": True, "source": source, "ratings_seen": r_seen, "ratings_stats": r_stats,
            "fav_added": r_fav, "dis_added": r_dis,
            "profile_liked": m_liked, "profile_disliked": m_disliked,
            "profile_banned": m_banned,
            "events_stored": ev_res.get("stored", 0),
            "auto_dislikes": ev_res.get("auto_dislikes", []),
            "auto_bans": ev_res.get("auto_bans", [])}


def _parse_since(s: str | None):
    """Курсор pull: ISO-строка серверного времени. Мусор → None (=без удалений).

    Консервативно: непонятный курсор даёт только added (как раньше),
    удалений не отдаём — лучше пропустить чистку, чем снести живое.
    """
    from datetime import datetime, timezone
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def sync_to_mobile(db, user_id: str, since: str | None = None) -> dict:
    """Слепок сервера в форме для мобилы: external ids, веса, статы по трекам.

    since — курсор прошлого pull (server_now из прошлого ответа).
    Отдаёт removed: надгробия новее курсора (разбаны/анлайки), лимит 5000.
    Без курсора — только added, как раньше (свежему клиенту чистить нечего).
    Заодно подчищает надгробия старше 30 дней и отдаёт server_now —
    клиент хранит его как курсор (часы клиентов врут, серверные — нет,
    но порядок конфликтов всё равно по монотонному id, а не по времени).
    """
    from datetime import datetime, timedelta

    from app.db.models import ArtistBan as _AB
    from app.db.models import Favorite as _Fav
    from app.db.models import MediaUser as _MU
    from app.db.models import TasteTombstone as _TT
    from app.db.models import TrackDislike as _TD
    from app.db.models import TrackStat as _TS

    u = db.get(_MU, user_id)
    if not u:
        return {"ok": False, "error": "not found"}
    now = datetime.utcnow()
    # 28.12.2026 (0.5.11): чистка taste_tombstones вынесена из sync_to_mobile в
    # фоновый scheduler (taste.purge_tombstones_batch). DELETE по большой таблице
    # на каждом sync ловил statement_timeout, а необработанный rollback оставлял
    # транзакцию aborted и валил весь sync_to_mobile (InFailedSqlTransaction -> 500).
    cursor = _parse_since(since)
    removed: list[dict] = []
    if cursor is not None:
        try:
            # savepoint: ошибка SELECT не переводит внешнюю транзакцию в aborted
            with db.begin_nested():
                rows = (db.query(_TT).filter(
                    _TT.user_id == user_id,
                    _TT.deleted_at > cursor)
                    .order_by(_TT.id.asc()).limit(5000).all())
            removed = [{"kind": str(r.kind), "key": str(r.key),
                        "aux": str(r.aux or ""),
                        "deleted_at": r.deleted_at.isoformat() + "Z"}
                       for r in rows or []]
        except Exception:
            logger.warning("sync_to_mobile: removed query failed user={}", user_id, exc_info=True)
            removed = []
    # 28.12.2026 (0.5.11): не тянем всю таблицу tracks в память на каждый sync —
    # external_id берём сразу join'ом с favorites/dislikes/track_stats.
    liked = [str(ext) for (ext,) in db.query(Track.external_id)
             .join(_Fav, _Fav.track_id == Track.id)
             .filter(_Fav.user_id == user_id).all() if ext is not None]
    disliked = [str(ext) for (ext,) in db.query(Track.external_id)
                .join(_TD, _TD.track_id == Track.id)
                .filter(_TD.user_id == user_id).all() if ext is not None]
    banned = [str(r.artist_name) for r in db.query(_AB).filter_by(user_id=user_id).all()]
    # Детально для десктопа (подтяжка банов при старте): имена + Navidrome-ID
    # + причина/дата (веб показывает значки «авто/вручную/с устройства»).
    # Поле bannedArtists выше не меняем — мобила его уже ест как строки.
    try:
        banned_detailed = [
            {"name": str(r.artist_name),
             "external_id": str(r.artist_external_id or ""),
             "reason": str(getattr(r, "reason", "") or ""),
             "created_at": (r.created_at.isoformat() + "Z")
                           if getattr(r, "created_at", None) else None}
            for r in db.query(_AB).filter_by(user_id=user_id).all()
        ]
    except Exception:
        banned_detailed = [{"name": b, "external_id": ""} for b in banned]
    stats = {}
    st_rows = (db.query(Track.external_id, _TS.plays, _TS.skips, _TS.replays,
                        _TS.seek_backs, _TS.abandons, _TS.completes)
               .join(_TS, _TS.track_id == Track.id)
               .filter(_TS.user_id == user_id).all())
    for ext, plays, skips, replays, seek_backs, abandons, completes in st_rows:
        if ext is not None:
            stats[str(ext)] = {"plays": plays, "skips": skips, "replays": replays,
                               "seek_backs": seek_backs, "abandons": abandons,
                               "completes": completes}
    prof = user_profile(db, user_id, top_n=0)
    return {"ok": True, "user_id": user_id, "username": u.username,
            "server_now": now.isoformat() + "Z",
            "likedSongs": liked, "dislikedSongs": disliked, "bannedArtists": banned,
            "bannedArtistsDetailed": banned_detailed,
            "removed": removed,
            "preferredGenres": prof.get("preferredGenres", {}),
            "preferredArtists": prof.get("preferredArtists", {}),
            "trackStats": stats,
            "counts": prof.get("counts", {})}


def purge_tombstones_batch(db, *, batch_size: int = 2000, max_batches: int = 10) -> int:
    """Батчевая чистка taste_tombstones (вызывается из scheduler, не из HTTP).

    Правила те же, что были в sync_to_mobile: like-надгробия старше 30 дней;
    dislike/ban — старше года (надгробия dislike/ban защищают от воскрешения
    стёртого крестиком дизлайка и разбаненного артиста). Каждый батч — отдельный
    commit; при ошибке rollback и выход, чтобы не держать блокировки и не
    оставлять транзакцию aborted.
    """
    from datetime import timedelta

    from sqlalchemy import and_, or_

    from app.db.models import TasteTombstone as _TT

    now = datetime.utcnow()
    cond = or_(
        and_(_TT.kind == "like", _TT.deleted_at < now - timedelta(days=30)),
        and_(_TT.kind != "like", _TT.deleted_at < now - timedelta(days=365)),
    )
    total = 0
    bs = max(100, int(batch_size))
    for _ in range(max(1, int(max_batches))):
        try:
            ids = [r[0] for r in (db.query(_TT.id).filter(cond)
                                  .order_by(_TT.id.asc()).limit(bs).all())]
            if not ids:
                break
            deleted = (db.query(_TT).filter(_TT.id.in_(ids))
                       .delete(synchronize_session=False))
            db.commit()
            total += int(deleted or 0)
            if len(ids) < bs:
                break
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            logger.warning("purge_tombstones_batch failed after {} rows", total, exc_info=True)
            break
    return total
