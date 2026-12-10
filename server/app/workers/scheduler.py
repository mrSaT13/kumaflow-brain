#!/usr/bin/env python
"""Отдельный планировщик крона (вместо BackgroundScheduler внутри воркера).

Почему отдельно:
- раньше scheduler жил внутри rq_worker: при --scale >1 задачи дублировались,
  тик раз в 10 мин неточный, librosa блокировала и крон, и очередь.
- теперь: один контейнер `scheduler` тикает каждую минуту, кладёт задачи
  в очереди light/audio/clap через Redis + acquire_lock (без дублей).

Запуск: python -m app.workers.scheduler
"""
from __future__ import annotations

import time

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger

logger = get_logger("scheduler")


def _tick_once() -> None:
    from datetime import datetime, timezone

    from apscheduler.triggers.cron import CronTrigger

    from app.core.time import server_tz as _server_tz
    from app.core.time import utcnow as _utcnow
    from app.db.database import session_scope
    from app.db.models import CronJob, ScanRun
    from app.services.cron_jobs import is_valid_cron
    from app.services.queue import enqueue, enqueue_clap, enqueue_light

    import uuid as _uuid

    from app.services.media_server import resolve_active_server as _ras

    now = _utcnow()
    # Крон живёт по «домашнему» времени (APP_TIMEZONE): naive-стенка local,
    # чтобы daily 0 3 * * * стрелял в 3 ночи по дому, а не по UTC.
    # В БД по-прежнему пишем naive UTC (совместимость колонок).
    now_local = now.replace(tzinfo=timezone.utc).astimezone(_server_tz()).replace(tzinfo=None)
    with session_scope() as db:
        jobs = db.query(CronJob).filter(CronJob.enabled.is_(True)).all()
        # Раньше тик молчал, а крон «не работал»: непонятно было, пустая таблица
        # или просто не наступило время. Теперь видно и то, и другое.
        logger.info("cron tick: {} задач(и) активно", len(jobs))
        # Ограничитель «догоняющих» запусков. У задачи, которая ещё ни разу не
        # выполнялась (last_run_at пуст — свежая база), условие расписания не
        # проверяется вовсе, то есть запускается она сразу. Раньше так стартовали
        # ВСЕ задачи одним тиком: на пустой базе это полный проход по библиотеке
        # плюс эмбеддинги разом. Теперь не больше MAX_PER_TICK за тик, остальные
        # подхватываются следующими тиками (минута) — и это видно в UI.
        MAX_PER_TICK = 2
        started = 0
        # Сначала дешёвые catch-up-задачи, потом остальные по расписанию.
        for j in sorted(jobs, key=lambda x: (x.last_run_at is not None, x.kind)):
            never_run = j.last_run_at is None
            if started >= MAX_PER_TICK:
                if never_run:
                    logger.info("cron {}: ждёт очереди (лимит {} запусков за тик)", j.kind, MAX_PER_TICK)
                continue
            try:
                if not is_valid_cron(j.cron_expr):
                    # Раньше битое выражение попадало в except ниже и задача
                    # считалась «пора запускать» на КАЖДОМ тике — то есть раз в
                    # минуту. Теперь такую задачу пропускаем и пишем в лог.
                    logger.warning("cron {}: некорректное выражение {!r} — задача пропущена",
                                   j.kind, j.cron_expr)
                    continue
                if not never_run:
                    trig = CronTrigger.from_crontab(j.cron_expr)
                    last_local = j.last_run_at.replace(tzinfo=timezone.utc) \
                        .astimezone(_server_tz()).replace(tzinfo=None)
                    nxt = trig.get_next_fire_time(None, last_local)
                    if nxt and nxt.replace(tzinfo=None) > now_local:
                        continue
                else:
                    logger.info("cron {}: ни разу не запускалась — догоняющий запуск", j.kind)
            except Exception as e:
                logger.warning("cron {}: не удалось вычислить время следующего запуска: {}",
                               j.kind, e)
                continue
            kind = j.kind
            try:
                if kind == "daily":
                    from app.workers import tasks as _t

                    enqueue_light(_t.daily_per_user, job_timeout=3600)
                elif kind == "smart":
                    from app.workers import tasks as _t

                    enqueue_light(_t.smart_playlists, job_timeout=3600)
                elif kind == "snapshots":
                    from app.workers import tasks as _t

                    enqueue_light(_t.taste_snapshots, job_timeout=1800)
                elif kind == "weekly":
                    from app.workers import tasks as _t

                    enqueue_light(_t.weekly_discovery_all, job_timeout=3600)
                elif kind == "refresh_tastes":
                    try:
                        _srv = _ras(db)
                        db.commit()
                        _run = ScanRun(
                            id=str(_uuid.uuid4()),
                            server_id=_srv.id,
                            phase="taste_refresh",
                            status="running",
                            total_items=0,
                            processed_items=0,
                            started_at=now,
                        )
                        db.add(_run)
                        db.flush()
                        from app.workers import tasks as _t

                        enqueue_light(_t.refresh_tastes, str(_run.id), job_timeout=3600)
                    except Exception:
                        from app.workers import tasks as _t

                        enqueue_light(_t.refresh_tastes, job_timeout=3600)
                elif kind == "clap":
                    from app.workers import tasks as _t

                    # Тумблер CLAP в вебе: выключен — не дёргаем воркер заново.
                    # Раньше крон всё равно ставил джобу, и та молча отписывалась
                    # «skipped», хотя очередь clap продолжала расходовать ресурсы.
                    try:
                        from app.services.automation import clap_enabled as _clap_flag

                        if not _clap_flag():
                            logger.info("cron clap: выключен тумблером в настройках — пропускаю")
                            j.last_run_at = now
                            j.last_status = "ok"
                            j.last_error = "выключен тумблером CLAP"
                            continue
                    except Exception:
                        pass
                    enqueue_clap(_t.clap_embed, str(j.id), job_timeout=3600)
                elif kind == "covers_gc":
                    try:
                        from app.services.covers import clear_expired as _gc

                        _gc()
                    except Exception:
                        pass
                elif kind == "generated_gc":
                    try:
                        from app.services.playlist_retention import (AI_GENERATED_KEEP,
                                                                     prune_old_ai_generated)

                        prune_old_ai_generated(db, keep=AI_GENERATED_KEEP)
                    except Exception:
                        pass
                elif kind == "auto_tune":
                    from app.workers import tasks as _t

                    enqueue_light(_t.auto_tune, job_timeout=1800)
                elif kind == "skip_model":
                    # Скип-предиктор обучается по расписанию: ждать, пока
                    # наберётся 5000 размеченных событий и кто-то позовёт
                    # волну, смысла нет — модель должна появиться сама.
                    # Задача тяжёлая (20k событий + профили), поэтому в
                    # очередь, а не inline в тик.
                    from app.workers import tasks as _t

                    enqueue_light(_t.skip_model_train, job_timeout=1800)
                elif kind == "check_updates":
                    # Дешёвый (один GET к GitHub) — inline, как covers_gc:
                    # очередь ради этого не дёргаем, ошибки глотает сам сервис.
                    try:
                        from app.services import updates as _up

                        _up.check_and_notify(db)
                    except Exception:
                        pass
                elif kind == "bridge_enrich":
                    # Мост — внешние API с лимитом 1 req/s, поэтому в очередь
                    # и пачками. Внутри задачи проверяется enabled/url.
                    from app.services.bridge import bridge_enrich_job

                    enqueue_light(bridge_enrich_job, limit=25, job_timeout=1800)
                elif kind == "query_aliases":
                    # Самообучение «спасателя запроса»: мозг сам разбирает
                    # промахи («Эминем» → «Eminem») и учится на поведении юзера.
                    # Дёшево: имена библиотеки кэшированы, окно поведения узкое.
                    # ИИ-добавка: слова, которые и так не разобрались, модель
                    # предлагает варианты — юзер решит в веб-морде.
                    try:
                        from app.services import query_learning as _ql

                        _ql.auto_learn(db)
                        _ql.learn_from_behavior(db)
                        _ql.ask_ai(db, limit=10)
                    except Exception:
                        pass
                elif kind == "query_clap":
                    # Фон: CLAP+LLM комитет разбирает промахи пакетом и кладёт
                    # доказательства в ai_suggestions. Онлайн-резолвер не зовём.
                    from app.workers import tasks as _t

                    enqueue_light(_t.query_clap_job, limit=12, train=True,
                                  job_timeout=1800)
                elif kind == "year_summary":
                    # За неделю до Нового года — черновик, в первые дни января —
                    # финал за завершившийся год. Остальные дни — no-op.
                    from app.core.time import utcnow as _utcnow
                    from app.workers import tasks as _t

                    _n = _utcnow()
                    _draft = _n.month == 12 and _n.day >= 24
                    _final = _n.month == 1 and _n.day <= 5
                    if _draft or _final:
                        enqueue_light(
                            _t.year_summary_job,
                            year=_n.year if _draft else _n.year - 1,
                            draft=_draft,
                            job_timeout=1800,
                        )
                    else:
                        logger.info("cron year_summary: не сезон ({}/{}) — пропуск",
                                    _n.month, _n.day)
                else:
                    continue
                # Статусы видны в UI: без них «крон не работает» и «крон упал» выглядели одинаково.
                j.last_run_at = now
                j.last_started_at = now
                j.last_finished_at = now
                j.last_status = "ok"
                j.last_error = None
                j.run_count = (j.run_count or 0) + 1
                _next = None
                try:
                    _t2 = CronTrigger.from_crontab(j.cron_expr)
                    _f = _t2.get_next_fire_time(None, now_local)
                    if _f:
                        _next = _f.replace(tzinfo=None)
                except Exception:
                    pass
                j.next_run_at = _next
                started += 1
                logger.info("cron {} enqueued (следующий запуск: {})", kind, j.next_run_at)
            except Exception as e:
                j.last_status = "error"
                j.last_error = str(e)[:500]
                j.fail_count = (j.fail_count or 0) + 1
                logger.warning("cron {} failed: {}", kind, e)
        db.commit()
        # Сторож sonic-анализа: RQ убивает job по job_timeout жёстко (work horse),
        # except внутри задачи не выполняется и автопродолжение не встаёт —
        # цепочка молча умирает («всё встало»). Детектим зависший running-run
        # по отсутствию прогресса в ScanLog >45 мин и перезапускаем остаток.
        try:
            _watchdog_analysis(db, now)
            db.commit()
        except Exception as e:
            logger.warning("analysis watchdog failed: {}", e)
            try:
                db.rollback()
            except Exception:
                pass
        # Бэкфиллы пачками (CLAP/Сонар): умершую пачку ставим заново, чтобы
        # 86k треков обрабатывались без «нажми кнопку ещё раз».
        try:
            _watchdog_backfills(db, now)
        except Exception as e:
            logger.warning("backfill watchdog failed: {}", e)
            try:
                db.rollback()
            except Exception:
                pass
        try:
            _watchdog_orphans(db, now)
        except Exception as e:
            logger.warning("orphan watchdog failed: {}", e)
            try:
                db.rollback()
            except Exception:
                pass
        _write_heartbeat(None)


def _write_heartbeat(error: str | None) -> None:
    """Отметка «scheduler жив». Её читает GET /api/cron/health.

    Пишется КАЖДЫЙ тик даже при ошибке — иначе по «молчанию» нельзя отличить
    «упал» от «тик был, но все задачи пропущены».
    """
    from app.core.time import utcnow
    from app.db.database import session_scope
    from app.db.models import AppSetting
    from app.services.cron_jobs import HEARTBEAT_KEY

    try:
        with session_scope() as db:
            row = db.get(AppSetting, HEARTBEAT_KEY)
            val = dict(row.value) if row and isinstance(row.value, dict) else {}
            val["last_tick_at"] = utcnow().isoformat()
            val["last_tick_error"] = error
            if row is None:
                db.add(AppSetting(key=HEARTBEAT_KEY, value=val))
            else:
                row.value = val
    except Exception as e:
        logger.warning("не удалось записать heartbeat крона: {}", e)


STALE_ANALYSIS_MIN = 45


def _watchdog_analysis(db, now) -> None:
    """Перезапуск sonic-анализа, умершего без автопродолжения.

    Условия: есть run phase=analysis status=running, а свежих ScanLog
    (прогресс пишется каждые 25 треков) нет дольше STALE_ANALYSIS_MIN.
    Остаток задача пересчитает сама из БД — просто ставим новый чанк.
    """
    from datetime import timedelta

    from app.db.models import ScanLog, ScanRun, Track, TrackFeatures

    running = (
        db.query(ScanRun)
        .filter(ScanRun.phase == "analysis", ScanRun.status == "running")
        .order_by(ScanRun.started_at.desc())
        .all()
    )
    if not running:
        return
    # свежий run (стартовал меньше порога назад) — даём работать
    latest = running[0]
    try:
        last_log = (
            db.query(ScanLog)
            .filter(ScanLog.run_id == latest.id)
            .order_by(ScanLog.created_at.desc())
            .first()
        )
    except Exception:
        last_log = None
    anchor = None
    if last_log is not None and last_log.created_at:
        anchor = last_log.created_at
    elif latest.started_at:
        anchor = latest.started_at
    if anchor is not None and now - anchor < timedelta(minutes=STALE_ANALYSIS_MIN):
        return
    # Двойная защита от ложного срабатывания: молодой run (старт <3ч назад)
    # не трогаем даже без свежих логов — пачка медленных треков может молчать
    # дольше порога, а дубль чанка = двойная работа по тем же трекам.
    if latest.started_at is not None and now - latest.started_at < timedelta(hours=3):
        return
    remaining = (
        db.query(Track)
        .outerjoin(TrackFeatures, TrackFeatures.track_id == Track.id)
        .filter(TrackFeatures.track_id.is_(None))
        .count()
    )
    if remaining <= 0:
        for r in running:
            r.status = "success"
            r.finished_at = now
        logger.info("analysis watchdog: остатка нет, закрыл {} зависших run", len(running))
        return
    import uuid as _uuid

    from app.db.models import ScanLog as _SL

    from app.workers import tasks as _t

    for r in running:
        r.status = "failure"
        r.finished_at = now
        r.error = "Сторож: нет прогресса >45 мин (RQ убил job по таймауту) — остаток перезапущен"
    new_id = str(_uuid.uuid4())
    db.add(ScanRun(id=new_id, server_id=latest.server_id, phase="analysis",
                   status="running", total_items=remaining, processed_items=0,
                   started_at=now))
    try:
        db.flush()
    except Exception as e:
        logger.warning("analysis watchdog: не удалось создать run, пропускаю тик: {}", e)
        try:
            db.rollback()
        except Exception:
            pass
        return
    try:
        # Лог сторожа — необязателен: если run_id к моменту вставки уже исчез
        # (перезапуск/purge/гонка), FK IntegrityError глушим — run уже создан,
        # транзакцию не ломаем, пишем в stdout.
        with db.begin_nested():
            db.add(_SL(id=str(_uuid.uuid4()), run_id=new_id, level="info",
                       message=f"Сторож перезапустил анализ: осталось {remaining} (прошлый run {str(latest.id)[:8]})"))
            db.flush()
    except Exception as e:
        try:
            from sqlalchemy.exc import IntegrityError as _IE

            if isinstance(e, _IE):
                logger.warning("analysis watchdog: лог пропущен (run {} уже нет), остаток {} перезапущен",
                               str(new_id)[:8], remaining)
            else:
                logger.warning("analysis watchdog: лог не записан: {}", e)
        except Exception:
            pass
    try:
        from app.core.config import get_settings as _gs

        _jt = int(_gs().analysis_job_timeout_sec or 600)
    except Exception:
        _jt = 600
    from app.services.queue import enqueue as _enqueue

    _enqueue(_t.sonic_analysis, new_id, job_timeout=_jt)
    logger.info("analysis watchdog: перезапустил остаток {} (прошлый {})", remaining, str(latest.id)[:8])


def _phase_kwargs(base: dict, saved: dict) -> dict:
    """Базовые kwargs + сохранённые у рана (только известные ключи)."""
    kw = dict(base or {})
    for k in list(kw.keys()):
        if k in (saved or {}):
            kw[k] = saved[k]
    return kw


def _watchdog_backfills(db, now) -> None:
    """Умершую пачку CLAP/CLAP-audio/Сонара перезапускаем сами.

    RQ убивает job по job_timeout жёстко (без except) — пачка обрывается,
    run остаётся running, и scan_runs.chain_run уже не встанет. Здесь
    ставим следующую пачку с теми же limit/force, что были у рана.
    """
    from app.db.models import ScanRun
    from app.services import scan_runs as _sr
    from app.workers import tasks as _t

    specs = {
        "clap": (_t.clap_embed, 3600, {"limit": _t.CLAP_TEXT_CHUNK}),
        "clap_audio": (_t.clap_embed_audio, 7200, {"limit": _t.CLAP_AUDIO_CHUNK}),
        "sonar": (_t.sonar_enroll, 7200, {"limit": _t.SONAR_CHUNK, "force": False}),
    }
    rows = (
        db.query(ScanRun)
        .filter(ScanRun.phase.in_(list(specs.keys())), ScanRun.status == "running")
        .order_by(ScanRun.started_at.desc())
        .all()
    )
    for r in rows:
        reason = _sr.stale_reason(db, r, now=now)
        if not reason:
            continue
        fn, timeout, base = specs[r.phase]
        kw = _phase_kwargs(base, _sr.kwargs_of(r))
        # force на перезапуске бессмыслен: force-пачка всегда берёт первые N
        # треков заново, и сторож крутил бы один и тот же кусок библиотеки.
        if r.phase == "sonar":
            kw["force"] = False
        _sr.mark_stale(db, r, reason)
        db.commit()
        new_id = _sr.chain_run(str(r.id), r.phase, fn, job_timeout=timeout,
                               kwargs=kw, note="Сторож:")
        if new_id:
            logger.info("watchdog {}: перезапустил пачку (run {})", r.phase, new_id[:8])
        else:
            logger.warning("watchdog {}: пачку перезапустить не удалось (run {})",
                           r.phase, str(r.id)[:8])


def _watchdog_orphans(db, now) -> None:
    """Остальные фазы: мёртвый running/queued просто закрываем.

    У них нет цепочки пачек (library/reconcile/clusters/lyrics...), поэтому
    автоперезапуск мог бы запустить полный проход заново. Достаточно снять
    вечный running: кнопка запуска перестанет упираться в 409.
    """
    from app.services import scan_runs as _sr

    n = _sr.recover_stale(db, exclude=("analysis", "clap", "clap_audio", "sonar"),
                          now=now)
    if n:
        db.commit()
        logger.info("watchdog: закрыл {} зависших run", n)


def main() -> int:
    s = get_settings()
    configure_logging(s.log_level)
    from app.services.queue import init_redis

    init_redis()
    logger.info("scheduler started (tick 60s)")
    # Своим ходом создаём недостающие cron-задачи: так scheduler не зависит от
    # того, открывал ли кто-нибудь веб. На чистой базе без этого тикать не по чему.
    try:
        from app.db.database import session_scope as _ss
        from app.services.cron_jobs import ensure_defaults as _ensure_cron_defaults

        with _ss() as _db:
            _added = _ensure_cron_defaults(_db)
        if _added:
            logger.info("cron defaults seeded: {}", _added)
    except Exception as e:
        logger.warning("не удалось создать cron-задачи по умолчанию: {}", e)
    # Первый тик сразу: он же догонит дешёвые задачи, которые ни разу не
    # запускались (last_run_at пуст), чтобы на свежей базе UI не выглядел мёртвым.
    _run_tick()
    while True:
        time.sleep(60)
        _run_tick()
    return 0


def _run_tick() -> None:
    """Один тик. Никогда не пробрасывает исключение наверх: иначе main() упал бы
    и крон перестал бы тикать навсегда (а «падающий» крон выглядит как полная
    тишина — самый непонятный симптом из возможных)."""
    err: str | None = None
    try:
        _tick_once()
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        logger.warning("cron tick failed: {}", e)
    try:
        _write_heartbeat(err)
    except Exception:
        pass


if __name__ == "__main__":
    import sys

    sys.exit(main())
