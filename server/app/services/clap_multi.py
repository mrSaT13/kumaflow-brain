"""0.5.19: multi-window CLAP backfill — 2–3 окна на трек → один вектор.

Зачем: один 10-секундный фрагмент (обычно начало) плохо описывает трек с
длинным вступлением, сменой настроения или тихим аутро. Считаем 2–3 окна
(начало / середина / конец), усредняем нормализованные CLAP-векторы и
пишем ОДИН 512-мерный вектор в ту же строку `track_embeddings` (model=
'clap_audio'), помечая `windowed=True`. Поэтому:
  * RAM recall-матрицы не растёт (те же ~177 МБ на 86k треков);
  * все существующие читатели (recall, wave, discovery, replay) получают
    multi-window автоматически, без смены модели/формата;
  * старые строки остаются fallback'ом, пока не пересчитаны;
  * backfill идёт фоном батчами, прогресс/ошибки видны в /heavy, можно
    прервать рестартом и продолжить (windowed=False ещё не обработанные).

Тяжёлый по CPU (декодирование аудио × 2–3 окна на трек): запускать на
свободном сервере, лучше с limit/ночью. `windowed=True` ставится и для
треков, где не удалось скачать/декодировать (вектор остаётся старым
single-window, причина — в `clap_audio_failures`), иначе один битый трек
вечно бы занимал очередь.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from app.core.logging import get_logger

logger = get_logger("clap_multi")

MODEL = "clap_audio"
KEY_RUN = "clap_multi_run"
RUN_STALE_SEC = 1800
_LOCK = threading.Lock()


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _load_run(db) -> dict:
    try:
        from app.db.models import AppSetting
        row = db.get(AppSetting, KEY_RUN)
        if row is not None and isinstance(row.value, dict):
            return dict(row.value)
    except Exception:
        pass
    return {}


def _save_run(db, state: dict) -> None:
    try:
        from app.db.models import AppSetting
        row = db.get(AppSetting, KEY_RUN)
        if row is None:
            db.add(AppSetting(key=KEY_RUN, value=dict(state)))
        else:
            row.value = dict(state)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def status(db=None) -> dict[str, Any]:
    """Лёгкий статус для веба: сколько уже multi-window, сколько в очереди."""
    if db is None:
        from app.db.database import session_scope
        with session_scope() as s:
            return status(s)
    from sqlalchemy import func as _func
    from app.db.models import TrackEmbedding

    total = windowed = 0
    try:
        total = int(db.query(_func.count()).select_from(TrackEmbedding).filter(
            TrackEmbedding.model == MODEL).scalar() or 0)
        windowed = int(db.query(_func.count()).select_from(TrackEmbedding).filter(
            TrackEmbedding.model == MODEL,
            TrackEmbedding.windowed.is_(True)).scalar() or 0)
    except Exception:
        pass
    run = _load_run(db)
    running = bool(run.get("running"))
    if running and run.get("started_at"):
        try:
            s0 = str(run["started_at"]).replace("Z", "").split(".")[0]
            age = (datetime.utcnow() - datetime.fromisoformat(s0)).total_seconds()
            if age > RUN_STALE_SEC:
                running = False
        except Exception:
            pass
    pct = round(100.0 * windowed / total, 1) if total else 0.0
    return {
        "ok": True,
        "total": total,
        "windowed": windowed,
        "pending": max(0, total - windowed),
        "coverage_pct": pct,
        "windows": 3,
        "running": running,
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "error": str(run.get("error") or ""),
        "last": run.get("last"),
    }


def _resolve_audio(t: dict, cfg: dict, music_dir: str):
    """Локальный файл или временная загрузка из Navidrome. -> (path, tmp_path)."""
    from app.services import audio_analysis as aa

    path = t.get("path")
    local = None
    try:
        local = aa.resolve_local_file(path, music_dir)
    except Exception:
        local = None
    if local is not None:
        return str(local), None
    ext = str(t.get("external_id") or "")
    if ext and not ext.startswith("disk:"):
        src = aa.download_from_navidrome(
            ext, cfg,
            title=t.get("title") or "",
            artist=t.get("artist_name") or "",
            album=t.get("album_name") or "",
            duration_sec=t.get("duration_sec"),
        )
        return str(src), Path(src)
    return None, None


def _mark_failure(db, tid: str, err: str) -> None:
    try:
        from app.db.models import ClapAudioFailure as _CAF
        fr = db.get(_CAF, tid)
        if fr is None:
            db.add(_CAF(track_id=tid, attempts=1, last_error=err[:500],
                        last_failed_at=datetime.utcnow()))
        else:
            fr.attempts = int(fr.attempts or 0) + 1
            fr.last_error = err[:500]
            fr.last_failed_at = datetime.utcnow()
    except Exception:
        pass


def backfill_sync(
    db,
    *,
    limit: int = 0,
    batch: int = 25,
    embed_fn: Callable[..., list[float] | None] | None = None,
    resolve_fn: Callable[[dict, dict, str], tuple] | None = None,
    progress: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Пересчитать pending-треки (windowed=False) в multi-window.

    `limit` — максимум треков за запуск (0 = все pending). Ошибки не валят
    остальные; для каждого успеха вектор обновляется в той же строке
    `clap_audio` и ставится windowed=True.
    """
    from app.db.database import session_scope
    from app.db.models import Track, TrackEmbedding
    from app.services import clap as _clap
    from app.services.media_server import get_media_server_config

    try:
        limit = max(0, int(limit or 0))
        batch = max(1, min(int(batch or 25), 200))
    except (TypeError, ValueError):
        limit, batch = 0, 25
    embed_fn = embed_fn or _clap.get_audio_embedding_multi
    resolve_fn = resolve_fn or _resolve_audio
    try:
        from app.core.config import get_settings as _gs
        music_dir = _gs().music_dir or ""
    except Exception:
        music_dir = ""
    try:
        with session_scope() as s:
            cfg = get_media_server_config(s)
    except Exception:
        cfg = {}

    t0 = time.monotonic()
    ok = fail = 0
    processed = 0
    stopped = False
    error = ""
    import numpy as _np

    while True:
        if should_stop is not None and should_stop():
            stopped = True
            break
        left = (limit - processed) if limit else batch
        if left <= 0:
            break
        take = min(batch, left)
        # Пачка берётся из pending; успешные/обработанные получают
        # windowed=True и больше не выбираются (без OFFSET и UUID-keyset).
        with session_scope() as s:
            rows = (s.query(TrackEmbedding, Track).join(
                Track, Track.id == TrackEmbedding.track_id).filter(
                TrackEmbedding.model == MODEL,
                TrackEmbedding.windowed.is_(False)).order_by(
                TrackEmbedding.track_id.asc()).limit(take).all())
            jobs = [{
                "id": str(te.track_id),
                "path": t.path, "external_id": t.external_id,
                "title": t.title, "artist_name": t.artist_name,
                "album_name": t.album_name,
                "duration_sec": t.duration_sec,
            } for te, t in rows]
        if not jobs:
            break
        for j in jobs:
            if should_stop is not None and should_stop():
                stopped = True
                break
            tid = j["id"]
            vec = None
            err = ""
            tmp = None
            try:
                src, tmp = resolve_fn(j, cfg, music_dir)
                if not src:
                    err = "нет локального файла и внешнего id"
                else:
                    vec = embed_fn(src, duration_sec=j.get("duration_sec"))
                    if not vec:
                        err = _clap.get_last_audio_error() or "get_audio_embedding_multi вернул None"
            except Exception as e:  # noqa: BLE001 — один трек не валит пачку
                err = f"{type(e).__name__}: {e}"
                logger.warning("clap_multi skip {}: {}", tid[:8], err)
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
            try:
                with session_scope() as s:
                    row = s.get(TrackEmbedding, (tid, MODEL))
                    if row is None:
                        pass
                    elif vec:
                        arr = _np.asarray(vec, dtype=_np.float32)
                        n = float(_np.linalg.norm(arr))
                        if n > 0:
                            arr = arr / n
                            row.vector = arr.tobytes()
                            row.dim = int(arr.shape[0])
                            row.windowed = True
                            ok += 1
                        else:
                            row.windowed = True
                            fail += 1
                            err = err or "нулевой вектор"
                            _mark_failure(s, tid, err)
                    else:
                        # Не блокируем очередь одним битым треком: старый
                        # single-window вектор остаётся, причина в CAF.
                        row.windowed = True
                        fail += 1
                        _mark_failure(s, tid, err or "unknown")
            except Exception as e:  # noqa: BLE001
                fail += 1
                err = str(e)[:300]
                logger.warning("clap_multi save {}: {}", tid[:8], err)
            processed += 1
            if progress is not None:
                try:
                    progress({"processed": processed, "ok": ok, "fail": fail})
                except Exception:
                    pass
        if stopped:
            break
    res = {"ok": not error, "processed": processed, "ok_count": ok,
           "failed": fail, "stopped": stopped,
           "ms": int((time.monotonic() - t0) * 1000)}
    if error:
        res["error"] = error
    return res


def start_background(db, *, limit: int = 0, batch: int = 25) -> bool:
    """Запустить multi-window backfill в фоне. False — уже идёт."""
    with _LOCK:
        run = _load_run(db)
        if run.get("running") and run.get("started_at"):
            try:
                s0 = str(run["started_at"]).replace("Z", "").split(".")[0]
                age = (datetime.utcnow() - datetime.fromisoformat(s0)).total_seconds()
                if age < RUN_STALE_SEC:
                    return False
            except Exception:
                pass
        _save_run(db, {"running": True, "started_at": _now(),
                       "finished_at": None, "error": "",
                       "last": run.get("last"),
                       "params": {"limit": int(limit or 0), "batch": int(batch or 25)}})

    def _work():
        from app.db.database import SessionLocal
        s = SessionLocal()
        err = ""
        res = None
        try:
            def _prog(p: dict):
                # обновляем прогресс не чаще раза в ~2 батча
                if int(p.get("processed") or 0) % 10 == 0:
                    try:
                        _save_run(s, {"running": True,
                                      "started_at": (_load_run(s) or {}).get("started_at"),
                                      "finished_at": None, "error": "",
                                      "last": (_load_run(s) or {}).get("last"),
                                      "progress": dict(p)})
                    except Exception:
                        pass
            res = backfill_sync(s, limit=limit, batch=batch, progress=_prog)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:300]
            logger.warning("clap_multi bg failed: {}", err)
            try:
                s.rollback()
            except Exception:
                pass
        finally:
            try:
                prev = _load_run(s)
                _save_run(s, {"running": False,
                              "started_at": prev.get("started_at"),
                              "finished_at": _now(), "error": err,
                              "last": res if res is not None else prev.get("last"),
                              "params": prev.get("params") or {}})
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass

    threading.Thread(target=_work, daemon=True, name="clap-multi-backfill").start()
    return True
