"""0.5.20: фоновый «изолят»-обновлятор тяжёлых read-only отчётов библиотеки.

Зачем. `overview` / `health` / `source-report` / `duplicates` / покрытие
Сонара — это COUNT'ы и проходы по 88k+ треков, 86k+ эмбеддингов и 112k+
оценок. Раньше их считал сам HTTP-запрос: под нагрузкой (скан/перелив/анализ)
он упирался в statement_timeout или держал соединение из пула API десятки
секунд. Теперь раз в TTL отдельный фоновый поток (своя сессия БД, никак не
связанная с запросами) пересчитывает снимок и кладёт его в AppSetting
``lib_snapshot:<name>``. Эндпоинты читают готовый снимок и отдают его
мгновенно (+ поля snapshot_at / snapshot_age_sec).

Если снимка ещё нет (первый запуск после обновления) — эндпоинт один раз
посчитает его синхронно с увеличенным statement_timeout и сохранит; дальше
снимок всегда свежий из фона.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

from app.core.logging import get_logger

logger = get_logger("library_snapshot")

PREFIX = "lib_snapshot:"
# TTL снимков (сек): чем тяжелее отчёт — тем реже.
TTL = {
    # 0.5.20.1: overview — несколько COUNT'ов по 88k+ треков; на i3 и 45 с
    # достаточно, а мутации (скан/анализ) сбрасывают снимок сами.
    "overview": 45.0,
    # 0.5.20.1: health/source_report/duplicates/покрытие Сонара — тяжёлые
    # проходы по 88k+ трекам. На i3 при TTL 60 с они конкурировали с
    # /api/wave/continue (старт волны уходил в ReadTimeout/429). Теперь
    # 10 минут, а до первого запроса они вообще не греются (см. refresh_due).
    "health": 600.0,
    "source_report": 600.0,
    "duplicates": 600.0,
    "sonar": 600.0,
}
# Порядок обновления: сначала лёгкие/частые.
_ORDER = ("overview", "health", "source_report", "duplicates", "sonar")
_REFRESH_LOCK = threading.Lock()


def _key(name: str) -> str:
    return PREFIX + str(name)


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.utcfromtimestamp(float(ts)).isoformat() + "Z"
    except Exception:
        return None


def _load_row(db, name: str) -> dict | None:
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, _key(name))
        if row is not None and isinstance(row.value, dict):
            return dict(row.value)
    except Exception:
        pass
    return None


def _save_row(db, name: str, data: dict) -> None:
    try:
        from app.db.models import AppSetting

        val = {"at": time.time(), "data": data}
        row = db.get(AppSetting, _key(name))
        if row is None:
            db.add(AppSetting(key=_key(name), value=val))
        else:
            row.value = val
        db.commit()
    except Exception as e:  # noqa: BLE001 — снимок не должен ронять запрос
        logger.warning("snapshot save failed {}: {}", name, e)
        try:
            db.rollback()
        except Exception:
            pass


def snapshot_get(db, name: str, compute_fn, *, ttl: float | None = None) -> dict:
    """Свежий снимок из AppSetting; если устарел/нет — пересчитать и сохранить."""
    ttl_s = float(ttl if ttl is not None else TTL.get(name, 30.0))
    now = time.time()
    row = _load_row(db, name)
    if row is not None and isinstance(row.get("data"), dict):
        age = now - float(row.get("at") or 0.0)
        if age < ttl_s:
            out = dict(row["data"])
            out["snapshot_at"] = _iso(row.get("at"))
            out["snapshot_age_sec"] = max(0, int(age))
            return out
    data = compute_fn()
    if isinstance(data, dict):
        _save_row(db, name, data)
        out = dict(data)
        out["snapshot_at"] = _iso(time.time())
        out["snapshot_age_sec"] = 0
        return out
    return data


def invalidate_snapshots(db, *names: str) -> None:
    """Удалить снимки (после мутаций, чтобы следующий запрос увидел свежее)."""
    try:
        from app.db.models import AppSetting

        targets = [k for k in (names or _ORDER) if k]
        rows = db.query(AppSetting).filter(AppSetting.key.in_([_key(k) for k in targets])).all()
        for r in rows:
            db.delete(r)
        if rows:
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Вычисления (перенесены из api/library.py, чтобы их звал и фоновый обновлятор)
# ---------------------------------------------------------------------------

def compute_overview(db) -> dict:
    from sqlalchemy import and_, case, func

    from app.db.database import allow_long_statements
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
    from app.services.media_server import get_media_server_config

    allow_long_statements(db, 120000)
    cfg = get_media_server_config(db)
    real_url = cfg.get("url") if cfg.get("url") not in ("", "http://localhost", "https://localhost") else None
    active = None
    if real_url:
        srv = db.query(MediaServer).filter(MediaServer.url == real_url).first()
        if srv:
            active = srv.url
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
        .group_by(TrackEmbedding.model).all()
    }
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


def compute_health(db) -> dict:
    from sqlalchemy import or_

    from app.db.database import allow_long_statements
    from app.db.models import Lyrics, Track, TrackFeatures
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


def compute_source_report(db) -> dict:
    from app.db.database import allow_long_statements
    from app.services import dedup as _dd

    allow_long_statements(db, 600000)
    rep = _dd.source_report(db)
    try:
        from app.db.models import LocalFileLink

        rep["linked_files"] = db.query(LocalFileLink).count()
    except Exception:
        rep["linked_files"] = None
    return rep


def compute_duplicates(db, limit: int = 200) -> dict:
    from app.db.database import allow_long_statements
    from app.services import dedup as _dd

    allow_long_statements(db, 120000)
    groups = _dd.find_duplicate_groups(db, limit_groups=int(limit))
    dup_tracks = sum(len(g["tracks"]) - 1 for g in groups)
    return {"groups": groups, "group_count": len(groups), "duplicate_tracks": dup_tracks}


def compute_sonar_coverage(db) -> dict:
    from app.db.database import allow_long_statements
    from app.services import sonar as _sonar

    allow_long_statements(db, 180000)
    return _sonar.coverage(db)


_COMPUTE = {
    "overview": lambda db: compute_overview(db),
    "health": lambda db: compute_health(db),
    "source_report": lambda db: compute_source_report(db),
    "duplicates": lambda db: compute_duplicates(db, 200),
    "sonar": lambda db: compute_sonar_coverage(db),
}


def refresh_due(force: bool = False) -> list[str]:
    """Пересчитать устаревшие снимки. Возвращает список обновлённых имён."""
    if not _REFRESH_LOCK.acquire(blocking=False):
        return []
    updated: list[str] = []
    try:
        from app.db.database import session_scope

        now = time.time()
        for name in _ORDER:
            try:
                with session_scope() as db:
                    row = _load_row(db, name)
                    ttl = float(TTL.get(name, 30.0))
                    if not force:
                        if row is None and name != "overview":
                            # Тяжёлые отчёты не считаем на старте/вхолостую:
                            # первый запрос к эндпоинту посчитает и сохранит
                            # снимок, дальше его обновляет фоновый поток по TTL.
                            continue
                        if row is not None and (now - float(row.get("at") or 0.0)) < ttl:
                            continue
                with session_scope() as db:
                    data = _COMPUTE[name](db)
                if isinstance(data, dict):
                    with session_scope() as db:
                        _save_row(db, name, data)
                    updated.append(name)
            except Exception as e:  # noqa: BLE001 — один отчёт не валит остальные
                logger.warning("snapshot refresh {} failed: {}", name, e)
    finally:
        _REFRESH_LOCK.release()
    return updated


async def snapshot_loop() -> None:
    """Корутина для lifespan backend: фоновое обновление снимков."""
    import asyncio as _asyncio

    while True:
        try:
            await _asyncio.to_thread(refresh_due)
        except Exception as e:  # noqa: BLE001
            logger.warning("snapshot loop: {}", e)
        try:
            # 0.5.20: авто-эксперимент adaptive-сидов (внутри свой throttle 5 мин).
            from app.db.database import session_scope as _ss
            from app.services import wave_experiment as _wexp

            def _exp_tick() -> None:
                with _ss() as _db:
                    _wexp.auto_tick(_db)

            await _asyncio.to_thread(_exp_tick)
        except Exception as e:  # noqa: BLE001
            logger.warning("experiment tick: {}", e)
        await _asyncio.sleep(5.0)
