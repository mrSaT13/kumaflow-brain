"""Жизненный цикл ScanRun: детект мёртвых job'ов и автопродолжение пачек.

RQ убивает job по ``job_timeout`` жёстко: ``except`` внутри задачи не
выполняется, ``_finish_run`` не вызывается, и строка ScanRun навсегда
остаётся ``running``. Дальше ``_start_run`` отдаёт 409 «уже выполняется»,
кнопка запуска выглядит мёртвой, а «Продолжить» не продолжает ничего.

Здесь два инструмента:
  * :func:`stale_reason` — job за run'ом ещё жив? Если RQ-job исчез/упал,
    run мёртв сразу; если RQ недоступен — смотрим на свежесть ScanLog;
  * :func:`chain_run` — поставить следующую пачку того же бэкфилла
    (CLAP/Сонар), чтобы 86k треков не зависели от одного джоба.

Модуль не импортирует ``app.workers.tasks`` (иначе цикл): функцию задачи
и её kwargs передаёт вызывающий.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from app.core.logging import get_logger
from app.db.database import session_scope
from app.db.models import ScanLog, ScanRun

logger = get_logger("scan_runs")

# Через сколько минут без свежего ScanLog run считается мёртвым (если нельзя
# спросить RQ). CLAP-текст пишет лог каждые 100 треков, аудио/Сонар — каждые
# 10, так что 45 минут молчания — это точно зависание, а не медленный трек.
STALE_RUN_MIN = 45

# RQ-статусы, при которых job ещё может дать прогресс.
_ALIVE_STATUSES = {"queued", "started", "deferred", "scheduled"}

_STALE_ERROR = "Прервано: job завершился/умер, не отметив run"


def _job_id(run: ScanRun) -> str | None:
    try:
        jid = (run.metadata_extra or {}).get("job_id")
    except Exception:
        jid = None
    jid = str(jid) if jid else None
    return jid or None


def job_alive(job_id: str | None) -> bool | None:
    """True — job в очереди/работает, False — его больше нет, None — не знаем.

    ``None`` (Redis недоступен, in-process executor) — сигнал перейти на
    проверку по времени, а не хоронить задачу вслепую.
    """
    if not job_id:
        return None
    # In-process executor: id синтетический, RQ о нём не знает.
    if str(job_id).startswith("bg-"):
        return None
    try:
        from rq.job import Job as _RQJob

        from app.services.queue import get_redis

        job = _RQJob.fetch(str(job_id), connection=get_redis())
        status = job.get_status(refresh=True)
        # RQ 2.x возвращает JobStatus enum: str(JobStatus.STARTED) —
        # "JobStatus.STARTED", а не "started". Берём .value, иначе любой
        # живой job выглядит мёртвым и watchdog убивает running-run.
        raw = getattr(status, "value", status)
        return str(raw).lower() in _ALIVE_STATUSES
    except Exception as e:  # noqa: BLE001
        name = type(e).__name__
        # Именно «job исчез из Redis» = он давно завершён/удалён по TTL.
        # Redis down/таймаут — не повод закрывать run, отдаём None.
        if "NoSuchJob" in name:
            return False
        return None


def _naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    try:
        return dt.replace(tzinfo=None)
    except Exception:
        return dt


def stale_reason(db, run: ScanRun, now: datetime | None = None,
                 stale_min: int = STALE_RUN_MIN) -> str | None:
    """Причина считать run мёртвым или None, если он ещё может работать."""
    if run is None or run.status in ("success", "failure", "partial"):
        return None
    now = _naive(now) or datetime.utcnow()
    alive = job_alive(_job_id(run))
    # Запуск без job_id возможен в микроокно между коммитом run и enqueue.
    started = _naive(run.started_at)
    if started is not None and now - started < timedelta(minutes=5):
        return None
    # Важно: RQ может показывать job как «started» бесконечно (зависший
    # токенизатор/сетевой вызов), при этом except внутри задачи не сработает.
    # Поэтому свежесть логов проверяем ДОВЕРХ статуса RQ.
    anchor = None
    try:
        row = (
            db.query(ScanLog.created_at)
            .filter(ScanLog.run_id == run.id)
            .order_by(ScanLog.created_at.desc())
            .first()
        )
        if row is not None:
            anchor = _naive(row[0])
    except Exception:
        anchor = None
    anchor = anchor or started
    if anchor is not None:
        if now - anchor >= timedelta(minutes=stale_min):
            # Молодой run (старт <3ч) не трогаем даже без свежих логов:
            # медленная пачка может молчать дольше порога, а дубль =
            # двойная работа по тем же трекам. Так же делает сторож анализа.
            if started is None or now - started >= timedelta(hours=3):
                return f"нет прогресса больше {stale_min} мин (job убит по таймауту?)"
    if alive is True:
        return None
    if alive is False:
        return "RQ-job не найден или уже завершился, а run остался в статусе running"
    return None


def mark_stale(db, run: ScanRun, reason: str) -> None:
    """Пометить run проваленным, чтобы фаза снова запускалась. Без commit."""
    if run.status in ("success", "failure", "partial"):
        return
    run.status = "failure"
    run.finished_at = datetime.utcnow()
    run.error = f"{_STALE_ERROR}: {reason} — запустите задачу заново"
    try:
        db.add(
            ScanLog(
                id=str(uuid.uuid4()),
                run_id=run.id,
                level="warn",
                message=f"Помечена проваленной: {reason}",
            )
        )
    except Exception:
        pass


def recover_stale(db, *, phase: str | None = None,
                  exclude: tuple[str, ...] = (),
                  now: datetime | None = None) -> int:
    """Закрыть все мёртвые queued/running раны. Возвращает их количество."""
    try:
        q = db.query(ScanRun).filter(ScanRun.status.in_(("queued", "running")))
        if phase:
            q = q.filter(ScanRun.phase == phase)
        if exclude:
            q = q.filter(~ScanRun.phase.in_(list(exclude)))
        rows = q.all()
    except Exception as e:  # noqa: BLE001
        logger.warning("recover_stale query failed: {}", e)
        return 0
    n = 0
    for r in rows:
        reason = stale_reason(db, r, now=now)
        if reason:
            mark_stale(db, r, reason)
            n += 1
    return n


def kwargs_of(run: ScanRun) -> dict[str, Any]:
    """Сохранённые kwargs запуска (чтобы retry делал то же самое)."""
    try:
        kw = (run.metadata_extra or {}).get("job_kwargs")
        return dict(kw) if isinstance(kw, dict) else {}
    except Exception:
        return {}


def _log(run_id: str, level: str, message: str) -> None:
    try:
        with session_scope() as db:
            db.add(ScanLog(id=str(uuid.uuid4()), run_id=run_id,
                           level=level, message=message))
    except Exception:
        logger.info("scan log ({}): {}", level, message)


def chain_run(run_id: str, phase: str, fn: Callable[..., Any], *,
              job_timeout: int, kwargs: dict | None = None,
              remaining: int = 0, total: int = 0, note: str = "") -> str | None:
    """Поставить следующую пачку той же задачи. Возвращает id нового run.

    Один RQ-job = одна пачка: даже если job убьют по таймауту, уже
    обработанное сохранено (commit каждые N треков), а следующая пачка
    стартует сама. Защита от дублей: если по фазе уже есть живой run
    (например, сторож успел перезапустить), вторую пачку не ставим.

    `total` — знаменатель прогресса. Для пачек-бэкфиллов (sonar/clap/
    clap_audio) он известен заранее (размер библиотеки), поэтому новый run
    сразу получает осмысленный total, а не 0: иначе в истории прогресс
    выглядел как «70497 / 0», пока воркер не подхватит пачку.
    """
    if not run_id:
        return None
    kw = dict(kwargs or {})
    new_id = str(uuid.uuid4())
    try:
        from app.services.queue import enqueue as _enqueue

        with session_scope() as db:
            cur = db.get(ScanRun, run_id)
            if cur is None or cur.server_id is None:
                return None
            if total <= 0 and phase in ("sonar", "clap", "clap_audio"):
                try:
                    from app.db.models import Track

                    total = int(db.query(Track).count())
                except Exception:  # noqa: BLE001 — прогресс не должен ломать цепочку
                    total = 0
            busy = (
                db.query(ScanRun)
                .filter(
                    ScanRun.phase == phase,
                    ScanRun.status.in_(("queued", "running")),
                    ScanRun.id != str(run_id),
                )
                .first()
            )
            if busy is not None:
                logger.info("scan chain {}: живой run {} уже есть, не дублирую",
                            phase, str(busy.id)[:8])
                return None
            db.add(
                ScanRun(
                    id=new_id,
                    server_id=cur.server_id,
                    phase=phase,
                    status="running",
                    total_items=max(0, int(total)),
                    processed_items=0,
                    started_at=datetime.utcnow(),
                    metadata_extra={
                        "job_kwargs": kw,
                        "chained_from": str(run_id),
                    },
                )
            )
            db.flush()
            if remaining > 0:
                msg = f"{note} Осталось {remaining}, продолжаю следующей пачкой"
            else:
                msg = f"{note} Продолжаю следующей пачкой"
            db.add(ScanLog(id=str(uuid.uuid4()), run_id=new_id,
                           level="info", message=msg))
        job = _enqueue(fn, new_id, job_timeout=job_timeout, **kw)
        with session_scope() as db:
            nr = db.get(ScanRun, new_id)
            if nr is not None:
                nr.metadata_extra = dict(nr.metadata_extra or {}) | {"job_id": str(job)}
        _log(run_id, "info", f"Следующая пачка: run {new_id[:8]} (job {job})")
        return new_id
    except Exception as e:  # noqa: BLE001
        logger.warning("scan chain {} failed: {}", phase, e)
        _log(run_id, "warn", f"Автопродолжение не встало: {e}")
        return None
