"""«Сонар»: recognize для плееров, enroll/dedup/enrich для админа.

Контракт для клиентов (плееры/приложения):
  POST /api/sonar/recognize (multipart, поле ``audio``, до ~10МБ, 5-20с записи)
  -> {ok, match: {track_id, external_id, title, artist_name, ...} | None,
      query_hashes, took_ms}
Распознавание работает, только когда админ включил тумблер
(Настройки → Автоматизация → Сонар) и снял отпечатки (enroll).
"""
from __future__ import annotations

import os
import threading
import time

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from app.core.auth import require_admin, require_brain_auth
from app.db import get_db

router = APIRouter(dependencies=[Depends(require_brain_auth)])

MAX_UPLOAD_MB = 10


def _make_sonar_limiter():
    raw = (os.environ.get("SONAR_MAX_CONCURRENCY") or "2").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 2
    return threading.BoundedSemaphore(n) if n > 0 else None


# Ограничитель одновременных распознаваний на процесс (как у волны):
# декод+матч тяжёлые, лавина запросов не должна занять весь пул БД/CPU.
_SONAR_LIMITER = _make_sonar_limiter()


def _acquire_sonar_slot(request: Request):
    try:
        limit = int(os.environ.get("SONAR_RATE_LIMIT", "30") or 30)
    except ValueError:
        limit = 30  # мусор в env не должен ронять каждый /recognize
    if limit > 0:
        from app.services import rate_limit as _rate

        ok, wait = _rate.hit(
            f"sonar:{_rate.client_ip(request)}", limit, 60)
        if not ok:
            raise HTTPException(
                429,
                f"Слишком много распознаваний. Повторите через {wait} с",
                headers={"Retry-After": str(wait)},
            )
    limiter = _SONAR_LIMITER
    if limiter is None:
        return None
    if not limiter.acquire(blocking=False):
        raise HTTPException(
            429,
            "sonar is busy, retry in a few seconds",
            headers={"Retry-After": "5"},
        )
    return limiter


def _release_sonar_slot(limiter) -> None:
    if limiter is not None:
        try:
            limiter.release()
        except Exception:
            pass


def _ensure_enabled(db) -> None:
    from app.services import automation as _auto
    if not _auto.sonar_enabled(db):
        raise HTTPException(403, "Сонар выключен тумблером "
                                 "(админ: Настройки → Автоматизация → Сонар)")


@router.get("", include_in_schema=False)
@router.get("/")
def sonar_status(db: Session = Depends(get_db)):
    from app.services import automation as _auto
    from app.services import library_snapshot as _ls
    # 0.5.20.1: _sonar забыли импортировать в этой функции — GET /api/sonar
    # падал с NameError (500), UI не видел fingerprinted/needs_rebuild и
    # запускал «Сонар» без force-пересборки.
    from app.services import sonar as _sonar
    # 0.5.20: покрытие — из фонового снимка (count по 3.6M+ хэшей раньше
    # занимал ~9 с на каждый GET /api/sonar).
    # 0.5.20.1: если снимок/расчёт почему-то падает — не отдаём 500 (без него
    # UI не видит fingerprinted>0 и запускает «Сонар» без force-пересборки).
    coverage_error = False
    try:
        cov = _ls.snapshot_get(db, "sonar", lambda: _ls.compute_sonar_coverage(db))
    except Exception:
        coverage_error = True
        try:
            db.rollback()
        except Exception:
            pass
        try:
            cov = _sonar.coverage(db)
        except Exception:
            cov = {"tracks_total": 0, "fingerprinted": 0,
                   "hashes_total": 0, "coverage_pct": 0.0}
    fpv = ""
    try:
        from app.db.models import AppSetting as _AS

        _row = db.get(_AS, "sonar_fingerprint_version")
        if _row is not None and isinstance(_row.value, dict):
            fpv = str(_row.value.get("v") or "")
    except Exception:
        fpv = ""
    return {
        "ok": True, "enabled": bool(_auto.sonar_enabled(db)),
        "coverage": cov,
        "coverage_error": coverage_error,
        "fingerprint_version": _sonar.FINGERPRINT_VERSION,
        "stored_fingerprint_version": fpv or None,
        # 0.5.20: новая формула отпечатков несовместима со старой — после
        # обновления нужна пересборка «Начать поиск» с force (см. /api/sonar/enroll?force=true).
        "needs_rebuild": (bool(cov.get("fingerprinted")) and fpv != _sonar.FINGERPRINT_VERSION)
        or coverage_error,
    }


@router.post("/enroll", dependencies=[Depends(require_admin)])
def sonar_enroll(limit: int = 0, force: bool = False,
                 db: Session = Depends(get_db)):
    """Снять отпечатки пачкой (resume — готовые пропускаем).

    limit=0 -> SONAR_CHUNK. В конце пачки задача сама ставит следующую
    (scan_runs.chain_run), поэтому «Сонар» больше не упирается в 500
    треков за клик. Мёртвый running-ран не блокирует новый запуск.
    """
    from app.db.models import ScanRun, ScanLog, Track
    from app.services import scan_runs as _sruns
    from app.services import sonar as _sonar
    from app.services.media_server import resolve_active_server
    from app.services.queue import enqueue
    from app.workers.tasks import SONAR_CHUNK
    from app.workers.tasks import sonar_enroll as _task
    import uuid as _uuid

    _ensure_enabled(db)
    chunk = max(0, int(limit or 0)) or SONAR_CHUNK
    existing = (
        db.query(ScanRun)
        .filter(ScanRun.phase == "sonar", ScanRun.status.in_(["queued", "running"]))
        .all()
    )
    alive = []
    for old in existing:
        reason = _sruns.stale_reason(db, old)
        if reason is None:
            alive.append(old)
        else:
            _sruns.mark_stale(db, old, reason)
    if existing:
        db.commit()
    if alive:
        raise HTTPException(409, f"Сонар уже выполняется (run {str(alive[0].id)[:8]})")
    # force=true — полная пересборка: старые отпечатки удаляются (они от
    # другого алгоритма/битые) и обычным resume-сканом проходим всю музыку
    # заново. Сброс ставим ПОСЛЕ enqueue: если постановка в очередь упала
    # (Redis), отпечатки ещё целы — уничтожать данные без запуска пересборки
    # нельзя. Окно гонки «воркер стартовал раньше сброса» — микросекунды
    # (enqueue -> тут же TRUNCATE) против миллисекунд на пробуждение job.
    cleared = False
    server = resolve_active_server(db)
    db.commit()
    total = db.query(Track).count()
    run = ScanRun(id=str(_uuid.uuid4()), server_id=server.id, phase="sonar",
                  status="running", total_items=total, processed_items=0)
    db.add(run)
    db.flush()
    job_id = enqueue(_task, str(run.id), job_timeout=7200,
                     limit=chunk, force=False)
    if force:
        cleared = _sonar.reset_fingerprints(db)
    run.metadata_extra = {
        "job_id": job_id,
        "job_kwargs": {"limit": chunk, "force": False},
    }
    try:
        from app.db.models import AppSetting as _AS, AudioFingerprint as _AF0

        _had_old = db.query(_AF0.track_id).first() is not None
        # Версию помечаем только для чистой пересборки (force) или первого
        # enroll: если в базе старые отпечатки без force — они несовместимы,
        # и status должен продолжать показывать needs_rebuild=true.
        if force or not _had_old:
            _vrow = db.get(_AS, "sonar_fingerprint_version")
            if _vrow is None:
                db.add(_AS(key="sonar_fingerprint_version",
                           value={"v": _sonar.FINGERPRINT_VERSION}))
            else:
                _vrow.value = {"v": _sonar.FINGERPRINT_VERSION}
    except Exception:
        pass
    db.add(ScanLog(
        id=str(_uuid.uuid4()), run_id=run.id, level="info",
        message=(
            f"Sonar enroll queued (job {job_id}, пачка {chunk})"
            + (" — полная пересборка: старые отпечатки удалены" if cleared else "")
            + ("" if cleared or not force else " — ВНИМАНИЕ: не удалось сбросить старые отпечатки")
        ),
    ))
    db.commit()
    return {"queued": True, "job_id": job_id, "run_id": str(run.id),
            "limit": chunk, "rebuild": bool(force), "cleared": cleared}


@router.post("/recognize")
async def sonar_recognize(request: Request, audio: UploadFile = File(...),
                          db: Session = Depends(get_db)):
    """Что сейчас играет? Прими запись с клиента, верни трек библиотеки."""
    from app.services import sonar as _sonar
    _ensure_enabled(db)
    slot = _acquire_sonar_slot(request)
    tmp = None
    t0 = time.monotonic()
    try:
        try:
            blob = await audio.read()
        except Exception:
            raise HTTPException(400, "не прочитал загрузку")
        if not blob:
            raise HTTPException(400, "пустая запись")
        if len(blob) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(400, f"запись больше {MAX_UPLOAD_MB} МБ")
        import tempfile as _tf
        suffix = ".wav"
        try:
            fn = (audio.filename or "").lower()
            if "." in fn:
                suffix = "." + fn.rsplit(".", 1)[-1][:8]
        except Exception:
            pass
        try:
            with _tf.NamedTemporaryFile(delete=False, suffix=suffix) as f:
                f.write(blob)
                tmp = f.name
        except Exception:
            raise HTTPException(400, "не сохранил загрузку")
        try:
            y, f_sr = _sonar.load_mono(tmp, duration=_sonar.QUERY_SECONDS + 5.0)
            qhashes = _sonar.fingerprint_samples(y, f_sr,
                                                 max_seconds=_sonar.QUERY_SECONDS)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"не декодировал аудио: {str(e)[:200]}")
        if not qhashes:
            return {"ok": True, "match": None,
                    "query_hashes": 0, "took_ms": int((time.monotonic() - t0) * 1000),
                    "note": "в записи нет устойчивых пиков (тишина/шум)"}
        m = _sonar.recognize_track(db, qhashes)
        return {"ok": True, "match": m, "query_hashes": len(qhashes),
                "took_ms": int((time.monotonic() - t0) * 1000)}
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        _release_sonar_slot(slot)


@router.get("/duplicates", dependencies=[Depends(require_admin)])
def sonar_duplicates(min_shared: int = 25, min_ratio: float = 0.25,
                     limit: int = 200, offset: int = 0,
                     max_tracks: int = 2000,
                     db: Session = Depends(get_db)):
    """Кандидаты-дубли по хэшам: доля совпадения, страницы, лимит выборки."""
    from app.services import sonar as _sonar
    _ensure_enabled(db)
    res = _sonar.duplicates_page(
        db,
        # Без `or дефолт`: переданный явно 0 — это 0 (кламп), а не «не указан».
        min_shared=max(5, int(min_shared)),
        max_tracks=max(100, min(int(max_tracks), 10000)),
        min_ratio=max(0.0, min(float(min_ratio), 1.0)),
        limit=max(1, min(int(limit), 1000)),
        offset=max(0, int(offset)),
    )
    return {"ok": True, **res}


@router.post("/enrich", dependencies=[Depends(require_admin)])
def sonar_enrich(db: Session = Depends(get_db)):
    """Добить пустые genre/year/album из фингерпринт-двойника."""
    from app.services import sonar as _sonar
    _ensure_enabled(db)
    return _sonar.enrich(db)
