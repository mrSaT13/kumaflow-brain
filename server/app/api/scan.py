from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.auth import require_admin, require_brain_auth
from app.db import get_db, models
from app.db.models import ScanRun, ScanLog
from app.services import scan_runs
from app.services.demo import ensure_demo_server, seed_demo_library
from app.services.media_server import ensure_media_server_row, get_media_server_config
from app.services.queue import enqueue
from app.workers.tasks import (
    CLAP_AUDIO_CHUNK,
    CLAP_TEXT_CHUNK,
    SONAR_CHUNK,
    library_scan,
    navidrome_reconcile,
    recannonicalize_job,
    sonic_analysis,
    lyrics_fetch,
    cluster_build,
    collab_build,
    clap_embed,
    clap_embed_audio,
    smart_playlists,
)

logger = get_logger("api.scan")
router = APIRouter(dependencies=[Depends(require_brain_auth)])

# 0.5.20: полный скан библиотеки на 150k треков шёл 2 ч 01 мин и упирался в
# прежний job_timeout=7200 ровно на финализации. Даём запас 6 ч; сам импорт
# фиксируется success сразу после «Готово» (см. library_scan), поэтому даже
# убитый на пост-шагах job больше не превращается в «Провалено».
LIBRARY_JOB_TIMEOUT = 21600


def _run_to_dict(r: ScanRun) -> dict:
    job_id = None
    meta = {}
    try:
        meta = dict(r.metadata_extra or {})
        job_id = meta.get("job_id")
    except Exception:
        meta = {}
        job_id = None
    return {
        "id": str(r.id),
        "phase": r.phase,
        "status": r.status,
        "total_items": r.total_items,
        "processed_items": r.processed_items,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "error": r.error,
        "job_id": job_id,
        "chained_from": meta.get("chained_from"),
        # Итог фоновой задачи (сейчас пишет recannonicalize_job) — чтобы UI
        # после завершения показал «сшито N» без чтения логов.
        "result": meta.get("result"),
        "cancellable": r.status in ("queued", "running"),
    }


def _group_runs(rows: list[ScanRun]) -> list[dict]:
    """Свернуть цепочки автопродолжения (CLAP/Сонар пачками) в одну строку.

    Каждая пачка — отдельный RQ-job и отдельная запись ScanRun (иначе RQ
    убивает джоб по таймауту и теряет прогресс), но в истории пользователь
    должен видеть одну задачу «CLAP аудио» с общим прогрессом, а не сотни
    строк «частично». Группируем по цепочке chained_from: берём последнюю
    пачку для прогресса/статуса и самую раннюю — для времени старта.
    """
    by_id = {str(r.id): r for r in rows}

    # 0.5.20: до фикса автопродолжение sonic-анализа создавало ScanRun без
    # chained_from — история забивалась десятками строк «Sonic-анализ 10/10».
    # Подряд идущие analysis-раны, где следующий стартовал сразу после финиша
    # предыдущего, считаем одной цепочкой (для новых ранов chained_from уже есть).
    synth_parent: dict[str, str] = {}
    try:
        ordered = sorted(rows, key=lambda x: (x.started_at or datetime.min))
        prev_a = None
        for r in ordered:
            if str(getattr(r, "phase", "") or "") != "analysis":
                prev_a = None
                continue
            try:
                meta_r = dict(r.metadata_extra or {})
            except Exception:
                meta_r = {}
            if prev_a is not None and not meta_r.get("chained_from"):
                try:
                    a, b = prev_a.finished_at, r.started_at
                    if a is not None and b is not None and abs((b - a).total_seconds()) <= 180.0:
                        synth_parent[str(r.id)] = str(prev_a.id)
                except Exception:
                    pass
            prev_a = r
    except Exception:
        synth_parent = {}

    def _parent_id(r: ScanRun) -> str | None:
        try:
            pid = (r.metadata_extra or {}).get("chained_from")
        except Exception:
            pid = None
        pid = str(pid) if pid else None
        if not pid:
            pid = synth_parent.get(str(r.id))
        return pid or None

    def root_of(r: ScanRun) -> str:
        seen: set[str] = set()
        cur = r
        while True:
            cid = str(cur.id)
            if cid in seen:
                break
            seen.add(cid)
            pid = _parent_id(cur)
            if not pid or pid not in by_id:
                break
            cur = by_id[pid]
        return str(cur.id)

    groups: dict[str, list[ScanRun]] = {}
    for r in rows:
        groups.setdefault(root_of(r), []).append(r)
    out: list[dict] = []
    for root, items in groups.items():
        items.sort(key=lambda x: (x.started_at or datetime.min))
        latest = items[-1]
        first = items[0]
        active = [x for x in items if x.status in ("queued", "running")]
        status = active[-1].status if active else latest.status
        d = _run_to_dict(latest)
        d["id"] = str(latest.id)
        d["status"] = status
        d["processed_items"] = max(int(x.processed_items or 0) for x in items)
        d["total_items"] = max(int(x.total_items or 0) for x in items)
        d["started_at"] = first.started_at.isoformat() if first.started_at else None
        d["finished_at"] = (
            None if active
            else (latest.finished_at.isoformat() if latest.finished_at else None)
        )
        d["error"] = None if active else latest.error
        d["batches"] = len(items)
        d["chain_root"] = root
        d["cancellable"] = bool(active)
        out.append(d)
    out.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    return out


def _chain_run_ids(db: Session, run_id: str) -> list[str]:
    """Все id пачек одной цепочки (для сводных логов в истории)."""
    try:
        row = db.get(ScanRun, run_id)
    except Exception:
        row = None
    if row is None:
        return [run_id]
    # Находим корень, идя назад по chained_from.
    cur = row
    seen: set[str] = set()
    while True:
        cid = str(cur.id)
        if cid in seen:
            break
        seen.add(cid)
        try:
            pid = (cur.metadata_extra or {}).get("chained_from")
        except Exception:
            pid = None
        if not pid:
            break
        parent = db.get(ScanRun, str(pid))
        if parent is None:
            break
        cur = parent
    root = cur
    # Собираем всех потомков корня по chained_from.
    siblings = (
        db.query(ScanRun)
        .filter(ScanRun.phase == root.phase)
        .order_by(ScanRun.started_at.asc())
        .all()
    )
    children: dict[str, list[ScanRun]] = {}
    for r in siblings:
        try:
            pid = (r.metadata_extra or {}).get("chained_from")
        except Exception:
            pid = None
        if pid:
            children.setdefault(str(pid), []).append(r)
    ids: list[str] = []
    stack = [root]
    seen2: set[str] = set()
    while stack:
        r = stack.pop()
        rid = str(r.id)
        if rid in seen2:
            continue
        seen2.add(rid)
        ids.append(rid)
        stack.extend(children.get(rid, []))
    # Плюс предки запрошенного run_id (если запросили не корень).
    cur = row
    while str(cur.id) not in seen2:
        ids.append(str(cur.id))
        seen2.add(str(cur.id))
        try:
            pid = (cur.metadata_extra or {}).get("chained_from")
        except Exception:
            pid = None
        if not pid:
            break
        parent = db.get(ScanRun, str(pid))
        if parent is None:
            break
        cur = parent
    return ids


def _start_run(phase: str, fn, db: Session, *, total: int = 0, job_kwargs: dict | None = None, job_timeout: int = 1800) -> ScanRun:
    # защита от дублей: живой running для этой фазы — 409. Мёртвые (RQ убил
    # job по таймауту, а run остался running) закрываем и запускаем заново,
    # иначе кнопка «запустить» навсегда упирается в 409 и выглядит мёртвой.
    existing = (
        db.query(ScanRun)
        .filter(ScanRun.phase == phase, ScanRun.status.in_(["queued", "running"]))
        .all()
    )
    alive: list[ScanRun] = []
    for old in existing:
        reason = scan_runs.stale_reason(db, old)
        if reason is None:
            alive.append(old)
        else:
            scan_runs.mark_stale(db, old, reason)
    if existing:
        db.commit()
    if alive:
        b = alive[0]
        started = b.started_at.strftime("%d.%m %H:%M") if b.started_at else "?"
        raise HTTPException(409, f"Задача {phase} уже выполняется (run {str(b.id)[:8]}, старт {started})")
    cfg = get_media_server_config(db)
    # если настроен реальный сервер (url не пустой и не localhost) — используем его
    if cfg.get("url") and cfg["url"] not in ("http://localhost", "https://localhost"):
        server = ensure_media_server_row(db, cfg)
    else:
        server = ensure_demo_server(db)
    db.commit()
    run = ScanRun(
        id=str(uuid.uuid4()),
        server_id=server.id,
        phase=phase,
        status="running",
        total_items=total,
        processed_items=0,
        started_at=datetime.utcnow(),
    )
    db.add(run)
    # Коммитим ДО enqueue: воркер может стартовать мгновенно и попытаться
    # записать scan_logs, а без коммита строки ScanRun ещё нет -> FK violation
    # и «в задачах пусто». Run должен быть виден воркеру до постановки в очередь.
    db.commit()
    try:
        job_id = enqueue(fn, str(run.id), job_timeout=job_timeout, **(job_kwargs or {}))
    except Exception as e:  # noqa: BLE001
        run.status = "failure"
        run.error = str(e)[:300]
        try:
            db.commit()
        except Exception:
            db.rollback()
        raise
    try:
        run.metadata_extra = dict(run.metadata_extra or {}) | {
            "job_id": job_id,
            # kwargs нужны «Продолжить»/Retry и сторожу: повторить ту же
            # задачу с тем же limit/force, а не угадывать.
            "job_kwargs": dict(job_kwargs or {}),
        }
    except Exception:
        run.metadata_extra = {"job_id": job_id, "job_kwargs": dict(job_kwargs or {})}
    db.add(
        ScanLog(
            id=str(uuid.uuid4()),
            run_id=run.id,
            level="info",
            message=f"Задача '{phase}' поставлена в очередь (job {job_id})",
        )
    )
    db.commit()
    return run


# Фазы, которые имеет смысл «продолжать» кнопкой (бэкфиллы), а не начинать
# заново: сканирование библиотеки и сверка ID — это полный проход, не resume.
RESUMABLE_PHASES = ("clap", "clap_audio", "sonar", "analysis", "lyrics")


def _analysis_timeout() -> int:
    try:
        from app.core.config import get_settings as _gs

        # Пол: старый env ANALYSIS_JOB_TIMEOUT_SEC=600 не должен снова
        # убивать чанк на середине.
        return max(1200, int(_gs().analysis_job_timeout_sec or 1800))
    except Exception:
        return 1800


def _phase_spec(phase: str):
    """(fn, job_timeout, базовые kwargs) для повторного запуска фазы."""
    if phase == "clap":
        return clap_embed, 3600, {"limit": CLAP_TEXT_CHUNK}
    if phase == "clap_audio":
        return clap_embed_audio, 7200, {"limit": CLAP_AUDIO_CHUNK}
    if phase == "sonar":
        from app.workers.tasks import sonar_enroll as _sonar_task

        return _sonar_task, 7200, {"limit": SONAR_CHUNK, "force": False}
    if phase == "analysis":
        return sonic_analysis, _analysis_timeout(), {"force": False, "limit": 0}
    if phase == "lyrics":
        return lyrics_fetch, 3600, {}
    if phase == "library":
        return library_scan, LIBRARY_JOB_TIMEOUT, {"local_import": None}
    if phase == "navidrome_reconcile":
        return navidrome_reconcile, 14400, {}
    if phase == "recanonicalize":
        return recannonicalize_job, 14400, {"dry_run": False}
    if phase == "recanonicalize_plan":
        # 0.5.20: фоновый «Показать план» — read-only, можно отменить/повторить.
        return recannonicalize_job, 3600, {"dry_run": True}
    if phase == "clusters":
        return cluster_build, 3600, {}
    if phase == "collab":
        return collab_build, 900, {}
    if phase == "smart":
        return smart_playlists, 3600, {}
    return None, None, None


def _merge_kwargs(base: dict, saved: dict) -> dict:
    """Базовые kwargs фазы + сохранённые у рана (только известные ключи)."""
    kw = dict(base or {})
    for k in list(kw.keys()):
        if k in (saved or {}):
            kw[k] = saved[k]
    return kw


def _retry_run(run: ScanRun, db: Session) -> ScanRun:
    """Запустить ту же фазу с теми же kwargs, что у завершившегося рана."""
    fn, timeout, base = _phase_spec(run.phase)
    if fn is None:
        raise HTTPException(400, f"фазу {run.phase} нельзя перезапустить из UI")
    kw = _merge_kwargs(base, scan_runs.kwargs_of(run))
    total = 0
    if run.phase in ("sonar", "clap", "clap_audio"):
        # Бэкфиллы считают прогресс от размера библиотеки — задаём знаменатель
        # сразу, чтобы после «Повторить» не висело «N / 0».
        total = db.query(models.Track).count()
    if run.phase == "sonar":
        # 0.5.20.1: «Продолжить»/«Повторить» старого sonar-рана после смены
        # алгоритма отпечатков не должно молча пропустить старые несовместимые
        # отпечатки (обычный enroll их не трогает). Если версия не совпадает —
        # чистим старые отпечатки и ставим актуальную версию.
        try:
            from app.db.models import AppSetting as _AS, AudioFingerprint as _AF
            from app.services import sonar as _sn

            had_old = db.query(_AF.track_id).first() is not None
            vrow = db.get(_AS, "sonar_fingerprint_version")
            fpv = (str(vrow.value.get("v") or "")
                   if (vrow is not None and isinstance(vrow.value, dict)) else "")
            if had_old and fpv != _sn.FINGERPRINT_VERSION:
                if _sn.reset_fingerprints(db):
                    if vrow is None:
                        db.add(_AS(key="sonar_fingerprint_version",
                                   value={"v": _sn.FINGERPRINT_VERSION}))
                    else:
                        vrow.value = {"v": _sn.FINGERPRINT_VERSION}
                    db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    return _start_run(run.phase, fn, db, total=total, job_timeout=timeout,
                      job_kwargs=kw)


@router.post("/library", dependencies=[Depends(require_admin)])
def start_library_scan(local_import: bool | None = None, db: Session = Depends(get_db)):
    """Полный скан библиотеки.

    0.5.20: ``local_import`` по умолчанию None = авто: при активном Navidrome
    локальный импорт с диска выключен (disk:-дубли не создаются, /music
    остаётся для аудио-анализа). ``?local_import=true`` — старое поведение.
    """
    cfg = get_media_server_config(db)
    is_real = bool(cfg.get("url") and cfg["url"] not in ("http://localhost", "https://localhost"))
    # демо сидим только если реального сервера нет и база пуста
    if not is_real and db.query(models.Track).count() == 0:
        server = ensure_demo_server(db)
        db.commit()
        seed_demo_library(str(server.id))

    run = _start_run("library", library_scan, db, job_timeout=LIBRARY_JOB_TIMEOUT,
                     job_kwargs={"local_import": local_import})
    return {"queued": True, "run_id": str(run.id)}


@router.post("/reconcile", dependencies=[Depends(require_admin)])
def start_reconcile(db: Session = Depends(get_db)):
    """Сверка базы треков с текущим снимком Navidrome."""
    total = db.query(models.Track).count()
    run = _start_run(
        "navidrome_reconcile",
        navidrome_reconcile,
        db,
        total=total,
        # A full 150k-track snapshot plus ~67k merges needs more than one hour.
        job_timeout=14400,
    )
    return {"queued": True, "run_id": str(run.id)}


@router.post("/analysis", dependencies=[Depends(require_admin)])
def start_analysis(force: bool = False, limit: int = 0, db: Session = Depends(get_db)):
    """Реальный sonic-анализ. force=1 — пересчитать всё, limit=N — взять N треков."""
    total = db.query(models.Track).count()
    run = _start_run("analysis", sonic_analysis, db, total=total,
                     job_kwargs={"force": force, "limit": limit},
                     job_timeout=_analysis_timeout())
    return {"queued": True, "run_id": str(run.id)}


@router.post("/lyrics", dependencies=[Depends(require_admin)])
def start_lyrics(db: Session = Depends(get_db)):
    total = db.query(models.Track).count()
    run = _start_run("lyrics", lyrics_fetch, db, total=total, job_timeout=3600)
    return {"queued": True, "run_id": str(run.id)}


@router.post("/clusters", dependencies=[Depends(require_admin)])
def start_clusters(db: Session = Depends(get_db)):
    run = _start_run("clusters", cluster_build, db, job_timeout=3600)
    return {"queued": True, "run_id": str(run.id)}


@router.post("/collab", dependencies=[Depends(require_admin)])
def start_collab(db: Session = Depends(get_db)):
    run = _start_run("collab", collab_build, db, job_timeout=900)
    return {"queued": True, "run_id": str(run.id)}


@router.post("/smart", dependencies=[Depends(require_admin)])
def start_smart(db: Session = Depends(get_db)):
    """Умные автоплейлисты для каждого пользователя (открытия/забытые/ночь/спорт)."""
    from app.db.models import MediaUser

    total = db.query(MediaUser).count()
    run = _start_run("smart", smart_playlists, db, total=max(1, total) * 4, job_timeout=3600)
    return {"queued": True, "run_id": str(run.id)}


@router.post("/clap", dependencies=[Depends(require_admin)])
def start_clap(limit: int = 0, db: Session = Depends(get_db)):
    """CLAP-текст пачками: limit=0 -> CLAP_TEXT_CHUNK, остальное — автопродолжение."""
    chunk = int(limit or 0) or CLAP_TEXT_CHUNK
    total = db.query(models.Track).count()
    run = _start_run("clap", clap_embed, db, total=total, job_timeout=3600,
                     job_kwargs={"limit": chunk})
    return {"queued": True, "run_id": str(run.id), "limit": chunk}


@router.post("/clap-audio", dependencies=[Depends(require_admin)])
def start_clap_audio(limit: int = 0, db: Session = Depends(get_db)):
    """Аудио-CLAP пачками (opt-in CLAP_AUDIO_ENABLED). Без флага — тихо skip."""
    chunk = int(limit or 0) or CLAP_AUDIO_CHUNK
    total = db.query(models.Track).count()
    run = _start_run("clap_audio", clap_embed_audio, db, total=total,
                     job_timeout=7200, job_kwargs={"limit": chunk})
    return {"queued": True, "run_id": str(run.id), "limit": chunk}


@router.post("/resume", dependencies=[Depends(require_admin)])
def resume_run(db: Session = Depends(get_db)):
    """«Продолжить»: поднять с места остановки ту задачу, что реально встала.

    Раньше кнопка всегда запускала Sonic-анализ, даже если пользователь
    смотрел на застрявший CLAP/Сонар. Теперь:
      1) если что-то живое — возвращаем его (дубль не плодим);
      2) мёртвые run'ы закрываем;
      3) продолжаем последнюю прерванную задачу из RESUMABLE (48 ч);
      4) если продолжать нечего — обычный Sonic.
    """
    active = (
        db.query(ScanRun)
        .filter(ScanRun.status.in_(["queued", "running"]))
        .order_by(ScanRun.started_at.desc())
        .all()
    )
    for r in active:
        if scan_runs.stale_reason(db, r) is None:
            return {"queued": False, "alive": True, "run_id": str(r.id), "phase": r.phase}
    n = scan_runs.recover_stale(db)
    if n:
        db.commit()
    cutoff = datetime.utcnow() - timedelta(hours=48)
    row = (
        db.query(ScanRun)
        .filter(
            ScanRun.status == "failure",
            ScanRun.phase.in_(RESUMABLE_PHASES),
            ScanRun.started_at >= cutoff,
        )
        .order_by(ScanRun.started_at.desc())
        .first()
    )
    if row is not None:
        run = _retry_run(row, db)
        return {"queued": True, "resumed_from": str(row.id),
                "run_id": str(run.id), "phase": run.phase}
    total = db.query(models.Track).count()
    run = _start_run("analysis", sonic_analysis, db, total=total,
                     job_kwargs={"force": False, "limit": 0},
                     job_timeout=_analysis_timeout())
    return {"queued": True, "run_id": str(run.id), "phase": "analysis"}


@router.post("/runs/{run_id}/retry", dependencies=[Depends(require_admin)])
def retry_run(run_id: str, db: Session = Depends(get_db)):
    """Перезапустить конкретную задачу с её же kwargs (limit/force)."""
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(400, "invalid run_id")
    r = db.get(ScanRun, run_id)
    if not r:
        raise HTTPException(404, "not found")
    run = _retry_run(r, db)
    return {"queued": True, "run_id": str(run.id), "phase": run.phase,
            "retried_from": str(r.id)}


@router.get("/runs")
def list_runs(db: Session = Depends(get_db)):
    # Берём с запасом, чтобы длинная цепочка пачек (86k/200 ≈ 430 строк)
    # целиком свернулась в одну запись истории с реальным стартом.
    rows = db.query(ScanRun).order_by(ScanRun.started_at.desc()).limit(1000).all()
    return {"runs": _group_runs(rows)}


@router.get("/runs/current")
def current_run(db: Session = Depends(get_db)):
    r = (
        db.query(ScanRun)
        .filter(ScanRun.status.in_(["queued", "running"]))
        .order_by(ScanRun.started_at.desc())
        .first()
    )
    return {"current": _run_to_dict(r) if r else None}


@router.get("/runs/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db)):
    """Статус одной задачи (для опроса фонового перелива дублей)."""
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(400, "invalid run_id")
    r = db.get(ScanRun, run_id)
    if not r:
        raise HTTPException(404, "not found")
    return {"run": _run_to_dict(r)}


@router.post("/runs/{run_id}/cancel", dependencies=[Depends(require_admin)])
def cancel_run(run_id: str, db: Session = Depends(get_db)):
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(400, "invalid run_id")
    r = db.get(ScanRun, run_id)
    if not r:
        raise HTTPException(404, "not found")
    if r.status in ("success", "failure", "partial"):
        return {"ok": False, "error": "already finished"}
    job_id = None
    try:
        job_id = (r.metadata_extra or {}).get("job_id")
    except Exception:
        job_id = None
    # Пробуем снять RQ-job с очереди (если ещё ждёт). Если уже выполняется —
    # воркер увидит статус failure и остановится сам (кооперативная отмена).
    rq_res: dict = {"ok": False}
    try:
        from app.services.queue import cancel_job

        rq_res = cancel_job(job_id)
    except Exception as e:  # noqa: BLE001
        rq_res = {"ok": False, "error": str(e)}
    r.status = "failure"
    r.finished_at = datetime.utcnow()
    r.error = "Отменено пользователем"
    db.add(
        ScanLog(
            id=str(uuid.uuid4()),
            run_id=r.id,
            level="warn",
            message="Задача отменена пользователем",
        )
    )
    db.commit()
    return {"ok": True, "rq": rq_res}


@router.get("/runs/{run_id}/logs")
def run_logs(run_id: str, chain: bool = False, db: Session = Depends(get_db)):
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(400, "invalid run_id")
    ids = _chain_run_ids(db, run_id) if chain else [run_id]
    rows = (
        db.query(ScanLog)
        .filter(ScanLog.run_id.in_(ids))
        .order_by(ScanLog.created_at.asc())
        .limit(5000)
        .all()
    )
    return {
        "logs": [
            {
                "id": str(l.id),
                "level": l.level,
                "message": l.message,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in rows
        ]
    }


@router.get("/runs/{run_id}/logs/stream")
async def run_logs_stream(run_id: str, request: Request):
    """Server-Sent Events: пушим новые логи в реалтайме."""
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(400, "invalid run_id")

    async def gen():
        from app.db.database import session_scope

        last_id: str | None = None
        # initial snapshot
        with session_scope() as db2:
            rows = (
                db2.query(ScanLog)
                .filter(ScanLog.run_id == run_id)
                .order_by(ScanLog.created_at.asc())
                .limit(500)
                .all()
            )
            snapshot = [(str(l.id), l.level, l.message, l.created_at) for l in rows]
        for lid, level, message, created_at in snapshot:
            yield f"data: {json.dumps({'id': lid, 'level': level, 'message': message, 'created_at': created_at.isoformat() if created_at else None}, ensure_ascii=False)}\n\n"
        last_id = snapshot[-1][0] if snapshot else None

        while True:
            await asyncio.sleep(0.6)
            # Клиент мог давно отвалиться (закрытая вкладка, ECONNRESET у прокси):
            # без проверки стрим крутится до конца рана вхолостую.
            try:
                if await request.is_disconnected():
                    break
            except Exception:
                break
            with session_scope() as db2:
                q = db2.query(ScanLog).filter(ScanLog.run_id == run_id)
                if last_id is not None:
                    q = q.filter(ScanLog.id > last_id)
                new_rows = q.order_by(ScanLog.created_at.asc()).limit(100).all()
                batch = [(str(l.id), l.level, l.message, l.created_at) for l in new_rows]
                run_row = db2.get(ScanRun, run_id)
                run_status = run_row.status if run_row else None
            for lid, level, message, created_at in batch:
                yield f"data: {json.dumps({'id': lid, 'level': level, 'message': message, 'created_at': created_at.isoformat() if created_at else None}, ensure_ascii=False)}\n\n"
                last_id = lid
            if run_status in ("success", "failure", "partial"):
                yield f"event: done\ndata: {{\"status\":\"{run_status}\"}}\n\n"
                break

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.delete("/runs", dependencies=[Depends(require_admin)])
def purge_runs(keep_last: int = 20, db: Session = Depends(get_db)):
    """Очистить историю задач и логи: удаляет завершённые runs + их логи, оставляет keep_last последних."""
    keep_last = max(0, min(200, int(keep_last or 20)))
    rows = db.query(ScanRun).order_by(ScanRun.started_at.desc()).all()
    doomed = [r for r in rows if r.status in ("success", "failure", "partial")][keep_last:]
    n_runs = n_logs = 0
    for r in doomed:
        n_logs += db.query(ScanLog).filter(ScanLog.run_id == r.id).delete()
        db.delete(r)
        n_runs += 1
    db.commit()
    return {"ok": True, "deleted_runs": n_runs, "deleted_logs": n_logs, "kept": len(rows) - n_runs}
