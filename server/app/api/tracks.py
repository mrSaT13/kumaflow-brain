from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.db import get_db, models
from app.core.auth import require_admin, require_brain_auth
from app.db.models import ScanLog, ScanRun, Track, TrackFeatures, TrackCluster, Lyrics, TrackMetadataEnrich
from app.services import bridge as bridge_svc
from app.services.queue import enqueue
from app.workers.tasks import analyze_single

router = APIRouter(dependencies=[Depends(require_brain_auth)])


def _track_source(t: Track) -> str:
    ext = (t.external_id or "")
    if ext.startswith("disk:") or ext.startswith("dartist:") or ext.startswith("dalbum:"):
        return "disk"
    if ext.startswith("demo-"):
        return "demo"
    return "navidrome"


def _track_to_dict(t: Track) -> dict:
    return {
        "id": str(t.id),
        "external_id": t.external_id,
        "title": t.title,
        "artist_name": t.artist_name,
        "album_name": t.album_name,
        "genre": t.genre,
        "duration_sec": t.duration_sec,
        "year": t.year,
        "cover_art_id": t.cover_art_id,
        "play_count": t.play_count,
        "rating": t.rating,
        "starred": t.starred,
        "last_played_at": t.last_played_at.isoformat() if t.last_played_at else None,
        "server_id": str(t.server_id) if t.server_id else None,
        "source": _track_source(t),
    }


@router.get("", include_in_schema=False)
@router.get("/")
def list_tracks(
    q: str | None = None,
    genre: str | None = None,
    artist: str | None = None,
    source: str | None = None,
    server_id: str | None = None,
    mood: str | None = None,
    country: str | None = None,
    limit: int = Query(100, le=500),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    # Показываем ВСЕ треки (Navidrome + файлы с диска + демо).
    # Раньше был фильтр по active server — файлы с диска, привязанные
    # к другой строке media_servers, пропадали из выдачи.
    query = db.query(Track)
    if server_id:
        query = query.filter(Track.server_id == server_id)
    if source == "disk":
        query = query.filter(Track.external_id.like("disk:%"))
    elif source == "navidrome":
        query = query.filter(~Track.external_id.like("disk:%"), ~Track.external_id.like("demo-%"))
    elif source == "demo":
        query = query.filter(Track.external_id.like("demo-%"))
    if q:
        like = f"%{q.lower()}%"
        conds = [Track.title.ilike(like), Track.artist_name.ilike(like),
                 Track.album_name.ilike(like)]
        # Выученные алиасы работают и в обычном поиске: сказал/набрал
        # «скиндред» — находим Skindred, даже если клиент не зовёт /resolve.
        try:
            from app.db.models import QueryAlias
            from app.services.query_resolver import ALIAS_FUZZY_MIN, score_pair
            from app.services.text_tools import norm_key

            qk = norm_key(q)
            extra: list[str] = []
            for alias, target in db.query(QueryAlias.alias, QueryAlias.target_name).all():
                if not target:
                    continue
                if norm_key(alias) == qk:
                    extra.append(str(target))
                    continue
                try:
                    sc, _ = score_pair(q, alias)
                except Exception:
                    sc = 0.0
                if sc >= ALIAS_FUZZY_MIN:
                    extra.append(str(target))
            for nm in dict.fromkeys(extra):
                pat = f"%{nm.lower()}%"
                conds.extend([
                    Track.title.ilike(pat),
                    Track.artist_name.ilike(pat),
                    Track.album_name.ilike(pat),
                ])
        except Exception:
            pass
        query = query.filter(or_(*conds))
    if genre:
        query = query.filter(Track.genre == genre)
    if artist:
        query = query.filter(Track.artist_name == artist)
    if country:
        # Страна живёт в метаданных артиста из моста. Фильтр аддитивный:
        # без синхронизированных метаданных треки не исчезают (пусто).
        from app.db.models import ArtistMetadata
        from app.services.bridge import artist_key

        want_country = country.strip().upper()
        names = [
            str(r.name) for r in db.query(ArtistMetadata).filter(
                ArtistMetadata.country.isnot(None)).all()
            if str(r.country or "").upper() == want_country
        ]
        lowered = [n.lower() for n in names]
        if not names:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        query = query.filter(
            Track.artist_name.in_(names) | func.lower(Track.artist_name).in_(lowered))
    if mood:
        # Настроение из TrackFeatures.mood_labels. Сравнение — по
        # нормализованным меткам (strip + lower) в Python, а не JSON-LIKE:
        # LIKE с кавычками ломался на метках с пробелами (« агрессивный »),
        # регистре (sqlite lower() — только ASCII) и \uXXXX-экранировании
        # (бэкслэш — escape-символ LIKE в postgres). Каталог /moods считал
        # strip().lower(), а фильтр искал подстроку в кавычках — цифра в
        # дропдауне была, а выдача давала 0. Так чинятся и старые грязные
        # строки без миграции данных.
        #
        # Каталог отдаёт КАНОНИЧЕСКИЕ коды ('aggressive'), а в базе лежат
        # сырые слова ('агрессивный', 'боевой'). Поэтому сравниваем и по
        # сырому слову (как было), и по нормализованному коду — иначе
        # выбор из дропдауна давал бы 0, а счётчик в дропдауне — нет.
        from app.db.models import TrackFeatures as _TF
        from app.services.wave import norm_mood as _norm_mood

        _m = str(mood).strip().lower()
        # LIKE-инъекция/кавычки из запроса — режем, иначе ломается фильтр
        _m = "".join(c for c in _m if c not in ("\"", "%", "_", "\\"))[:64]
        if not _m:
            raise HTTPException(400, "invalid mood")
        try:
            _mq = _norm_mood(_m) or _m
        except Exception:
            _mq = _m
        _hit_ids: list[str] = []
        try:
            for (tid, labels) in db.query(_TF.track_id, _TF.mood_labels).yield_per(5000):
                if not labels:
                    continue
                try:
                    for m in (labels or []):
                        s = str(m or "").strip().lower()
                        if not s:
                            continue
                        if s == _m:
                            _hit_ids.append(tid)
                            break
                        try:
                            if (_norm_mood(s) or "") == _mq:
                                _hit_ids.append(tid)
                                break
                        except Exception:
                            continue
                except Exception:
                    continue
        except Exception:
            _hit_ids = []
        if not _hit_ids:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        query = query.filter(Track.id.in_(_hit_ids))
    total = query.count()
    rows = query.order_by(Track.title.asc()).offset(offset).limit(limit).all()
    return {"items": [_track_to_dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/{track_id}")
def get_track(track_id: str, db: Session = Depends(get_db)):
    # Принимаем uuid И external_id (Navidrome song id): мобила шлёт external_id.
    # Раньше здесь был строгий db.get(Track, task_id) → 404 на каждый трек,
    # из-за чего обогащение настроений на телефоне молча не работало.
    from app.services.track_resolve import get_track as _resolve_track

    t = _resolve_track(db, track_id)
    if not t:
        raise HTTPException(404, "track not found")
    tid = str(t.id)

    f = db.get(TrackFeatures, tid)
    cluster = (
        db.query(TrackCluster).filter(TrackCluster.track_id == tid).first()
    )
    lyric = (
        db.query(Lyrics)
        .filter(Lyrics.track_id == tid)
        .order_by(Lyrics.fetched_at.desc())
        .first()
    )
    enrich = (
        db.query(TrackMetadataEnrich)
        .filter(TrackMetadataEnrich.track_id == tid)
        .all()
    )

    return {
        **_track_to_dict(t),
        "features": (
            {
                "tempo_bpm": f.tempo_bpm,
                "key": f.key_name,
                "scale": f.scale,
                "energy": f.energy,
                "danceability": f.danceability,
                "valence": f.valence,
                "arousal": f.arousal,
                "loudness_db": f.loudness_db,
                "spectral_centroid": f.spectral_centroid,
                "spectral_rolloff": f.spectral_rolloff,
                "zero_crossing_rate": f.zero_crossing_rate,
            }
            if f
            else {}
        ),
        "mood_vector": f.mood_vector if f else None,
        "moods": f.mood_labels if f and f.mood_labels else [],
        "cluster": (
            {"id": cluster.cluster_id, "algorithm": cluster.algorithm}
            if cluster
            else None
        ),
        "lyrics": (
            {
                "provider": lyric.provider,
                "text": lyric.text,
                "language": lyric.language,
                "source_url": lyric.source_url,
            }
            if lyric
            else None
        ),
        "metadata": {row.source: row.data for row in enrich},
        # Аддитивно: метаданные артиста из моста, если уже синхронизированы.
        "artist_metadata": (
            bridge_svc.meta_to_dict(_arow)
            if (_arow := bridge_svc.get_cached_meta(db, t.artist_name)) is not None
            else None
        ),
    }


@router.post("/{track_id}/analyze", dependencies=[Depends(require_admin)])
def analyze_track_now(track_id: str, db: Session = Depends(get_db)):
    """Sonic-анализ одного трека прямо сейчас (кнопка на странице трека)."""
    try:
        uuid.UUID(track_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    t = db.get(Track, track_id)
    if not t:
        raise HTTPException(404, "track not found")
    run = ScanRun(
        id=str(uuid.uuid4()),
        server_id=t.server_id,
        phase="analysis",
        status="running",
        total_items=1,
        processed_items=0,
        started_at=datetime.utcnow(),
    )
    db.add(run)
    db.flush()
    job_id = enqueue(analyze_single, str(run.id), str(track_id), job_timeout=1200)
    db.add(ScanLog(id=str(uuid.uuid4()), run_id=run.id, level="info",
                   message=f"Sonic-анализ трека «{t.artist_name} — {t.title}» (job {job_id})"))
    db.commit()
    return {"queued": True, "run_id": str(run.id), "job_id": job_id}


@router.post("/{track_id}/lyrics")
def fetch_track_lyrics_now(track_id: str, db: Session = Depends(get_db)):
    """Загрузка текста одного трека (LRCLIB + AI-настроение)."""
    try:
        uuid.UUID(track_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    t = db.get(Track, track_id)
    if not t:
        raise HTTPException(404, "track not found")
    from app.workers.tasks import lyrics_fetch_one

    res = lyrics_fetch_one(str(track_id))
    if res.get("status") != "success":
        return {"ok": False, "error": res.get("error")}
    return {"ok": True, **res}
