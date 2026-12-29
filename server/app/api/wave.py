from __future__ import annotations

import os
import threading
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.core.auth import check_body_user, require_scope

router = APIRouter(dependencies=[Depends(require_scope("wave"))])

# Живая очередь: КАЖДОЕ устройство публикует в СВОЙ слот, очередь живёт
# на клиенте (как у Яндекс Музыки), мозг только анализирует и помнит позицию.
# Раньше был один слот на юзера (last-writer-wins): телефон и десктоп
# перезаписывали друг друга, а веб тремя поллингами видел разные снапшоты —
# «Сейчас #3» спорил с «Продолжить #1». Теперь ключ — (user, device).
# Хранилище — Redis (общий для uvicorn-workers), без него — память процесса.
# TTL 10 минут на слот.
_LIVE: dict[str, dict] = {}
_LIVE_TTL_SEC = 600
_LIVE_MAX_SLOTS = 400


def _pick_non_null(mapping: dict, *names: str) -> Any:
    for name in names:
        value = mapping.get(name)
        if value is not None:
            return value
    return None


def _norm_device(v: object) -> str:
    """Стабильный id слота. Клиент обязан слать ОДИН И ТОТ ЖЕ device всегда
    (сгенерировал UUID один раз — хранит). Пусто/мусор → слот 'default'
    (совместимость со старыми клиентами)."""
    import re as _re

    s = _re.sub(r'[^a-z0-9_-]', '', str(v or '').strip().lower())
    return s[:32] or 'default'


def _live_key(user_id: str, device: str) -> str:
    return f"wave:live:{user_id}:{_norm_device(device)}"


def _live_get(user_id: str, device: str = 'default') -> dict | None:
    try:
        from app.services.queue import get_redis as _gr

        raw = _gr().get(_live_key(user_id, device))
        if raw:
            import json as _json

            d = _json.loads(raw)
            if isinstance(d, dict):
                return d
            return None
    except Exception:
        pass
    return _LIVE.get(f"{user_id}\x00{_norm_device(device)}")


def _live_age(user_id: str, entry: dict, device: str = 'default') -> float:
    try:
        from app.services.queue import get_redis as _gr

        ttl = _gr().ttl(_live_key(user_id, device))
        if ttl is not None and int(ttl) >= 0:
            return max(0.0, float(_LIVE_TTL_SEC - int(ttl)))
    except Exception:
        pass
    import time as _t

    return _t.time() - float(entry.get('ts', 0) or 0)


def _live_put(user_id: str, entry: dict, device: str = 'default') -> None:
    import time as _t

    slot = _norm_device(device)
    entry = dict(entry)
    entry['ts'] = _t.time()
    entry['device_id'] = slot
    _LIVE[f"{user_id}\x00{slot}"] = entry
    if len(_LIVE) > _LIVE_MAX_SLOTS:
        oldest = min(_LIVE, key=lambda k: _LIVE[k].get('ts', 0))
        _LIVE.pop(oldest, None)
    try:
        from app.services.queue import get_redis as _gr

        import json as _json

        _gr().setex(_live_key(user_id, slot), _LIVE_TTL_SEC, _json.dumps(entry))
    except Exception:
        pass


def _live_patch(user_id: str, patch: dict, device: str = 'default') -> None:
    """Дописать поля в слот, не затирая остальное.

    Нужно, чтобы wave_continue мог пометить слот как «играет волна»: там нет
    очереди, а обычный _live_put заменяет запись целиком и снёс бы уже
    опубликованную очередь. Пустые значения не пишем — старый клиент не
    присылает ничего, и запись не должна терять накопленное.
    """
    slot = _norm_device(device)
    cur: dict = {}
    try:
        got = _live_get(user_id, slot)
        if isinstance(got, dict):
            cur = dict(got)
    except Exception:
        cur = {}
    changed = False
    for k, v in (patch or {}).items():
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        if isinstance(v, dict) and not v:
            continue
        if cur.get(k) != v:
            cur[k] = v
            changed = True
    if changed:
        _live_put(user_id, cur, slot)


def _live_pop(user_id: str, device: str = 'default') -> None:
    _LIVE.pop(f"{user_id}\x00{_norm_device(device)}", None)
    try:
        from app.services.queue import get_redis as _gr

        _gr().delete(_live_key(user_id, device))
    except Exception:
        pass


def _live_slots(user_id: str) -> list[tuple[str, dict, float]]:
    """Все живые слоты юзера: [(device_slot, entry, age_sec)]. Протухшие
    (старше TTL) выкидываются. In-memory + Redis объединяются, побеждает
    более свежий ts."""
    import time as _t

    now = _t.time()
    found: dict[str, dict] = {}
    prefix = f"{user_id}\x00"
    for k, e in list(_LIVE.items()):
        if k.startswith(prefix) and isinstance(e, dict):
            found[k[len(prefix):]] = e
    try:
        from app.services.queue import get_redis as _gr

        import json as _json

        r = _gr()
        keys: list = []
        try:
            keys = list(r.scan_iter(f"wave:live:{user_id}:*", count=50))
        except Exception:
            try:
                keys = list(r.keys(f"wave:live:{user_id}:*") or [])
            except Exception:
                keys = []
        for k in keys:
            try:
                ks = k.decode() if isinstance(k, (bytes, bytearray)) else str(k)
                slot = ks.rsplit(':', 1)[-1] or 'default'
                raw = r.get(ks)
                if not raw:
                    continue
                d = _json.loads(raw)
                if not isinstance(d, dict):
                    continue
                prev = found.get(slot)
                if prev is None or float(d.get('ts', 0) or 0) > float(prev.get('ts', 0) or 0):
                    found[slot] = d
            except Exception:
                continue
    except Exception:
        pass
    out: list[tuple[str, dict, float]] = []
    for slot, e in found.items():
        try:
            ttl_age: float | None = None
            try:
                from app.services.queue import get_redis as _gr2

                ttl = _gr2().ttl(_live_key(user_id, slot))
                if ttl is not None and int(ttl) >= 0:
                    ttl_age = max(0.0, float(_LIVE_TTL_SEC - int(ttl)))
            except Exception:
                ttl_age = None
            age = ttl_age if ttl_age is not None else now - float(e.get('ts', 0) or 0)
        except Exception:
            age = now
        if age > _LIVE_TTL_SEC:
            continue
        out.append((slot, e, age))
    out.sort(key=lambda t: t[2])
    return out


def _live_latest(user_id: str) -> tuple[str | None, dict | None, float | None]:
    """Самый свежий слот: (device_slot, entry, age_sec)."""
    slots = _live_slots(user_id)
    if not slots:
        return None, None, None
    s, e, a = slots[0]
    return s, e, a


def _require_user(db: Session, user_id: str):
    from app.db.models import MediaUser

    try:
        uuid.UUID(str(user_id))
    except ValueError:
        # разрешаем external_id (мобильный id)
        u = db.query(MediaUser).filter(MediaUser.external_id == str(user_id)).first()
        if not u:
            raise HTTPException(400, 'invalid user_id')
        return u
    u = db.get(MediaUser, str(user_id))
    if not u:
        raise HTTPException(404, 'user not found')
    return u


# Ограничитель одновременных пересчётов волны: пока выдача медленная, плеер
# повторяет запрос, и несколько параллельных волн держат пул БД и CPU,
# замедляя друг друга (лавина). Лишний запрос сразу получает 429, без
# ожидания слота (ждать, держа открытую транзакцию, — ещё хуже); клиент
# уходит в локальный фолбэк и вернётся с новой волной позже.
# WAVE_MAX_CONCURRENCY=0 выключает ограничитель. Лимит на процесс:
# 2 воркера × 2 = 4 одновременные волны на весь backend.
_WAVE_MAX_CONCURRENCY_ENV = "WAVE_MAX_CONCURRENCY"


def _make_wave_limiter():
    raw = (os.environ.get(_WAVE_MAX_CONCURRENCY_ENV) or "2").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 2
    return threading.BoundedSemaphore(n) if n > 0 else None


_WAVE_LIMITER = _make_wave_limiter()


def _acquire_wave_slot():
    limiter = _WAVE_LIMITER
    if limiter is None:
        return None
    if not limiter.acquire(blocking=False):
        raise HTTPException(
            429,
            "wave is busy, retry in a few seconds",
            headers={"Retry-After": "5"},
        )
    return limiter


def _release_wave_slot(limiter) -> None:
    if limiter is not None:
        try:
            limiter.release()
        except Exception:
            pass


# 0.5.11: single-flight на пользователя. Раньше два uvicorn-воркера (pid 8 и 9)
# одновременно считали /api/wave/continue одному и тому же пользователю: CPU/БД
# умножались, оба запроса шли 30-130 с и падали в 500. Персональность не
# страдает: блокируется только ПАРАЛЛЕЛЬНЫЙ дубль того же user_id; другой
# пользователь считается параллельно, следующий запрос после завершения — тоже.
_USER_WAVE_LOCK_TTL_SEC = 240
_USER_WAVE_LOCKS: set[str] = set()
_USER_WAVE_LOCKS_GUARD = threading.Lock()


def _user_lock_key(user_id: str) -> str:
    return f"wave:lock:{user_id}"


def _acquire_user_wave_lock(user_id: str) -> str | None:
    """Redis SET NX (между воркерами); без Redis — in-process set."""
    token = uuid.uuid4().hex
    try:
        from app.services import queue as _q

        r = getattr(_q, "_redis_client", None)
        if r is not None:
            if r.set(_user_lock_key(user_id), token, nx=True, ex=_USER_WAVE_LOCK_TTL_SEC):
                return f"redis:{token}"
            return None
    except Exception:
        pass
    with _USER_WAVE_LOCKS_GUARD:
        if user_id in _USER_WAVE_LOCKS:
            return None
        _USER_WAVE_LOCKS.add(user_id)
    return f"mem:{token}"


def _release_user_wave_lock(user_id: str, lock: str | None) -> None:
    if not lock:
        return
    kind, _, token = lock.partition(":")
    if kind == "redis":
        try:
            from app.services import queue as _q

            r = getattr(_q, "_redis_client", None)
            if r is not None:
                # compare-and-delete: не снимаем чужой лок, если наш уже истёк по TTL
                r.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('del', KEYS[1]) else return 0 end",
                    1, _user_lock_key(user_id), token,
                )
        except Exception:
            pass
        return
    with _USER_WAVE_LOCKS_GUARD:
        _USER_WAVE_LOCKS.discard(user_id)


@router.post('/continue')
def wave_continue(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Аддитивная волна: клиент шлёт что уже есть + дельту, сервер докладывает.

    Body: {user_id, queue[], current_track_id?, count=20,
      settings{activity, characteristic, mood, language},
      exclude_ids[], recent_events[], ratings_delta[], profile_version?}
    """
    from app.services import wave as _wave

    user_id = str((payload or {}).get('user_id') or '')
    if not user_id:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    # Какой слот запросил волну. Без этого мозг не может пометить слот, и
    # принимающее устройство не понимает, что продолжает Мою волну, а не
    # пользовательский плейлист.
    dev = _norm_device((payload or {}).get('device'))
    _ulock = _acquire_user_wave_lock(str(u.id))
    if _ulock is None:
        raise HTTPException(
            429,
            "wave is already computing for this user, retry in a few seconds",
            headers={"Retry-After": "3"},
        )
    _slot = None
    try:
        _slot = _acquire_wave_slot()
        # Общие пилюли волны: чего запрос не прислал — доберём из stored
        # (настроил на мобильном — ПК подхватит). Явный ключ запроса
        # побеждает даже пустым («авто» здесь — значит «авто»).
        from app.services import wave_settings as _wset

        _delta = _wset.settings_delta(db, str(u.id),
                                      (payload or {}).get('settings'))
        _eff = _delta['settings']
        p = payload or {}
        radio_session_id = _pick_non_null(p, 'radio_session_id', 'radioSessionId')
        base_seed = _pick_non_null(p, 'base_seed', 'baseSeed')
        # Карточки каталога: decade — жёсткий фильтр эпохи, card_id — метка
        # для метрик, playlist_name — имя очереди на устройствах. Без них
        # всё это None/пусто, и обычная волна идёт прежним путём.
        _decade_req = _pick_non_null(p, 'decade', 'decadeStart')
        _card_req = _pick_non_null(p, 'card_id', 'cardId')
        _playlist_name_req = _pick_non_null(p, 'playlist_name', 'playlistName')
        # --- тёплая пачка: мгновенная отдача предрассчитанного (Redis).
        # Только без rebuild и без смены пилюль: скипы/дрейф/настройки —
        # честный синхронный путь ниже. Любой сбой -> промах -> синхронно.
        # Управляется тумблером 'warm' в веб-панели (по умолчанию выключен).
        _warm_result = None
        try:
            from app.services import warm_batch as _wb
            if _wb.enabled(db):
                _current_id = p.get('current_track_id') or p.get('currentTrackId')
                _count_req = int(p.get('count') or 20)
                _rebuild_req = _pick_non_null(p, 'rebuild_reason', 'rebuildReason')
                _ratings_req = list(p.get('ratings_delta') or p.get('ratingsDelta') or [])
                _events_req = list(p.get('recent_events') or p.get('recentEvents') or [])
                # Скипы/дизлайки меняют настроение — их всегда ведём синхронно,
                # иначе тёплая пачка «не заметит» реакцию пользователя.
                _neg_events = any(
                    str(e.get('action') or '') in ('skip', 'dislike', 'abandon')
                    for e in _events_req if isinstance(e, dict))
                if (not _delta['settings_changed'] and not _rebuild_req
                        and not _ratings_req and not _neg_events
                        and not _decade_req and not _card_req):
                    _warm = _wb.get(str(u.id), _current_id, _eff, _count_req,
                                    radio_session_id, db=db)
                    if _warm:
                        _wt = _wb.filter_for_request(
                            _warm, list(p.get('queue') or []),
                            list(p.get('exclude_ids') or p.get('excludeIds') or []),
                            _count_req)
                        if _wt:
                            # Позиции после фильтрации могли измениться —
                            # пересчитываем, чтобы аналитика не поплыла.
                            for _i, _t in enumerate(_wt):
                                _t['rendered_position'] = _i
                                _t['renderedPosition'] = _i
                                _t['rendered'] = _i
                                _t['rank'] = _i
                            _scope_rsid = (str(radio_session_id).strip()
                                           if radio_session_id else None)
                            _applied = _wave.apply_delta(
                                db, str(u.id), _ratings_req,
                                _events_req, _scope_rsid)
                            try:
                                from app.services import rec_feedback as _rfb
                                _rfb.mark_served(
                                    db, str(u.id), _wt, source='wave',
                                    session_id=p.get('session_id') or p.get('sessionId'),
                                    radio_session_id=radio_session_id,
                                    batch_id=_pick_non_null(p, 'batch_id', 'batchId'),
                                    sequence=_pick_non_null(p, 'sequence', 'batchSequence', 'batch_sequence'),
                                    event_id=_pick_non_null(p, 'event_id', 'eventId'),
                                    play_id=_pick_non_null(p, 'play_id', 'playId'),
                                    rendered_position=_pick_non_null(p, 'rendered_position', 'renderedPosition'),
                                    settings_snapshot=dict(_eff),
                                    change_reason=_pick_non_null(p, 'change_reason', 'changeReason'),
                                    id_for_from=_pick_non_null(p, 'id_for_from', 'idForFrom'),
                                )
                            except Exception:
                                pass
                            _warm_result = dict(_warm)
                            _warm_result['tracks'] = _wt
                            _warm_result['applied'] = _applied
                            _warm_result['warm'] = True
                            _warm_result['count_effective'] = len(_wt)
                            _warm_result['session_id'] = p.get('session_id') or p.get('sessionId')
                            _warm_result['radio_session_id'] = radio_session_id
                            _warm_result['batch_id'] = _pick_non_null(p, 'batch_id', 'batchId')
                            _warm_result['sequence'] = _pick_non_null(p, 'sequence', 'batchSequence', 'batch_sequence')
                            _warm_result['event_id'] = _pick_non_null(p, 'event_id', 'eventId')
                            _warm_result['play_id'] = _pick_non_null(p, 'play_id', 'playId')
                            _warm_result['rendered_position'] = _pick_non_null(p, 'rendered_position', 'renderedPosition')
                            _warm_result['change_reason'] = _pick_non_null(p, 'change_reason', 'changeReason')
                            _warm_result['id_for_from'] = _pick_non_null(p, 'id_for_from', 'idForFrom')
                            try:
                                _wb.speculate(
                                    user_id=str(u.id),
                                    queue=list(p.get('queue') or []),
                                    served_tracks=_wt, settings=_eff,
                                    count=_count_req,
                                    radio_session_id=radio_session_id,
                                    base_seed=base_seed, db=db)
                            except Exception:
                                pass
        except Exception:
            _warm_result = None
        result = _warm_result if _warm_result is not None else _wave.wave_continue(
            db, str(u.id),
            queue=list(p.get('queue') or []),
            current_track_id=p.get('current_track_id') or p.get('currentTrackId'),
            count=int(p.get('count') or 20),
            settings=_eff,
            exclude_ids=list(p.get('exclude_ids') or p.get('excludeIds') or []),
            recent_events=list(p.get('recent_events') or p.get('recentEvents') or []),
            ratings_delta=list(p.get('ratings_delta') or p.get('ratingsDelta') or []),
            session_id=p.get('session_id') or p.get('sessionId'),
            radio_session_id=radio_session_id,
            batch_id=_pick_non_null(p, 'batch_id', 'batchId'),
            sequence=_pick_non_null(p, 'sequence', 'batchSequence', 'batch_sequence'),
            event_id=_pick_non_null(p, 'event_id', 'eventId'),
            play_id=_pick_non_null(p, 'play_id', 'playId'),
            rendered_position=_pick_non_null(p, 'rendered_position', 'renderedPosition'),
            rebuild_reason=_pick_non_null(p, 'rebuild_reason', 'rebuildReason'),
            change_reason=_pick_non_null(p, 'change_reason', 'changeReason'),
            id_for_from=_pick_non_null(p, 'id_for_from', 'idForFrom'),
            settings_changed=bool(_delta['settings_changed']),
            changed_keys=list(_delta['changed_keys']),
            settings_version=int(_delta.get('version') or 1),
            base_seed=base_seed,
            decade=_decade_req,
            card_id=_card_req,
        )
        # result может быть None — раньше он сразу шлёлся в **, и None бы
        # уронил бы ответ. Теперь проверяем до распаковки.
        result = result or {}
        # Кэш повтора + предрасчёт СЛЕДУЮЩЕЙ пачки, пока юзер слушает.
        # Ошибка не влияет на ответ; выключено тумблером 'warm'.
        try:
            if (result.get('tracks') and not result.get('warm')
                    and not _decade_req and not _card_req):
                from app.services import warm_batch as _wb2
                if _wb2.enabled(db):
                    _wb2.put(str(u.id),
                             p.get('current_track_id') or p.get('currentTrackId'),
                             _eff, int(p.get('count') or 20), result,
                             radio_session_id, db=db)
                    _wb2.speculate(
                        user_id=str(u.id),
                        queue=list(p.get('queue') or []),
                        served_tracks=result['tracks'], settings=_eff,
                        count=int(p.get('count') or 20),
                        radio_session_id=radio_session_id,
                        base_seed=base_seed, db=db)
        except Exception:
            pass
        # A: сохраняем состояние сессии (Rotor-подобный контракт). Ошибка
        # телеметрии не должна ронять саму выдачу — best effort.
        try:
            from app.services import wave_session as _wsess

            _sess = _wsess.upsert_session(
                db, user_id=str(u.id), radio_session_id=radio_session_id,
                device_id=dev, settings=_eff,
                changed_keys=list(_delta['changed_keys']),
                accepted_seeds=result.get('accepted_seeds'),
                seeds=result.get('seeds'),
                queue=list(p.get('queue') or []),
                current_track_id=p.get('current_track_id') or p.get('currentTrackId'),
                batch_id=_pick_non_null(p, 'batch_id', 'batchId'),
                sequence=_pick_non_null(p, 'sequence', 'batchSequence', 'batch_sequence'),
                id_for_from=result.get('id_for_from') or _pick_non_null(p, 'id_for_from', 'idForFrom'),
                rebuild_reason=result.get('rebuild_reason'),
                base_seed=base_seed,
            )
            if _sess:
                result['wave_session'] = _sess
        except Exception:
            pass
        try:
            from app.db.database import release_read_only_transaction as _release_read_only

            _release_read_only(db)  # DB phase done; don't hold checkout during Redis.
        except Exception:
            pass
        # Помечаем слот: с этого момента очередь, которую он опубликует, —
        # Моя волна с конкретными пилюлями. Настройки отдаём словарём, а не
        # строкой: подписи формирует клиент своими же waveLabel.
        if result.get('rebuild') and dev:
            # Крупное изменение вкуса/сессии — сбрасываем старый слот, чтобы клиент пересобрал очередь.
            _live_pop(str(u.id), dev)
        elif dev and result.get('tracks'):
            _live_patch(str(u.id), {
                'is_wave': True,
                'playlist_name': str(_playlist_name_req)[:120] if _playlist_name_req else 'Моя волна',
                'card_id': str(_card_req)[:64] if _card_req else None,
                'wave_settings': dict(_eff) if isinstance(_eff, dict) else None,
            }, dev)
        return {'ok': True, 'user_id': str(u.id), **result}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        from app.core.logging import get_logger as _gl
        _gl('api.wave').exception('wave continue failed')
        raise HTTPException(500, f'wave failed: {str(e)[:300]}')
    finally:
        _release_wave_slot(_slot)
        _release_user_wave_lock(str(u.id), _ulock)
        try:
            _wtimer = db.info.pop("wave_timer", None)
            if _wtimer is not None:
                _wtimer.log()
        except Exception:
            pass


@router.get('/catalog')
def wave_catalog(user_id: str, request: Request = None,
                 db: Session = Depends(get_db)):
    """Каталог готовых волн/плейлистов для веба и плееров.

    Карточка — пресет с кнопкой play (`/api/wave/continue`), не готовый поток.
    Пилот: жёсткая «Волна 2010-е» (только 2010–2019) + плейлист-снимок.
    """
    from app.services import wave_catalog as _catalog

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    return _catalog.build_catalog(db, str(u.id))


@router.get('/options')
def wave_options(db: Session = Depends(get_db), user_id: str | None = None,
                 request: Request = None):
    """Каталог опций волны для плеера (канон — сервер, а не зашитые списки).

    Старые поля {code,label,hint} сохраняются. Аддитивно добавляются
    {value,name,serializedSeed,unspecified,restrictions2,currentValue} на
    каждую опцию и version сверху — чтобы внешние клиенты могли构建一个
    Rotor-подобный seeds-контракт без зашитых списков.

    Для currentValue/version делается одно чтение wave_settings по user_id;
    без user_id дополнительных запросов к БД нет.
    """
    from app.services import wave as _wave

    current: dict = {}
    version = None
    if user_id:
        if request is not None:
            check_body_user(getattr(request.state, "brain_token", None), user_id)
        from app.services import wave_settings as _wset

        _s = _wset.get_settings(db, str(user_id))
        current = _s.get("settings") or {}
        version = _s.get("version")

    def _decorate(items: list, seed_name: str, settings_key: str) -> list:
        out: list = []
        for item in items or []:
            code = str(item.get("code") or "")
            row = dict(item)
            row.update({
                "value": code,
                "name": row.get("name") or row.get("label"),
                "serializedSeed": f"{seed_name}:{code}" if seed_name and code else None,
                "unspecified": not bool(code),
                "restrictions2": {},
                "currentValue": bool(code) and str(current.get(settings_key) or "") == code,
            })
            out.append(row)
        return out

    try:
        from app.api.library import list_moods as _moods

        moods = _moods(db).get("moods", [])
    except Exception:
        moods = []
    return {"ok": True,
            "activities": _decorate(_wave.ACTIVITY_CATALOG, 'activity', 'activity'),
            "characteristics": _decorate(_wave.CHARACTERISTIC_CATALOG,
                                         'settingDiversity', 'characteristic'),
            "languages": _decorate(_wave.LANGUAGE_CATALOG, 'settingLanguage', 'language'),
            "moods": _decorate(moods, 'settingMoodEnergy', 'mood'),
            "version": version}


@router.get('/seeds')
def wave_seeds(user_id: str, request: Request, characteristic: str | None = None,
               limit: int = 5, db: Session = Depends(get_db)):
    """Сиды волны для клиента (топ+recent+random как в мобиле)."""
    from app.services import wave as _wave

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    seeds = _wave.select_seeds(db, str(u.id), characteristic,
                               limit=max(1, min(10, int(limit or 5))))
    return {'ok': True, 'user_id': str(u.id), 'seeds': seeds}


@router.get('/settings')
def wave_settings_get(user_id: str, request: Request, db: Session = Depends(get_db)):
    """Общие настройки волны (одни на всех устройствах).

    {settings{mood?, activity?, characteristic?, language?}, version, updated_at}.
    Клиент читает при старте плеера; пишет — при смене пилюль.
    """
    from app.services import wave_settings as _wset

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    return {'ok': True, 'user_id': str(u.id), **_wset.get_settings(db, str(u.id))}


@router.put('/settings')
@router.post('/settings')
def wave_settings_put(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Сохранить пилюли волны (merge). Пустая строка стирает пилюлю.

    Body: {user_id, settings{mood?, activity?, characteristic?, language?}}.
    PUT {} — сброс для всех устройств (version растёт, очередь
    перестраивается следующей докруткой).
    POST — алиас PUT для мобильных клиентов (405-фикс 0.3.10).
    """
    from app.services import wave_settings as _wset

    user_id = str((payload or {}).get('user_id') or '')
    if not user_id:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    patch = (payload or {}).get('settings')
    if patch is not None and not isinstance(patch, dict):
        raise HTTPException(400, 'settings must be an object')
    return {'ok': True, 'user_id': str(u.id),
            **_wset.save_settings(db, str(u.id), patch or {})}


@router.delete('/settings')
def wave_settings_delete(user_id: str, request: Request, db: Session = Depends(get_db)):
    """Сброс настроек волны для всех устройств (то же, что PUT {})."""
    from app.services import wave_settings as _wset

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    return {'ok': True, 'user_id': str(u.id),
            **_wset.reset_settings(db, str(u.id))}



@router.post('/preset')
def wave_preset(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Простой пресет настроения/активности для голосового клиента/колонки.

    payload: {user_id, preset: "calm|energetic|happy|sad|work|road|sport|sleep|party|auto"}
    Маппит пресет на wave settings (mood/activity) и поднимает version (клиент пересоберёт волну).
    """
    from app.services import wave_settings as _ws

    uid = str((payload or {}).get('user_id') or '')
    if not uid:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), uid)
    _require_user(db, uid)

    preset = str((payload or {}).get('preset') or '').strip().lower()
    aliases = {
        'calm': 'calm', 'спокойнее': 'calm', 'спокойная': 'calm', 'спокойно': 'calm', 'тише': 'calm',
        'energetic': 'energetic', 'энергичнее': 'energetic', 'энергия': 'energetic', 'бодрее': 'energetic',
        'happy': 'happy', 'веселее': 'happy', 'весело': 'happy',
        'sad': 'sad', 'грустнее': 'sad', 'грустно': 'sad',
        'work': 'work', 'focus': 'work', 'работа': 'work', 'для работы': 'work',
        'study': 'study', 'учеба': 'study', 'для учебы': 'study',
        'road': 'commute', 'drive': 'commute', 'дорога': 'commute', 'для дороги': 'commute', 'в дороге': 'commute',
        'sport': 'workout', 'workout': 'workout', 'тренировка': 'workout', 'спорт': 'workout',
        'sleep': 'sleep', 'сон': 'sleep', 'для сна': 'sleep',
        'party': 'party', 'вечеринка': 'party',
        'rest': 'rest', 'отдых': 'rest',
        'auto': 'auto', 'reset': 'auto', 'как сейчас': 'auto', 'обычно': 'auto',
    }
    key = aliases.get(preset, preset)
    mood_map = {'calm': 'calm', 'energetic': 'energetic', 'happy': 'happy', 'sad': 'sad'}
    activity_map = {
        'work': 'work', 'study': 'study', 'commute': 'commute', 'workout': 'workout',
        'sleep': 'sleep', 'party': 'party', 'rest': 'rest',
    }
    patch = {}
    if key in mood_map:
        patch = {'mood': mood_map[key], 'activity': ''}
    elif key in activity_map:
        patch = {'activity': activity_map[key]}
    elif key == 'auto':
        patch = {'mood': '', 'activity': ''}
    else:
        raise HTTPException(400, f'unknown preset: {preset}')

    saved = _ws.save_settings(db, uid, patch)
    return {'ok': True, 'user_id': uid, 'preset': preset, 'applied': patch, **saved}

@router.post('/publish')
def wave_publish(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Клиент публикует свою живую очередь в СВОЙ слот — веб показывает её на /wave.

    Body: {user_id, queue[] (external_id или uuid), current_track_id?,
           position_sec?, duration_sec?, device?, paused?}.

    device — СТАБИЛЬНЫЙ id плеера (сгенерировал UUID один раз — шлёшь всегда).
    Каждый device — отдельный слот: телефон и десктоп друг друга НЕ затирают.
    Без device — слот 'default' (старые клиенты).

    position_sec — это и есть handoff: клиент сообщает, на какой секунде стоит
    трек, и другое устройство может продолжить с того же места.
    """
    user_id = str((payload or {}).get('user_id') or '')
    if not user_id:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    uid = str(u.id)
    try:
        from app.db.database import release_read_only_transaction as _release_read_only

        _release_read_only(db)  # don't hold PostgreSQL while doing Redis I/O
    except Exception:
        pass
    queue = [str(x) for x in (list((payload or {}).get('queue') or [])[:100]) if str(x)]
    cur = (payload or {}).get('current_track_id')
    slot = _norm_device((payload or {}).get('device'))
    def _int(v):
        try:
            return max(0, int(v)) if v is not None else None
        except (TypeError, ValueError):
            return None
    pri = (payload or {})
    prev = _live_get(uid, slot) or {}
    prev_name = prev.get('playlist_name')
    prev_set = prev.get('wave_settings')
    cli_name = str(pri.get('playlist_name') or '').strip()[:120]
    cli_set = pri.get('wave_settings')
    cli_set = cli_set if isinstance(cli_set, dict) and cli_set else None
    cli_card = str(pri.get('card_id') or '').strip()[:64] or None
    _live_put(uid, {'queue': queue,
                          'current_track_id': str(cur) if cur else None,
                          'position_sec': _int(pri.get('position_sec')),
                          'duration_sec': _int(pri.get('duration_sec')),
                          'device': str(pri.get('device') or '')[:64] or None,
                          'paused': bool(pri.get('paused')),
                          # Природа ленты. Пометка мозга (wave_continue)
                          # побеждает: старый клиент всегда присылает
                          # is_wave=false и иначе стёр бы её сам у себя.
                          'is_wave': bool(pri.get('is_wave')) or bool(prev.get('is_wave')),
                          'playlist_name': cli_name or prev_name,
                          'wave_settings': cli_set or prev_set,
                           'card_id': cli_card or prev.get('card_id'),
                          # Сид радио (трек/артист) — иначе принимающее
                          # устройство продолжит ленту по вкусу, а не по сиду.
                          'radio_seed': str(pri.get('radio_seed') or '').strip()[:160] or None},
              device=slot)
    return {'ok': True, 'user_id': uid, 'queued': len(queue), 'device_id': slot}


def _devices_summary(user_id: str, db=None) -> list[dict]:
    """Кратко по всем живым слотам: что показать в селекторе устройств.

    display_name — своё имя из /api/me/devices, если есть, иначе сырая метка
    плеера. Плеерам (телефон: «Продолжить с …») имя достаётся бесплатно в уже
    существующем опросе — отдельного запроса не нужно.
    """
    names: dict[str, str] = {}
    if db is not None:
        try:
            from app.db.models import DeviceName

            names = {
                d.device_slot: d.display_name
                for d in db.query(DeviceName).filter(DeviceName.owner_user_id == user_id).all()
            }
        except Exception:
            names = {}
        # No PostgreSQL query is needed while scanning Redis live slots.
        try:
            from app.db.database import release_read_only_transaction as _release_read_only

            _release_read_only(db)
        except Exception:
            pass
    out: list[dict] = []
    for slot, e, age in _live_slots(user_id):
        q = [str(x) for x in (e.get('queue') or []) if str(x)]
        raw = e.get('device') or slot
        out.append({'device_id': slot,
                    'device': raw,
                    'display_name': names.get(slot) or raw,
                    'renamed': slot in names,
                    'age_sec': int(age),
                    'queue_len': len(q),
                    'paused': bool(e.get('paused')),
                    'is_wave': bool(e.get('is_wave')),
                    'playlist_name': e.get('playlist_name') or None,
                     'card_id': e.get('card_id') or None})
    return out


@router.get('/resume')
def wave_resume(user_id: str, request: Request, device: str | None = None,
                db: Session = Depends(get_db)):
    """Откуда продолжить прослушивание на другом устройстве.

    ?device=<slot> — конкретный плеер; без него — самый свежий слот.
    Отдаёт: трек, позицию в секундах, очередь и «свежесть» (age_sec), плюс
    devices[] — все живые плееры для селектора. Если клиент давно не
    публиковал очередь, отдаём stale=True — продолжать вслепую не стоит.
    """
    from app.services.track_resolve import get_track as _gt

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    devices = _devices_summary(str(u.id), db)
    slot: str | None = _norm_device(device) if device else None
    entry: dict | None = None
    age: float | None = None
    if slot:
        entry = _live_get(str(u.id), slot)
        if entry is not None:
            age = _live_age(str(u.id), entry, slot)
            if age > _LIVE_TTL_SEC:
                entry, age = None, None
    else:
        slot, entry, age = _live_latest(str(u.id))
    if not entry or age is None:
        return {'ok': True, 'user_id': str(u.id), 'available': False,
                'reason': 'нет опубликованной очереди (клиент не публиковал или TTL истёк)',
                'age_sec': None, 'stale': True, 'device_id': slot,
                'devices': devices}
    stale = age > _LIVE_TTL_SEC
    cur_raw = str(entry.get('current_track_id') or '')
    track = None
    if cur_raw:
        try:
            track = _gt(db, cur_raw)
        except Exception:
            track = None
    pos = entry.get('position_sec')
    dur = entry.get('duration_sec')
    try:
        pos = int(pos) if pos is not None else None
    except (TypeError, ValueError):
        pos = None
    try:
        dur = int(dur) if dur is not None else (track.duration_sec if track is not None else None)
    except (TypeError, ValueError):
        dur = None
    if track is not None and dur is None:
        dur = track.duration_sec
    if pos is not None and dur:
        pos = min(max(0, pos), max(0, int(dur) - 3))
    # Очередь после текущего трека — чтобы продолжить не одним треком, а потоком.
    rest: list[str] = []
    if cur_raw:
        try:
            idx = [str(x) for x in (entry.get('queue') or [])].index(cur_raw)
        except ValueError:
            idx = -1
        rest = [str(x) for x in (list(entry.get('queue') or [])[idx + 1:] or []) if str(x)]
    return {
        'ok': True,
        'user_id': str(u.id),
        'available': bool(track is not None),
        'stale': bool(stale),
        'age_sec': int(age),
        'device': entry.get('device'),
        'device_id': slot,
        'devices': devices,
        'paused': bool(entry.get('paused')),
        # Природа ленты. Раньше отдавалась только очередь, и принимающее
        # устройство не знало, волна это или пользовательский плейлист:
        # имя обрезалось до «Продолжить · Телефон», isMyWave давал false,
        # шапка писала «Моя коллекция».
        'is_wave': bool(entry.get('is_wave')),
        'playlist_name': entry.get('playlist_name'),
        'card_id': entry.get('card_id'),
        'wave_settings': entry.get('wave_settings') or None,
        'radio_seed': entry.get('radio_seed') or None,
        'track': ({
            'track_id': str(track.id),
            'title': track.title,
            'artist_name': track.artist_name,
            'album_name': track.album_name,
            'cover_art_id': track.cover_art_id,
            'external_id': track.external_id,
            'duration_sec': dur,
        } if track is not None else None),
        'position_sec': pos,
        'position_ratio': (round(pos / dur, 3) if (pos is not None and dur) else None),
        'queue': rest[:50],
    }


@router.get('/feedback')
def wave_feedback(user_id: str | None = None, request: Request = None, days: int = 7,
                  source: str | None = None, db: Session = Depends(get_db)):
    """Метрики волны: скипы <30 c, дослушивания, лайки + разбивка по причинам.

    Без этого улучшать скоринг нечем — правки приходилось проверять на глаз.
    """
    from app.services import rec_feedback as _rfb

    if user_id:
        check_body_user(getattr(getattr(request, "state", None), "brain_token", None), user_id)
        u = _require_user(db, user_id)
        target = str(u.id)
    else:
        # Без user_id — сводка по всем пользователям. Роутер защищён скоупом
        # wave, который выдаётся и обычному пользователю, поэтому:
        #   * info is None  → авторизация выключена (доверенная LAN), доступ
        #     и так открыт каждому — сужать тут нечего, отдаём сводку по всем.
        #     Раньше здесь стоял 403, из-за чего выбор «все пользователи» в UI
        #     упирался в ошибку на любой стенде без BRAIN_API_TOKEN.
        #   * info есть     → админ видит всех, остальные только себя.
        # Берём info из request.state (его уже выставил require_scope и он
        # понимает и Bearer-заголовок, и ?token=). Повторный вызов
        # _auth_state(request, None) здесь был дырой: creds=None игнорировал
        # заголовок, header-юзер получал info=None и видел чужие данные.
        info = getattr(getattr(request, "state", None), "brain_token", None) \
            if request is not None else None
        if info is None:
            target = None
        elif not info.get("is_admin"):
            owner = (info or {}).get("owner_user_id")
            if not owner:
                raise HTTPException(403, "token bound to another user")
            target = str(owner)
        else:
            target = None
    return {'ok': True, **_rfb.summary(db, user_id=target, days=days, source=source)}


@router.get('/taste-feedback')
def wave_taste_feedback_get(user_id: str, request: Request,
                            db: Session = Depends(get_db)):
    """0.5.18: явные ручки вкуса пользователя (artist/genre/mood/tag)."""
    from app.services import feedback_controls as _fc

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    return {'ok': True, 'user_id': str(u.id),
            'feedback': _fc.get_map(db, str(u.id))}


@router.post('/taste-feedback')
def wave_taste_feedback_post(payload: dict, request: Request,
                             db: Session = Depends(get_db)):
    """Записать сигнал: {user_id, kind, value, action: more|less|clear}.

    «Больше такого» = +1, «меньше такого / не в этом вайбе» = -1 (кламп ±3);
    clear снимает сигнал. Применяется в score_candidates мягким бустом/штрафом.
    """
    from app.services import feedback_controls as _fc

    body = payload or {}
    user_id = str(body.get('user_id') or '')
    if not user_id:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    try:
        res = _fc.set_signal(db, str(u.id), str(body.get('kind') or ''),
                             body.get('value'), str(body.get('action') or ''))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {'ok': True, 'user_id': str(u.id), **res}


@router.get('/live')
def wave_live(user_id: str, request: Request, device: str | None = None,
              db: Session = Depends(get_db)):
    """Живая очередь устройства + обогащение для веба. age_sec — свежесть.

    ?device=<slot> — конкретный плеер; без него — самый свежий слот.
    devices[] — все живые плееры (селектор устройств на вебе).
    """
    from datetime import datetime as _dt, timezone as _dt_tz

    from app.services.track_resolve import get_track as _gt

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    devices = _devices_summary(str(u.id), db)
    slot: str | None = _norm_device(device) if device else None
    entry: dict | None = None
    age: float | None = None
    if slot:
        entry = _live_get(str(u.id), slot)
        if entry is not None:
            age = _live_age(str(u.id), entry, slot)
            if age > _LIVE_TTL_SEC:
                entry, age = None, None
    else:
        slot, entry, age = _live_latest(str(u.id))

    def _empty(extra=None):
        base = {'ok': True, 'user_id': str(u.id), 'queue': [], 'current': 0,
                'age_sec': None, 'current_track_id': None,
                'position_sec': None, 'duration_sec': None,
                'device': None, 'device_id': slot, 'paused': False,
                'devices': devices}
        if extra:
            base.update(extra)
        return base
    if not entry or age is None:
        return _empty()
    if age > _LIVE_TTL_SEC:
        if slot:
            _live_pop(str(u.id), slot)
        return _empty({'age_sec': int(age), 'stale': True})
    tracks: list[dict] = []
    cur_idx = 0
    cur_raw = str(entry.get('current_track_id') or '')
    found: list = []
    # Было до 50 последовательных get_track (по 1-2 запроса каждый) —
    # держали слот пула и раздували latency поллинга. Батчим в 2 запроса.
    try:
        from app.db.models import Track as _TrackLive
        from app.services.track_resolve import is_uuid as _is_uuid_live

        _raws: list[str] = [str(r) for r in (entry.get('queue') or []) if str(r)][:100]
        _by_ext: dict[str, Any] = {}
        _by_id: dict[str, Any] = {}
        if _raws:
            try:
                for t in db.query(_TrackLive).filter(
                        _TrackLive.external_id.in_(_raws)).all():
                    _by_ext[str(t.external_id)] = t
            except Exception:
                pass
            _uuids = [s for s in _raws if s not in _by_ext and _is_uuid_live(s)]
            if _uuids:
                try:
                    for t in db.query(_TrackLive).filter(
                            _TrackLive.id.in_(_uuids)).all():
                        _by_id[str(t.id)] = t
                except Exception:
                    pass
        _ordered = [(_by_ext.get(s) or _by_id.get(s)) for s in _raws]
    except Exception:
        _raws, _ordered = [], []
    # Дедуп зеркала: телефон может прислать одну песню дважды
    # (разные row id / external_id после перескана). Режем и по track_id,
    # и по нормализованному «артист — название» как в wave_continue.
    seen_ids: set[str] = set()
    seen_keys: set[tuple] = set()
    try:
        from app.services.dedup import norm_text as _norm_text
    except Exception:
        _norm_text = None  # type: ignore
    for raw, t in zip(_raws, _ordered):
        if t is None:
            continue
        tid = str(t.id)
        if tid in seen_ids:
            continue
        if _norm_text is not None:
            try:
                k = (_norm_text(t.artist_name), _norm_text(t.title))
            except Exception:
                k = None
            if k and (not k[0] or not k[1]):
                k = None
            if k and k in seen_keys:
                continue
            if k:
                seen_keys.add(k)
        seen_ids.add(tid)
        found.append((str(raw), t))
        if len(found) >= 50:
            break
    # Настроение/энергия/темп из sonic+AI анализа — иначе на вебе «без настроения».
    feats: dict[str, Any] = {}
    try:
        from app.db.models import TrackFeatures as _TF

        feats = {str(f.track_id): f for f in
                 db.query(_TF).filter(
                     _TF.track_id.in_([str(t.id) for _, t in found])).all()}
    except Exception:
        feats = {}
    # Оценки пользователя — чтобы веб показывал ♥/👎 и было видно,
    # что лайк с телефона долетел (иначе зеркало молчит об оценках).
    liked: set[str] = set()
    disliked: set[str] = set()
    try:
        from app.db.models import Favorite as _Fav
        from app.db.models import TrackDislike as _Dis

        _ids = [str(t.id) for _, t in found]
        if _ids:
            liked = {str(r.track_id) for r in
                     db.query(_Fav).filter(_Fav.user_id == str(u.id),
                                           _Fav.track_id.in_(_ids)).all()}
            disliked = {str(r.track_id) for r in
                        db.query(_Dis).filter(_Dis.user_id == str(u.id),
                                              _Dis.track_id.in_(_ids)).all()}
    except Exception:
        pass
    cur_tid: str | None = None
    _cur_track = None
    for raw, t in found:
        tid = str(t.id)
        if cur_raw and (cur_raw == tid or cur_raw == str(raw)):
            cur_idx = len(tracks)
            cur_tid = tid
            _cur_track = t
        try:
            moods = list((feats[tid].mood_labels or [])) if tid in feats else []
        except Exception:
            moods = []
        try:
            energy = float(feats[tid].energy) \
                if tid in feats and feats[tid].energy is not None else None
        except (TypeError, ValueError):
            energy = None
        try:
            tempo = float(feats[tid].tempo_bpm) \
                if tid in feats and feats[tid].tempo_bpm else None
        except (TypeError, ValueError):
            tempo = None
        try:
            _dur = int(t.duration_sec) if t.duration_sec else None
        except (TypeError, ValueError):
            _dur = None
        tracks.append({'track_id': tid, 'title': t.title,
                       'artist_name': t.artist_name, 'album_name': t.album_name,
                       'genre': t.genre, 'cover_art_id': t.cover_art_id,
                       'duration_sec': _dur,
                       'mood': str(moods[0]).lower() if moods else None,
                       'moods': [str(m).lower() for m in moods[:3]],
                       'energy': energy, 'tempo': tempo,
                       'like': True if tid in liked else (False if tid in disliked else None),
                       'reason': 'очередь плеера'})
    # Handoff-поля из того же слепка (чтобы веб не дёргал /resume
    # отдельным поллингом и не видел другой снапшот, чем /live):
    # current_track_id — резолвленный uuid текущего, position/device/paused —
    # как прислал клиент в /publish.
    def _pos(v):
        try:
            return max(0, int(v)) if v is not None else None
        except (TypeError, ValueError):
            return None
    return {'ok': True, 'user_id': str(u.id), 'queue': tracks,
            'current': cur_idx, 'age_sec': int(age),
            'current_track_id': cur_tid,
            'position_sec': _pos(entry.get('position_sec')),
            # Клиент может не прислать duration в /publish — не оставляем
            # мусор, дотягиваем длительность текущего трека из библиотеки.
            'duration_sec': (_pos(entry.get('duration_sec'))
                             if entry.get('duration_sec') is not None
                             else (int(_cur_track.duration_sec)
                                   if _cur_track is not None and _cur_track.duration_sec
                                   else None)),
            'device': entry.get('device'),
            'device_id': slot,
            'devices': devices,
            'paused': bool(entry.get('paused')),
            # Для каталога: по playlist_name/card_id веб понимает, какая
            # карточка играет; updated_at — когда слот последний раз обновлялся.
            'playlist_name': entry.get('playlist_name'),
            'card_id': entry.get('card_id'),
            'wave_settings': entry.get('wave_settings') if isinstance(entry.get('wave_settings'), dict) else None,
            'updated_at': (_dt.fromtimestamp(float(entry['ts']), _dt_tz.utc).isoformat()
                           if entry.get('ts') else None)}


def _seed_to_dict(s) -> dict | None:
    if s is None:
        return None
    return {'kind': s.kind, 'ref': s.ref, 'label': s.label,
            'playlist_id': s.playlist_id,
            'created_at': s.created_at.isoformat() if s.created_at else None}


# Ретеншн автоплейлистов «Волна по …». Старый плейлист ТОГО ЖЕ сида
# заменяется ниже по коду, но разные артисты/треки создают разные имена —
# без этого лимита они копятся бесконечно (в отличие от KumaFlow Daily,
# где уже есть DAILY_KEEP=7). Храним последние K на юзера.
RADIO_PLAYLIST_KEEP = 10


def _prune_old_radio_playlists(db: Session, server_id, owner_id,
                               keep: int = RADIO_PLAYLIST_KEEP) -> list[str]:
    """Удалить старые «Волна по …» сверх keep.

    Возвращает external_id удалённых строк (id плейлистов в Navidrome) — их
    надо удалить отдельной фоновой задачей: локальный DELETE не трогает копию
    на медиа-сервере. Best-effort, не валит старт радио.
    """
    from app.db.models import Playlist, PlaylistTrack

    try:
        rows = db.query(Playlist).filter(
            Playlist.is_auto_generated.is_(True),
            Playlist.server_id == str(server_id),
            Playlist.name.like("Волна по%"),
        ).all()
        want = None if owner_id is None else str(owner_id)
        rows = [p for p in rows
                if (None if p.owner_user_id is None else str(p.owner_user_id)) == want]

        def _key(p):
            gd = p.generated_for_date
            ca = getattr(p, "created_at", None)
            return (gd is not None, str(gd or ""), str(ca or ""))

        rows.sort(key=_key, reverse=True)
        doomed = rows[keep:] if len(rows) > keep else []
        remote_ids = []
        for p in doomed:
            ext = str(getattr(p, "external_id", "") or "").strip()
            if ext:
                remote_ids.append(ext)
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
        return remote_ids
    except Exception:
        return []


@router.get('/seed')
def wave_seed_get(user_id: str, request: Request, db: Session = Depends(get_db)):
    """Отдать записанный сид радио для капсулы на главной (или null).

    Мозг ЗАПИСЫВАЕТ сид при старте радио (POST) и ОТДАЁТ здесь: зашёл через
    неделю — видишь «волна по Eminem», а не пустое место.
    """
    from app.db.models import WaveSeed

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    s = db.get(WaveSeed, str(u.id))
    return {'ok': True, 'user_id': str(u.id), 'seed': _seed_to_dict(s)}


@router.post('/seed')
def wave_seed_start(payload: dict, request: Request,
                    background_tasks: BackgroundTasks,
                    db: Session = Depends(get_db)):
    """Старт радио по сиду для плеера (кнопок в вебе нет — плеер дёргает сам).

    {user_id, kind='artist'|'track', artist_name | track_id}.
    Строит очередь гибридом (локальные похожие + серверные getSimilarSongs2,
    ранжирует общий скоринг волны), ЗАПИСЫВАЕТ сид и собирает/обновляет
    автоплейлист «Волна по {label} · {дата}» (авто-пуш — за тумблером).
    Капсула «волна по Eminem» lives in плеерах: GET /seed отдаёт сид.
    """
    import uuid as _uuid
    from datetime import datetime

    from app.core.time import local_today
    from app.db.models import Playlist, PlaylistTrack, WaveSeed
    from app.services import seed_radio as _sr

    user_id = str((payload or {}).get('user_id') or '')
    if not user_id:
        raise HTTPException(400, 'user_id required')
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    kind = str((payload or {}).get('kind') or 'artist').strip().lower()
    _p = payload or {}
    if kind == 'artist':
        artist = str(_p.get('artist_name') or '').strip()
        if not artist:
            raise HTTPException(400, 'artist_name required')
        res = _sr.artist_radio(db, str(u.id), artist)
        ref = artist
    elif kind == 'track':
        track_ref = str(_p.get('track_id') or '').strip()
        if not track_ref:
            raise HTTPException(400, 'track_id required')
        res = _sr.track_radio(db, str(u.id), track_ref)
        ref = res.get('seed_track_id') or track_ref
    elif kind == 'album':
        album = str(_p.get('album_name') or '').strip()
        if not album:
            raise HTTPException(400, 'album_name required')
        res = _sr.anchor_radio(db, str(u.id), 'album', album,
                               artist_name=str(_p.get('artist_name') or '').strip() or None)
        # ref якоря — опорный трек: по нему следующие докрутки волны держат вайб.
        ref = str(res.get('seed_track_id') or (res.get('tracks') or [''])[0])
    elif kind == 'genre':
        genre = str(_p.get('genre') or '').strip()
        if not genre:
            raise HTTPException(400, 'genre required')
        res = _sr.anchor_radio(db, str(u.id), 'genre', genre)
        ref = str(res.get('seed_track_id') or (res.get('tracks') or [''])[0])
    elif kind == 'mood':
        mood = str(_p.get('mood') or '').strip()
        if not mood:
            raise HTTPException(400, 'mood required')
        res = _sr.anchor_radio(db, str(u.id), 'mood', mood)
        ref = str(res.get('seed_track_id') or (res.get('tracks') or [''])[0])
    elif kind == 'activity':
        activity = str(_p.get('activity') or '').strip()
        if not activity:
            raise HTTPException(400, 'activity required')
        res = _sr.anchor_radio(db, str(u.id), 'activity', activity)
        ref = str(res.get('seed_track_id') or (res.get('tracks') or [''])[0])
    elif kind == 'decade':
        try:
            decade = (int(float(_p.get('decade'))) // 10) * 10
        except (TypeError, ValueError):
            raise HTTPException(400, 'decade must be a year (e.g. 2010)')
        if not (1900 <= decade <= 2090):
            raise HTTPException(400, 'decade out of range')
        res = _sr.anchor_radio(db, str(u.id), 'decade', str(decade))
        ref = str(res.get('seed_track_id') or (res.get('tracks') or [''])[0])
    else:
        raise HTTPException(
            400, 'kind: artist|track|album|genre|mood|activity|decade')
    tids = res.get('tracks') or []
    if not tids:
        raise HTTPException(404, res.get('error') or 'сид не нашёлся в играбельной библиотеке')

    # Энергетическая арка для трек-сида (у артиста уже внутри): сид первым.
    if kind == 'track':
        try:
            from app.db.models import Track
            from app.services.orchestrator import create_energy_wave

            # Было N отдельных db.get: одним IN-запросом с сохранением порядка.
            _by_id = {str(t.id): t for t in
                      db.query(Track).filter(Track.id.in_(tids)).all()} \
                if tids else {}
            tracks = [_by_id[tid] for tid in tids if tid in _by_id]
            waved = create_energy_wave(tracks)
            order = {str(t.id): i for i, t in enumerate(waved)}
            first, rest = tids[0], tids[1:]
            tids = [first] + sorted(rest, key=lambda tid: order.get(tid, 999))
        except Exception:
            pass

    today = local_today()
    label = res.get('label') or ref
    # Старый плейлист этого же сида заменяем (как smart: не копим).
    olds = db.query(Playlist).filter(
        Playlist.is_auto_generated.is_(True),
        Playlist.server_id == u.server_id,
        Playlist.owner_user_id == u.id,
    ).all()
    _same_seed_remote = []
    for p in olds:
        if str(p.name or '').startswith(f"Волна по {label} "):
            # Копию в Navidrome тоже убираем: иначе плейлист с тем же именем
            # остаётся на медиа-сервере навсегда (в базе его уже нет).
            ext = str(getattr(p, "external_id", "") or "").strip()
            if ext:
                _same_seed_remote.append(ext)
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
    db.flush()
    pl = Playlist(id=str(_uuid.uuid4()), server_id=u.server_id, owner_user_id=u.id,
                  name=f"Волна по {label} · {today.isoformat()}",
                  is_auto_generated=True,
                  generated_for_date=datetime.combine(today, datetime.min.time()))
    db.add(pl)
    db.flush()
    for pos, tid in enumerate(tids):
        db.add(PlaylistTrack(playlist_id=pl.id, track_id=tid, position=pos))
    s = db.get(WaveSeed, str(u.id))
    if s is None:
        s = WaveSeed(user_id=str(u.id), kind=kind, ref=ref, label=label,
                     playlist_id=str(pl.id))
        db.add(s)
    else:
        s.kind, s.ref, s.label, s.playlist_id = kind, ref, label, str(pl.id)
    # Ретеншн: разные сиды = разные имена плейлистов, иначе растут без лимита.
    # Новый p уже во flush, поэтому попадёт в выборку и останется как свежий.
    _remote_to_delete = _same_seed_remote + _prune_old_radio_playlists(
        db, u.server_id, u.id)
    db.commit()
    # Копии в Navidrome удаляем ПОСЛЕ ответа: сеть не должна тормозить старт
    # радио, а ошибка медиа-сервера не должна валить уже сделанный ретеншн.
    if _remote_to_delete:
        try:
            from app.services.playlist_push import delete_remote_playlists
            background_tasks.add_task(delete_remote_playlists, _remote_to_delete)
        except Exception:
            pass

    pushed = None
    try:
        # commit выше уже вернул коннект запроса в пул; push держит СВОЮ
        # сессию до 60с сети — убеждаемся, что сессия запроса точно чиста.
        try:
            db.rollback()
        except Exception:
            pass
        from app.services.playlist_push import maybe_auto_push as _push

        from app.db.database import session_scope as _scope

        with _scope() as _pdb:
            _pr = _push(_pdb, str(pl.id))
            if _pr and _pr.get('ok'):
                pushed = _pr.get('exported')
    except Exception:
        pass
    # Обогащённые треки для плеера. Раньше отдавался только голый список
    # внутренних uuid, а плеер грузит песни по external_id (Subsonic) —
    # то есть отсюда он не мог проиграть ни одного трека. 'tracks' с id
    # оставлены ради веба и обратной совместимости.
    _items: list[dict] = []
    try:
        from app.db.models import Track as _Track

        # Было N отдельных db.get: одним IN-запросом с порядком tids.
        _tmap = {str(t.id): t for t in
                 db.query(_Track).filter(_Track.id.in_(tids)).all()} \
            if tids else {}
        for tid in tids:
            _t = _tmap.get(tid)
            if _t is None:
                continue
            _items.append({
                'track_id': str(_t.id),
                'external_id': str(_t.external_id or ''),
                'title': _t.title,
                'artist_name': _t.artist_name,
                'album_name': _t.album_name,
                'genre': _t.genre,
                'duration_sec': _t.duration_sec,
                'cover_art_id': _t.cover_art_id,
            })
    except Exception:
        _items = []
    return {'ok': True, 'user_id': str(u.id), 'seed': _seed_to_dict(s),
            'playlist_id': str(pl.id), 'tracks': tids, 'items': _items,
            'similar_artists': res.get('similar_artists') or [],
            'similar_artists_2hop': res.get('similar_artists_2hop') or [],
            'server_used': bool(res.get('server_used')), 'pushed': pushed}


@router.delete('/seed')
def wave_seed_clear(user_id: str, request: Request, db: Session = Depends(get_db)):
    """Сбросить сид (плейлист остаётся, волна снова обычная)."""
    from app.db.models import WaveSeed

    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = _require_user(db, user_id)
    db.query(WaveSeed).filter(WaveSeed.user_id == str(u.id)).delete()
    db.commit()
    return {'ok': True, 'user_id': str(u.id), 'seed': None}
