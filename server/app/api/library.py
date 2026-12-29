from __future__ import annotations

import threading
import time as _time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.auth import require_admin, require_brain_auth
from app.db import get_db, models
from app.db.models import (
    Album,
    Artist,
    MediaServer,
    MediaUser,
    RecommendationFeedback,
    Track,
    TrackEmbedding,
    TrackFeatures,
)

logger = get_logger("api.library")

# Негативный кэш серверного similar (как mobile isSimilarSupported):
# без Last.fm Navidrome висит/пусто — не жжём таймаут на каждый тап.
_SIMILAR_DEADLINE: datetime | None = None


def _server_similar_songs(seed_external_id: str, count: int = 20) -> list[dict] | None:
    """getSimilarSongs2 с Navidrome. None — пропустить (негативный кэш/нет конфига).

    Таймаут 6с как в мобильном cold-start; пусто/ошибка → негатив на час.
    """
    global _SIMILAR_DEADLINE
    from app.db.database import session_scope
    from app.services.media_server import get_media_server_config

    if _SIMILAR_DEADLINE is not None and datetime.utcnow() < _SIMILAR_DEADLINE:
        return None
    with session_scope() as db:
        try:
            cfg = get_media_server_config(db)
        except Exception:
            cfg = {}
    url, user, password = (cfg.get("url") or ""), (cfg.get("user") or ""), (cfg.get("password") or "")
    token = (cfg.get("token") or "")
    if not url or (not user and not token) or seed_external_id.startswith(("disk:", "demo-")):
        return None
    import asyncio

    from app.services.navidrome.client import SubsonicAuth, SubsonicClient

    async def _go() -> list[dict]:
        async with SubsonicClient(url, SubsonicAuth(user=user, password=password, api_key=token), timeout=8.0) as client:
            return await client.get_similar_songs2(seed_external_id, count=count)

    try:
        songs = asyncio.run(asyncio.wait_for(_go(), timeout=6.0))
    except Exception as e:  # noqa: BLE001 (таймаут/Last.fm/нет сети — тихо локально)
        logger.warning("getSimilarSongs2 failed, local-only: {}", e)
        _SIMILAR_DEADLINE = datetime.utcnow() + timedelta(hours=1)
        return None
    if not songs:
        _SIMILAR_DEADLINE = datetime.utcnow() + timedelta(hours=1)
        return None
    _SIMILAR_DEADLINE = None
    return songs

router = APIRouter(dependencies=[Depends(require_brain_auth)])

# 0.5.20: короткий TTL-кэш для тяжёлых read-only отчётов библиотеки. Веб/панель
# опрашивают overview каждые 10 с, а под нагрузкой (скан/перелив/анализ) COUNT'ы
# по 88k+ треков и 112k+ feedback упирались в statement_timeout=30s и отдавали
# 500. Кэш на процесс API: при ошибке отдаём последнее удачное значение.
_READ_CACHE: dict[str, tuple[float, object]] = {}
_READ_CACHE_LOCK = threading.Lock()


def _cached_read(key: str, ttl: float, fn):
    now = _time.time()
    with _READ_CACHE_LOCK:
        hit = _READ_CACHE.get(key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
    try:
        val = fn()
    except Exception:
        with _READ_CACHE_LOCK:
            hit = _READ_CACHE.get(key)
        if hit is not None:
            logger.warning("library read cache: {} — отдаю прошлый результат", key)
            return hit[1]
        raise
    with _READ_CACHE_LOCK:
        _READ_CACHE[key] = (_time.time(), val)
    return val


def invalidate_read_caches(prefix: str | None = None) -> None:
    """Сбросить кэш тяжёлых read-only отчётов (весь или по префиксу ключа)."""
    with _READ_CACHE_LOCK:
        if not prefix:
            _READ_CACHE.clear()
            return
        for k in list(_READ_CACHE):
            if k.startswith(prefix):
                _READ_CACHE.pop(k, None)


@router.get("/overview")
def overview(db: Session = Depends(get_db)):
    def _compute():
        from app.db.database import allow_long_statements
        from app.services.media_server import get_media_server_config

        # Под нагрузкой один COUNT может идти дольше глобальных 30 с — не 500.
        allow_long_statements(db, 120000)
        cfg = get_media_server_config(db)
        real_url = cfg.get("url") if cfg.get("url") not in ("", "http://localhost", "https://localhost") else None
        active = None
        if real_url:
            srv = db.query(MediaServer).filter(MediaServer.url == real_url).first()
            if srv:
                active = srv.url
        # Итоги — по ВСЕЙ базе (Navidrome + диск + демо), иначе файлы с диска
        # на другой строке media_servers пропадали из счётчиков.
        # 0.5.20: три COUNT'а по tracks объединены в один проход (условные SUM).
        src_row = db.query(
            func.count(Track.id),
            func.coalesce(func.sum(case((Track.external_id.like("disk:%"), 1), else_=0)), 0),
            func.coalesce(func.sum(case((
                and_(~Track.external_id.like("disk:%"), ~Track.external_id.like("demo-%")), 1
            ), else_=0)), 0),
        ).one()
        total_tracks = int(src_row[0] or 0)
        disk_tracks = int(src_row[1] or 0)
        navidrome_tracks = int(src_row[2] or 0)
        feat_row = db.query(
            func.coalesce(func.sum(case((TrackFeatures.skip_reason.is_(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((TrackFeatures.skip_reason.is_not(None), 1), else_=0)), 0),
        ).one()
        analyzed = int(feat_row[0] or 0)
        skipped = int(feat_row[1] or 0)
        emb = {
            str(model): int(n or 0)
            for model, n in db.query(TrackEmbedding.model, func.count())
            .group_by(TrackEmbedding.model)
            .all()
        }
        # Один GROUP BY по outcome (включая NULL) вместо двух запросов.
        fb_raw = db.query(RecommendationFeedback.outcome, func.count()).group_by(
            RecommendationFeedback.outcome).all()
        fb_total = 0
        fb_outcomes: dict[str, int] = {}
        for outcome, n in fb_raw:
            cnt = int(n or 0)
            fb_total += cnt
            if outcome is not None:
                fb_outcomes[str(outcome)] = cnt
        fb_decided = sum(fb_outcomes.values())
        fb_early = int(fb_outcomes.get("early_skip", 0)) + int(fb_outcomes.get("disliked", 0))
        return {
            "tracks": total_tracks,
            "albums": db.query(Album).count(),
            "artists": db.query(Artist).count(),
            "users": db.query(MediaUser).count(),
            "servers": db.query(MediaServer).count(),
            "active_server": active,
            "disk_tracks": disk_tracks,
            "navidrome_tracks": navidrome_tracks,
            "analyzed_tracks": analyzed,
            "skipped_tracks": skipped,
            "pending_analysis": max(0, total_tracks - analyzed - skipped),
            "clap_text_tracks": emb.get("clap_text", 0),
            "clap_audio_tracks": emb.get("clap_audio", 0),
            "feedback_total": fb_total,
            "feedback_decided": fb_decided,
            "feedback_early_skip": fb_early,
            "ranker_ready": fb_decided >= 1500 and fb_early >= 150,
        }

    return _cached_read("overview", 8.0, _compute)


@router.get("/health")
def library_health(db: Session = Depends(get_db)):
    """Здоровье библиотеки: что чинить (битрейт, обложки, тексты, анализ, дубли, жанры)."""
    def _compute():
        from sqlalchemy import or_

        from app.db.database import allow_long_statements
        from app.db.models import Lyrics
        from app.services import dedup as _dd

        allow_long_statements(db, 180000)
        total = db.query(Track).count()
        low_bitrate = db.query(Track).filter(
            Track.bitrate.is_not(None), Track.bitrate < 192).count()
        no_cover = db.query(Track).filter(
            or_(Track.cover_art_id.is_(None), Track.cover_art_id == "")).count()
        with_lyrics = db.query(Lyrics.track_id).distinct().count()
        analyzed = db.query(TrackFeatures).filter(TrackFeatures.skip_reason.is_(None)).count()
        skipped = db.query(TrackFeatures).filter(TrackFeatures.skip_reason.is_not(None)).count()
        no_genre = db.query(Track).filter(
            or_(Track.genre.is_(None), Track.genre == "")).count()
        groups = _dd.find_duplicate_groups(db, limit_groups=10000)
        dup_tracks = sum(len(g["tracks"]) - 1 for g in groups)

        def _brief(rows):
            return [{"track_id": str(t.id), "title": t.title,
                     "artist_name": t.artist_name} for t in rows]

        low_br_sample = _brief(db.query(Track).filter(
            Track.bitrate.is_not(None), Track.bitrate < 192).limit(5).all())
        no_lyr_sample = _brief(db.query(Track).outerjoin(
            Lyrics, Lyrics.track_id == Track.id).filter(
            Lyrics.track_id.is_(None)).limit(5).all())

        return {
            "ok": True, "total": total,
            "low_bitrate": low_bitrate,
            "no_cover": no_cover,
            "no_lyrics": max(0, total - with_lyrics),
            "not_analyzed": max(0, total - analyzed - skipped),
            "skipped_analysis": skipped,
            "no_genre": no_genre,
            "duplicate_groups": len(groups),
            "duplicate_tracks": dup_tracks,
            "samples": {
                "low_bitrate": low_br_sample,
                "no_lyrics": no_lyr_sample,
            },
        }

    return _cached_read("health", 30.0, _compute)


@router.get("/servers")
def list_servers(db: Session = Depends(get_db)):
    rows = db.query(MediaServer).all()
    return {
        "servers": [
            {
                "id": str(s.id),
                "type": s.type,
                "name": s.name,
                "url": s.url,
                "enabled": s.enabled,
            }
            for s in rows
        ]
    }


@router.get("/genres")
def list_genres(source: str | None = None, db: Session = Depends(get_db)):
    # Жанры по всей базе (опционально source=disk/navidrome/demo).
    q = db.query(Track.genre).filter(Track.genre.isnot(None))
    if source == "disk":
        q = q.filter(Track.external_id.like("disk:%"))
    elif source == "navidrome":
        q = q.filter(~Track.external_id.like("disk:%"), ~Track.external_id.like("demo-%"))
    elif source == "demo":
        q = q.filter(Track.external_id.like("demo-%"))
    rows = q.distinct().all()
    return {"genres": sorted([r[0] for r in rows if r[0]])}


@router.get("/countries")
def list_countries(db: Session = Depends(get_db)):
    """Страны артистов из метаданных моста — для фильтра «только своё»."""
    from app.services.bridge import countries_catalog

    return {"countries": countries_catalog(db)}


_moods_cache: dict = {"at": 0.0, "moods": []}


def invalidate_moods_cache() -> None:
    """Сбросить TTL-кэш каталога настроений (после слияний/скана).

    Иначе дропдаун показывает stale-цифры, которых фильтр уже не находит.
    """
    try:
        _moods_cache["at"] = 0.0
        _moods_cache["moods"] = []
    except Exception:
        pass


@router.get("/moods")
def list_moods(db: Session = Depends(get_db)):
    """Настроения библиотеки + counts (для фильтра и для пилюль плеера).

    Источник — TrackFeatures.mood_labels (акустика + AI). Список обновляется
    сам по мере анализа: TTL-кэш 120с, SWR на фронте дотягивает остальное.

    СЛОВА СВОРАЧИВАЮТСЯ В КАНОНИЧЕСКИЕ КОДЫ: в mood_labels попадают и
    librosa-лейблы ('спокойный'), и слова от LLM по тексту песни
    ('боевой', 'тоска'). Если отдавать их как есть, плеер строит по ним
    пилюли — и каждое выдуманное слово становится отдельной пилюлью, а
    мозг о ней ничего не знает (пресета нет, фильтр молча выключен).
    Поэтому отдаём код + подпись: 'aggressive' -> 'Боевое'.
    """
    import time as _t

    now = _t.time()
    try:
        if now - float(_moods_cache.get("at") or 0.0) < 120.0 and _moods_cache.get("moods"):
            return {"moods": _moods_cache["moods"]}
    except Exception:
        pass
    from collections import Counter

    from app.db.models import TrackFeatures
    from app.services.wave import MOOD_LABELS, MOOD_TARGETS, norm_mood

    c: Counter = Counter()
    unknown: Counter = Counter()
    try:
        for (labels,) in db.query(TrackFeatures.mood_labels).yield_per(5000):
            if not labels:
                continue
            try:
                # Считаем ВСЕ метки (фильтр /api/tracks?mood= ищет по всем 8,
                # а не только первым 3) с той же нормализацией, что фильтр:
                # иначе цифра в дропдауне расходится с выдачей.
                for m in labels or []:
                    s = str(m or "").strip().lower()
                    if not s:
                        continue
                    code = None
                    try:
                        code = norm_mood(s)
                    except Exception:
                        code = None
                    if code:
                        c[code] += 1
                    else:
                        # Слово не опознано — показываем отдельной группой,
                        # чтобы было видно, что словарь надо расширять.
                        unknown[s] += 1
            except Exception:
                continue
    except Exception:
        pass
    moods = [{"code": code,
              "name": code,
              "label": MOOD_LABELS.get(code, code),
              # Числовой центр пилюли в муд-пространстве (valence/energy/
              # arousal/dance). Клиенту видно, ЧТО означает пилюля в числах —
              # иначе «Боевое» и «Бодрое» выглядят синонимами.
              "target": MOOD_TARGETS.get(code),
              "count": n}
             for code, n in c.most_common()]
    for s, n in unknown.most_common(10):
        moods.append({"code": s, "name": s, "label": s, "count": n})
    _moods_cache["at"] = now
    _moods_cache["moods"] = moods
    return {"moods": moods}


def _artist_cover_map(db: Session, names: list[str]) -> dict[str, str]:
    """Для каждого имени артиста — id трека для обложки.

    Предпочитаем трек с cover_art_id (Navidrome), иначе топ по play_count
    (у него может быть встроенная обложка в файле — /api/covers/track
    её отдаст, иначе вернёт плейсхолдер).
    """
    out: dict[str, str] = {}
    if not names:
        return out
    rows = (
        db.query(Track.artist_name, Track.id, Track.cover_art_id, Track.play_count)
        .filter(Track.artist_name.in_(names))
        .order_by(Track.play_count.desc().nullslast())
        .limit(max(2000, len(names) * 4))
        .all()
    )
    best: dict[str, tuple] = {}
    for aname, tid, cover, pc in rows:
        if not aname:
            continue
        cur = best.get(aname)
        if cur is None:
            best[aname] = (tid, cover)
        elif not cur[1] and cover:
            best[aname] = (tid, cover)
    return {k: str(v[0]) for k, v in best.items()}


def _artist_entries(db: Session, names: list[str]) -> list[dict]:
    """Собрать карточки артистов: счётчики, топ-жанры, обложка.

    Поля bridge_* — аддитивные: только если метаданные уже сохранены
    (внешний API тут не дёргаем). UI помечает их как «синхронизировано».
    """
    from app.services import bridge as bridge_svc

    if not names:
        return []
    counts = dict(
        db.query(Track.artist_name, func.count(Track.id))
        .filter(Track.artist_name.in_(names))
        .group_by(Track.artist_name)
        .all()
    )
    genre_rows = (
        db.query(Track.artist_name, Track.genre, func.count(Track.id))
        .filter(Track.artist_name.in_(names), Track.genre.isnot(None))
        .group_by(Track.artist_name, Track.genre)
        .all()
    )
    top_genres: dict[str, list[str]] = {}
    for aname, genre, cnt in genre_rows:
        top_genres.setdefault(aname or "", []).append((genre, cnt))
    covers = _artist_cover_map(db, names)
    bmeta = bridge_svc.cached_meta_map(db, names)
    out = []
    for n in names:
        gs = sorted(top_genres.get(n, []), key=lambda kv: kv[1], reverse=True)
        m = bmeta.get(bridge_svc.artist_key(n)) or {}
        out.append(
            {
                "name": n,
                "track_count": counts.get(n, 0),
                "top_genres": [g for g, _ in gs[:3]],
                "cover_track_id": covers.get(n),
                "bridge_tags": m.get("tags") or [],
                "bridge_bio": m.get("bio_summary") or "",
                "bridge_similar": m.get("similar_artists") or [],
                "bridge_synced_at": m.get("synced_at"),
            }
        )
    return out


@router.get("/artist")
def artist_details(name: str, db: Session = Depends(get_db)):
    """Всё об артисте на одной странице: библиотека + метаданные моста.

    Аддитивно: метаданные моста не заменяют локальные жанры/статистику,
    а лежат рядом с пометкой источника и даты синхронизации.
    """
    from app.services import bridge as bridge_svc
    from app.services.artist_names import norm_name

    want = norm_name(name)
    if not want:
        return {"ok": False, "error": "empty name"}
    cmp_col = func.lower(func.trim(Track.artist_name))
    base = db.query(Track).filter(cmp_col == want)
    total = base.count()
    if not total:
        # Нет в библиотеке — всё равно отдаём метаданные моста, если есть.
        m = bridge_svc.cached_meta_map(db, [name]).get(bridge_svc.artist_key(name))
        return {"ok": True, "name": name, "in_library": False, "track_count": 0,
                "tracks": [], "albums": [], "genres": [], "stats": {},
                "bridge": m, "similar": []}

    display = str(base.first().artist_name or name)
    stats = {
        "tracks": total,
        "plays": int(db.query(func.coalesce(func.sum(Track.play_count), 0))
                     .filter(cmp_col == want).scalar() or 0),
        "likes": int(db.query(func.count(models.Favorite.track_id))
                     .join(Track, Track.id == models.Favorite.track_id)
                     .filter(cmp_col == want).scalar() or 0),
        "albums": int(db.query(func.count(func.distinct(Track.album_name)))
                      .filter(cmp_col == want).scalar() or 0),
        "last_played": max([str(r[0]) for r in db.query(Track.last_played_at)
                            .filter(cmp_col == want, Track.last_played_at.isnot(None))
                            .all() if r[0]], default=""),
    }
    tracks = [
        {"track_id": str(t.id), "title": str(t.title), "album_name": str(t.album_name or ""),
         "genre": str(t.genre or ""), "year": t.year, "plays": int(t.play_count or 0),
         "cover_art_id": str(t.cover_art_id or "")}
        for t in base.order_by(Track.play_count.desc().nullslast()).limit(200).all()
    ]
    albums = [
        {"external_id": str(a.external_id), "title": str(a.title),
         "year": a.year, "genre": str(a.genre or ""),
         "cover_art_id": str(a.cover_art_id or "")}
        for a in (db.query(Album)
                  .filter(func.lower(func.trim(Album.artist_name)) == want)
                  .order_by(Album.year.desc().nullslast()).limit(100).all())
    ]
    genres = [
        {"name": str(g), "count": int(c)}
        for g, c in (db.query(Track.genre, func.count(Track.id))
                     .filter(cmp_col == want, Track.genre.isnot(None))
                     .group_by(Track.genre)
                     .order_by(func.count(Track.id).desc()).limit(20).all())
    ]
    m = bridge_svc.cached_meta_map(db, [display]).get(bridge_svc.artist_key(display))
    # Похожие: локальные + из моста, с пометкой источника и наличия в библиотеке.
    similar: list[dict] = []
    try:
        from app.services.seed_radio import _similar_artist_names as _sim

        local_similar = list(_sim(db, display, limit=12) or [])
    except Exception:
        local_similar = []
    bridge_similar = list((m or {}).get("similar_artists") or [])[:12]
    seen: set[str] = set()
    for n in local_similar + bridge_similar:
        key = bridge_svc.artist_key(n)
        if not key or key == bridge_svc.artist_key(display) or key in seen:
            continue
        seen.add(key)
        in_lib = db.query(func.count(Track.id)).filter(
            func.lower(func.trim(Track.artist_name)) == norm_name(n)).scalar() or 0
        similar.append({
            "name": str(n),
            "track_count": int(in_lib),
            "from_bridge": n in bridge_similar and n not in local_similar,
            "bridge_synced_at": (m or {}).get("synced_at"),
        })
    return {
        "ok": True, "name": display, "in_library": True,
        "entry": (_artist_entries(db, [display]) or [{}])[0],
        "track_count": total, "stats": stats, "tracks": tracks,
        "albums": albums, "genres": genres, "bridge": m,
        "similar": similar[:20],
    }


@router.get("/artists")
def list_artists(
    q: str | None = None,
    genre: list[str] | None = Query(default=None),
    limit: int = Query(300, le=1000),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """Артисты для визарда холодного старта (как в мобильном): поиск,
    фильтр по жанрам, счётчики треков и обложка для кружков.

    Группируем по Track.artist_name — это имя видит пользователь и оно же
    используется в seed-taste/cold-start (без привязки к Artist.id).
    """
    # базовый список имён с числом треков
    tq = db.query(Track.artist_name, func.count(Track.id)).filter(Track.artist_name.isnot(None))
    if q:
        like = f"%{q.lower()}%"
        tq = tq.filter(Track.artist_name.ilike(like))
    if genre:
        sub = db.query(Track.artist_name).filter(Track.genre.in_(genre)).distinct().subquery()
        tq = tq.filter(Track.artist_name.in_(db.query(sub.c.artist_name)))
    tq = tq.group_by(Track.artist_name).order_by(func.count(Track.id).desc())
    total = tq.count()
    rows = tq.offset(offset).limit(limit).all()
    names = [r[0] for r in rows if r[0]]
    return {"items": _artist_entries(db, names), "total": total, "limit": limit, "offset": offset}


@router.get("/artists/listeners")
def artist_listeners(name: str | None = None, artist_id: str | None = None,
                     days: int = 30, db: Session = Depends(get_db)):
    """Сколько НАШИХ слушателей у артиста — для бейджа «N слуш./мес» в плеере.

    Плеер раньше считал только по локальным рейтингам текущего устройства,
    поэтому там всегда стоял 0. Мозг видит всех пользователей: distinct
    user_id по PlayHistory за N дней (+ TrackStat с мобилы).
    Матчинг: Navidrome artistId (artist_external_id, индекс) → точное имя
    (индекс) → нормализованное имя (фолбек, как в радио по артисту).
    """
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from app.db.models import PlayHistory, Track, TrackStat

    clean = (name or "").strip()
    aid = (artist_id or "").strip()
    if not clean and not aid:
        return {"ok": False, "error": "name or artist_id required"}
    days = max(1, min(int(days or 30), 365))
    tids: list[str] = []
    seen: set[str] = set()

    def _add(rows) -> None:
        for (tid,) in rows or []:
            s = str(tid)
            if s not in seen:
                seen.add(s)
                tids.append(s)

    if aid:
        _add(db.query(Track.id).filter(
            Track.artist_external_id == aid).limit(5000).all())
    if clean:
        _add(db.query(Track.id).filter(
            Track.artist_name == clean).limit(5000).all())
    if not tids and clean:
        from app.services.artist_names import norm_name

        want = norm_name(clean)
        if want:
            _add(db.query(Track.id).filter(
                func.lower(func.trim(Track.artist_name)) == want
            ).limit(5000).all())
    label = clean or aid
    if not tids:
        return {"ok": True, "name": label, "monthly_listeners": 0,
                "plays_30d": 0, "total_listeners": 0, "track_count": 0}
    since = datetime.utcnow() - timedelta(days=days)

    def _chunks(ids: list[str], n: int = 500):
        for i in range(0, len(ids), n):
            yield ids[i:i + n]

    monthly_users: set[str] = set()
    plays_30d = 0
    total_users: set[str] = set()
    for chunk in _chunks(tids):
        try:
            monthly_users |= {
                str(r[0]) for r in db.query(PlayHistory.user_id).filter(
                    PlayHistory.track_id.in_(chunk),
                    PlayHistory.played_at > since).distinct().all()
            }
            plays_30d += int(db.query(func.count(PlayHistory.id)).filter(
                PlayHistory.track_id.in_(chunk),
                PlayHistory.played_at > since).scalar() or 0)
            total_users |= {
                str(r[0]) for r in db.query(PlayHistory.user_id).filter(
                    PlayHistory.track_id.in_(chunk)).distinct().all()
            }
        except Exception:
            continue
        try:
            # TrackStat с мобилы: слушал, но в PlayHistory строка не записалась.
            monthly_users |= {
                str(r[0]) for r in db.query(TrackStat.user_id).filter(
                    TrackStat.track_id.in_(chunk),
                    TrackStat.last_played.isnot(None),
                    TrackStat.last_played > since).distinct().all()
            }
            total_users |= {
                str(r[0]) for r in db.query(TrackStat.user_id).filter(
                    TrackStat.track_id.in_(chunk),
                    TrackStat.plays > 0).distinct().all()
            }
        except Exception:
            continue
    return {"ok": True, "name": label,
            "monthly_listeners": len(monthly_users),
            "plays_30d": plays_30d,
            "total_listeners": len(total_users),
            "track_count": len(tids)}


@router.get("/artists/similar")
def similar_artists(name: str, limit: int = Query(6, le=12), db: Session = Depends(get_db)):
    """Похожие артисты (раскрытие под кружком как в мобильном).

    Порядок как в mobile _fetchSimilarArtists:
    1) локально по жанрам/кластерам (общая логика с радио — seed_radio);
    2) добивка серверным getSimilarSongs2 (сид — топ-трек артиста, +6).
    Фолбека «топ по числу треков» больше нет: он выдавал самых жирных
    артистов библиотеки за «похожих» (Coldplay у Drowning Pool). Нет
    сигнала — честно пусто/только серверные, а не враньё.
    """
    if not name:
        return {"items": [], "server_used": False}
    try:
        from app.services.seed_radio import _similar_artist_names as _sim
        local = _sim(db, name, limit=limit)
    except Exception:
        local = []
    scores: dict[str, float] = {}
    for _ln in local:
        if _ln:
            scores[_ln] = scores.get(_ln, 0.0) + 10.0
    # сид для серверного similar: топ-трек артиста из Navidrome (не disk/demo).
    # Имя — нормализованно: в PG `=` регистрозависим, «drowning pool» иначе
    # давал пусто и уходил в топ-фолбек.
    try:
        from app.services.artist_names import norm_name as _nn
        _want = _nn(name)
    except Exception:
        _want = (name or "").strip().lower()
    _cmp = func.lower(func.trim(Track.artist_name))
    seed_track = (
        db.query(Track)
        .filter(_cmp == _want)
        .order_by(Track.play_count.desc().nullslast())
        .limit(20)
        .all()
    )
    seed_ext: str | None = None
    for t in seed_track:
        ext = str(t.external_id or "")
        if ext and not ext.startswith(("disk:", "demo-")):
            seed_ext = ext
            break
    # Локальный скоринг — из общей функции (seed_radio): мягкий матч жанра
    # по токенам + кластеры + честный пусто-фолбек. Свой велосипед тут
    # дублировал её баги (точный регистр, точный IN по жанру).
    # (scores уже набраны выше из local с весом 10.)

    # 2) серверный getSimilarSongs2 (как mobile: сид — первый трек жанра)
    server_used = False
    server_only: list[dict] = []
    if seed_ext:
        # Сеть до 6с без удержания коннекта запроса (иначе пул течёт).
        try:
            db.rollback()
        except Exception:
            pass
        songs = _server_similar_songs(seed_ext, count=20)
        if songs:
            server_used = True
            # external_id песен → наши артисты (буст), остальные — с coverArt сервера
            ext_ids = [str(s.get("id") or "") for s in songs if s.get("id")]
            local_by_ext: dict[str, str] = {}
            if ext_ids:
                for t in db.query(Track).filter(Track.external_id.in_(ext_ids)).all():
                    local_by_ext[str(t.external_id)] = str(t.artist_name or "")
            lib_names_lower = {
                str(r[0]).lower(): str(r[0])
                for r in db.query(Track.artist_name).distinct().all()
                if r[0]
            }
            seen_server: set[str] = set()
            for s in songs:
                sid = str(s.get("id") or "")
                sartist = str(s.get("artist") or "").strip()
                if not sartist or sartist.lower() == name.lower():
                    continue
                hit = local_by_ext.get(sid) or lib_names_lower.get(sartist.lower())
                if hit:
                    scores[hit] += 6
                elif sartist.lower() not in seen_server:
                    seen_server.add(sartist.lower())
                    server_only.append(
                        {
                            "name": sartist,
                            "track_count": 0,
                            "top_genres": [],
                            "cover_track_id": None,
                            "cover_art_id": s.get("coverArt"),
                        }
                    )

    scored = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if not scored and not server_only:
        # Фолбека «топ по числу треков» больше нет — см. докстринг.
        return {"items": [], "server_used": bool(server_used)}
    names = [n for n, _ in scored[:limit]]
    items = _artist_entries(db, names)
    # добить серверными (которых нет у нас) до limit
    have = {str(i["name"]).lower() for i in items} | {name.lower()}
    for s in server_only:
        if len(items) >= limit:
            break
        if str(s["name"]).lower() not in have:
            items.append(s)
            have.add(str(s["name"]).lower())
    return {"items": items[:limit], "server_used": server_used}


@router.get("/duplicates")
def list_duplicates(limit: int = Query(200, le=1000), db: Session = Depends(get_db)):
    """Группы точных дублей (артист+название+длительность±2с, без live/remix-версий).

    keep_id — кого оставить. Приоритет: трек Navidrome важнее локального файла
    (иначе плейлист потеряет его при выгрузке), затем прослушивания/starred/возраст.
    """
    def _compute():
        from app.db.database import allow_long_statements
        from app.services import dedup as _dd

        allow_long_statements(db, 120000)
        groups = _dd.find_duplicate_groups(db, limit_groups=limit)
        dup_tracks = sum(len(g["tracks"]) - 1 for g in groups)
        return {"groups": groups, "group_count": len(groups), "duplicate_tracks": dup_tracks}

    return _cached_read(f"duplicates:{int(limit)}", 30.0, _compute)


@router.get("/source-report")
def library_source_report(db: Session = Depends(get_db)):
    """Разбор библиотеки: сколько треков играет в плеере, сколько только файлы.

    Read-only. Показывает, сколько локальных копий имеют Navidrome-двойник
    (их можно слить без потерь — фичи переедут) и сколько существуют без
    двойника (такие трогать нельзя, иначе песня исчезнет из мозга).
    """
    def _compute():
        from app.db.database import allow_long_statements
        from app.services import dedup as _dd

        allow_long_statements(db, 600000)
        rep = _dd.source_report(db)
        # Сколько файлов сканер теперь не будет создавать повторно: строки слиты,
        # а аудио-фичи живут на треках Navidrome. Ноль после слияния означал бы,
        # что учёт не записался и дубли вернутся при следующем сканировании.
        try:
            from app.db.models import LocalFileLink

            rep["linked_files"] = db.query(LocalFileLink).count()
        except Exception:
            rep["linked_files"] = None
        return rep

    return _cached_read("source_report", 30.0, _compute)


@router.post("/linked-files/reset", dependencies=[Depends(require_admin)])
def reset_linked_files(payload: dict | None = None, db: Session = Depends(get_db)):
    """Сбросить учёт слитых файлов: {dry_run=true} по умолчанию.

    Аварийный клапан. Сканер не создаёт `disk:`-строку для файла, который уже
    приклеен к треку Navidrome (иначе дубль воскресал бы при каждом
    сканировании). Если слияние было ошибочным, этот сброс возвращает право
    создать локальные копии заново — и следующее сканирование их создаст.
    """
    from app.db.models import LocalFileLink

    dry = bool((payload or {}).get("dry_run", True))
    total = db.query(LocalFileLink).count()
    if dry:
        return {"ok": True, "dry_run": True, "would_delete": total}
    db.query(LocalFileLink).delete()
    db.commit()
    invalidate_read_caches()
    return {"ok": True, "dry_run": False, "deleted": total,
            "hint": "запустите сканирование библиотеки — файлы вернутся как disk: треки"}


@router.post("/recannonicalize", dependencies=[Depends(require_admin)])
def recannonicalize(payload: dict | None = None, db: Session = Depends(get_db)):
    """Слить дубли в пользу Navidrome: {dry_run=true} по умолчанию.

    0.5.20: dry_run — тоже фоновая задача (ScanRun phase=recanonicalize_plan,
    только чтение): клиент получает run_id сразу, опрашивает
    GET /api/scan/runs/{id}; готовый план лежит в ``run.result``. Ничего в
    БД не меняется, задачу можно отменить, вкладку — закрыть. Старый
    синхронный ответ для скриптов: {dry_run:true, sync:true}.
    (Раньше dry_run был синхронным HTTP на минуты и под нагрузкой ронял
    /api/library/overview в 500.)

    Без dry_run — фоновый перелив (phase=recanonicalize): аудио-фичи,
    эмбеддинги, лайки и плейлисты переезжают в Navidrome-треки, трек
    начинает выгружаться в плеер.
    """
    from app.api.scan import _start_run
    from app.services import dedup as _dd
    from app.workers.tasks import recannonicalize_job

    body = payload or {}
    dry = bool(body.get("dry_run", True))
    if dry and bool(body.get("sync")):
        from app.db.database import allow_long_statements

        # План читает всю библиотеку (150k+ треков) и на i3 может идти
        # минуты; глобальный statement_timeout=30s иначе роняет его в 500.
        allow_long_statements(db, 600000)
        return _dd.recannonicalize(db, dry_run=True)
    if dry:
        run = _start_run(
            "recanonicalize_plan",
            recannonicalize_job,
            db,
            total=4,
            job_timeout=3600,
            job_kwargs={"dry_run": True},
        )
        return {
            "queued": True,
            "dry_run": True,
            "run_id": str(run.id),
            "phase": run.phase,
            "status": run.status,
            "total_items": run.total_items,
        }

    try:
        expected = max(0, min(10_000_000, int(body.get("expected_tracks") or 0)))
    except (TypeError, ValueError):
        expected = 0
    run = _start_run(
        "recanonicalize",
        recannonicalize_job,
        db,
        total=expected,
        job_timeout=14400,
    )
    return {
        "queued": True,
        "dry_run": False,
        "run_id": str(run.id),
        "phase": run.phase,
        "status": run.status,
        "total_items": run.total_items,
    }


@router.post("/duplicates/merge", dependencies=[Depends(require_admin)])
def merge_duplicates(payload: dict, db: Session = Depends(get_db)):
    """Сшить дубли вручную: {keep_id, drop_ids[]} — статистика суммируется,
    лайки/история/плейлисты/фичи переезжают на keep."""
    import uuid as _uuid

    from fastapi import HTTPException as _HE

    from app.services import dedup as _dd

    try:
        keep_id = str(payload.get("keep_id") or "")
        _uuid.UUID(keep_id)
        drop_ids = [str(x) for x in (payload.get("drop_ids") or []) if x]
        for d in drop_ids:
            _uuid.UUID(d)
    except (ValueError, AttributeError):
        raise _HE(400, "invalid ids")
    if not drop_ids:
        raise _HE(400, "drop_ids required")
    out = _dd.merge_tracks(db, keep_id, drop_ids)
    invalidate_moods_cache()
    invalidate_read_caches()
    return out


@router.post("/duplicates/auto", dependencies=[Depends(require_admin)])
def auto_merge_duplicates(db: Session = Depends(get_db)):
    """Автослияние ВСЕХ точных групп (то же, что чекбокс «автоматом»).

    Трогает только строгие совпадения; live/remix/edit-версии не сливаются никогда.
    """
    from app.services import dedup as _dd

    out = {"ok": True, **_dd.auto_merge_exact(db)}
    invalidate_moods_cache()
    invalidate_read_caches()
    return out


@router.get("/duplicates/fingerprint")
def list_fingerprint_duplicates(threshold: float = 0.985, db: Session = Depends(get_db)):
    """Группы аудио-дублей по фингерпринту (mfcc+chroma+tempo+key). threshold 0.9..0.999."""
    def _compute():
        from app.db.database import allow_long_statements
        from app.services import dedup_fingerprint as _fp

        allow_long_statements(db, 300000)
        groups = _fp.find_fingerprint_groups(db, threshold=threshold)
        dup_tracks = sum(len(g["tracks"]) - 1 for g in groups)
        return {"groups": groups, "group_count": len(groups), "duplicate_tracks": dup_tracks,
                "threshold": threshold}

    return _cached_read(f"fingerprint:{threshold:.4f}", 30.0, _compute)


@router.post("/duplicates/auto-fingerprint", dependencies=[Depends(require_admin)])
def auto_merge_fingerprint(payload: dict, db: Session = Depends(get_db)):
    """Автослияние аудио-дублей: {threshold=0.985, dry_run=false}. Сшивает через merge_tracks."""
    from app.db.database import allow_long_statements
    from app.services import dedup as _dd
    from app.services import dedup_fingerprint as _fp

    allow_long_statements(db, 600000)
    threshold = float((payload or {}).get("threshold") or 0.985)
    dry_run = bool((payload or {}).get("dry_run", False))
    groups = _fp.find_fingerprint_groups(db, threshold=threshold)
    if dry_run:
        return {"ok": True, "dry_run": True, "groups": len(groups),
                "tracks": sum(len(g["tracks"]) - 1 for g in groups)}
    merged = 0
    for g in groups:
        try:
            r = _dd.merge_tracks(db, g["keep_id"], g["drop_ids"])
            merged += int(r.get("merged", 0) or 0)
        except Exception:
            continue
    invalidate_moods_cache()
    invalidate_read_caches()
    return {"ok": True, "groups": len(groups), "merged": merged}


@router.get("/dedup-settings")
def get_dedup_settings(db: Session = Depends(get_db)):
    """Настройка автослияния дублей после сканирования."""
    from app.db.models import AppSetting

    row = db.get(AppSetting, "dedup")
    val = dict(row.value) if row and isinstance(row.value, dict) else {}
    return {"auto_merge": bool(val.get("auto_merge", False))}


@router.post("/dedup-settings", dependencies=[Depends(require_admin)])
def save_dedup_settings(payload: dict, db: Session = Depends(get_db)):
    from app.db.models import AppSetting

    value = {"auto_merge": bool((payload or {}).get("auto_merge", False))}
    row = db.get(AppSetting, "dedup")
    if row is None:
        db.add(AppSetting(key="dedup", value=value))
    else:
        row.value = value
    db.commit()
    return {"ok": True, **value}
