from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    tracks,
    scan,
    library,
    playlists,
    users,
    analysis,
    clusters,
    lyrics,
    yandex,
    collab,
    cron,
    wave,
    notifications,
    settings as settings_api,
    status,
    covers,
    bridge,
    now_playing,
    devices,
    sonar,
    library_sync,
    resolve,
    i18n as i18n_api,
    year as year_api,
    push as push_api,
    audiobooks as audiobooks_api,
)
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db import init_db
from app.services.queue import init_redis, shutdown_redis


async def _pool_settings_sync_loop() -> None:
    """Propagate shared web pool settings across uvicorn workers/containers."""
    while True:
        await asyncio.sleep(3)
        try:
            from app.db.database import sync_pool_settings_from_db

            await asyncio.to_thread(sync_pool_settings_from_db)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Pool pressure/DB restart must not kill this worker; retry later.
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.env == "prod" and not (settings.brain_api_token or "").strip():
        import logging as _logging

        _logging.getLogger("kumaflow").warning(
            "BRAIN_API_TOKEN пуст: данные API открыты в LAN, а админ-доступ "
            "закрыт одноразовым кодом из лога. Для доступа извне задай токен: "
            "openssl rand -hex 32."
        )
    init_db()
    # Первый запуск: одноразовый код в лог. Пока есть токен/env-токен или
    # включено «доверять LAN», код не создаётся и поведение прежнее.
    try:
        import logging as _logging

        from app.db.database import session_scope as _scope
        from app.services import bootstrap as _bootstrap

        with _scope() as _db:
            _code = _bootstrap.ensure_code(_db)
        if _code:
            _logging.getLogger("kumaflow").warning(
                "BOOTSTRAP CODE: %s — введите его в веб (действует %s мин). "
                "Если код истёк — перезапустите backend.",
                _code, _bootstrap.TTL_MINUTES,
            )
    except Exception:
        import logging as _logging

        _logging.getLogger("kumaflow").warning(
            "bootstrap: не удалось подготовить одноразовый код", exc_info=True)
    # Web-saved DB pool overrides survive restarts and are shared by workers.
    try:
        from app.db.database import sync_pool_settings_from_db

        sync_pool_settings_from_db()
    except Exception:
        pass
    pool_sync_task = asyncio.create_task(_pool_settings_sync_loop())
    # 0.5.20: фоновый «изолят»-обновлятор тяжёлых read-only отчётов
    # (overview/health/source-report/duplicates/покрытие Сонара). API читает
    # готовые снимки и не считает тяжёлые COUNT'ы в HTTP-запросе.
    snapshot_task = None
    try:
        from app.services import library_snapshot as _ls_bg

        snapshot_task = asyncio.create_task(_ls_bg.snapshot_loop())
    except Exception:
        snapshot_task = None
    # зависшие задачи прошлого запуска (queued/running) — в failure, иначе
    # новые запуски той же фазы вечно упираются в 409 «уже выполняется»,
    # а анализ продолжает пропускать уже проанализированное (resume по факту).
    try:
        from app.core.time import utcnow as _utcnow

        from app.db.database import session_scope
        from app.db.models import ScanLog, ScanRun
        import uuid as _uuid

        with session_scope() as db:
            stuck = db.query(ScanRun).filter(ScanRun.status.in_(["queued", "running"])).all()
            for r in stuck:
                r.status = "failure"
                r.finished_at = _utcnow()
                r.error = "Прервано перезапуском backend — запустите задачу заново"
                db.add(ScanLog(id=str(_uuid.uuid4()), run_id=r.id, level="warn",
                               message="Помечена проваленной: backend перезапускался"))
    except Exception:
        pass
    # Крон-задачи: сидим при старте, а не только когда кто-то откроет вкладку
    # «Автоматизация». Иначе на чистой базе таблица cron_jobs пуста, scheduler
    # тикает по ней молча и ночные плейлисты просто не создаются.
    try:
        from app.db.database import session_scope
        from app.services.cron_jobs import ensure_defaults as _ensure_cron_defaults

        with session_scope() as db:
            _added = _ensure_cron_defaults(db)
        if _added:
            import logging as _logging

            _logging.getLogger("kumaflow").info("cron defaults seeded: {}", _added)
    except Exception:
        import logging as _logging

        _logging.getLogger("kumaflow").warning("не удалось создать cron-задачи по умолчанию", exc_info=True)
    init_redis()
    # 0.5.18: прогрев тяжёлых RAM-кэшей в фоне после старта, чтобы первый
    # запрос волны/радио не был холодным (особенно важно мобильному клиенту).
    try:
        import threading as _threading

        def _warm_wave_caches():
            try:
                from app.services import clap_tags as _ct_w
                if _ct_w.enabled():
                    _ct_w.get_index()
            except Exception:
                pass
            try:
                from app.services import recall as _rc_w
                if _rc_w.enabled():
                    _rc_w.get_matrix()
            except Exception:
                pass

        _threading.Thread(target=_warm_wave_caches, daemon=True,
                          name="wave-cache-warm").start()
    except Exception:
        pass
    # 0.5.20.1: старые плееры/мобила сохраняли баны под сырыми Navidrome-ID
    # (artist_name = ID). Такой бан не ловил составные треки по имени —
    # например Elvis Presley был «забанен» с 25.09, но попадал в волну.
    # Один раз в фоне чиним все такие строки у всех пользователей.
    try:
        import threading as _threading2

        def _repair_id_bans():
            try:
                import logging as _logging2

                from app.db.database import session_scope as _scope2
                from app.services.artist_names import repair_all_id_named_bans as _repair

                with _scope2() as _db2:
                    n = _repair(_db2)
                if n:
                    _logging2.getLogger("kumaflow").info(
                        "artist_bans: исправлено строк-«сырых ID»: %s", n)
            except Exception:
                pass

        _threading2.Thread(target=_repair_id_bans, daemon=True,
                           name="ban-id-repair").start()
    except Exception:
        pass
    try:
        yield
    finally:
        pool_sync_task.cancel()
        with suppress(asyncio.CancelledError):
            await pool_sync_task
        if snapshot_task is not None:
            snapshot_task.cancel()
            with suppress(asyncio.CancelledError):
                await snapshot_task
        shutdown_redis()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    # CORS_ORIGINS из env — явный whitelist для браузеров. Автоматический
    # regex на все RFC1918 оставлен только для dev или явного
    # CORS_ALLOW_LAN_REGEX=1: в prod он позволял любому локальному сайту
    # ходить в API. Нативные клиенты (PC/мобильный/пульт) CORS не используют.
    _LAN_ORIGIN_REGEX = (
        r"https?://(localhost|127\.0\.0\.1"
        r"|192\.168\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
        r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
        r"|host\.docker\.internal)(:\d+)?"
    )
    _origins = [o for o in (settings.cors_origins or []) if "CHANGE_ME" not in o]
    _lan_regex = _LAN_ORIGIN_REGEX if (
        settings.cors_allow_lan_regex or settings.env != "prod"
    ) else None
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_origin_regex=_lan_regex,
        # Bearer-токен ходит в заголовке, cookie-аутентификации нет.
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Слэш-редиректы Starlette отдают Location с хостом, который видит backend
    # (http://backend:8000 за Next-rewrite). Браузер идёт туда напрямую —
    # имени backend в его DNS нет — и падает в CORS/DNS вместо ответа.
    # Так умирали /api/me/devices (роут "/" vs запрос без слэша) и любые
    # будущие несовпадения слэшей. Режем абсолют в относительный: валидно
    # для всех клиентов (плееры резолвят от своего хоста).
    from starlette.middleware.base import BaseHTTPMiddleware as _BaseMW

    class _RelativeRedirect(_BaseMW):
        async def dispatch(self, request, call_next):
            resp = await call_next(request)
            try:
                loc = resp.headers.get("location")
            except Exception:
                loc = None
            if loc and resp.status_code in (301, 302, 307, 308) and "://" in loc:
                try:
                    from urllib.parse import urlsplit as _split

                    parts = _split(loc)
                    if parts.path.startswith("/api/"):
                        resp.headers["location"] = parts.path + (
                            ("?" + parts.query) if parts.query else ""
                        )
                except Exception:
                    pass
            return resp

    app.add_middleware(_RelativeRedirect)

    # Диагностика тормозов: что держит слоты пула. Пишем только путь
    # (без query — там бывает ?token=) и только если дольше 5с.
    from starlette.middleware.base import BaseHTTPMiddleware as _SlowMW
    from starlette.requests import Request as _Req

    class _SlowLog(_SlowMW):
        async def dispatch(self, request: _Req, call_next):
            import time as _t

            _start = _t.monotonic()
            resp = await call_next(request)
            try:
                _dur = _t.monotonic() - _start
                if _dur >= 5.0:
                    import logging as _lg
                    import os as _os

                    _lg.getLogger("kumaflow.slow").warning(
                        "SLOW pid=%s %s %s %.1fs -> %s",
                        _os.getpid(), request.method, request.url.path, _dur,
                        getattr(resp, "status_code", "?"),
                    )
            except Exception:
                pass
            return resp

    app.add_middleware(_SlowLog)

    app.include_router(status.router, prefix="/api", tags=["status"])
    app.include_router(settings_api.router, prefix="/api/settings", tags=["settings"])
    app.include_router(settings_api.tuning_router, prefix="/api/settings", tags=["settings"])
    app.include_router(library.router, prefix="/api/library", tags=["library"])
    app.include_router(tracks.router, prefix="/api/tracks", tags=["tracks"])
    app.include_router(scan.router, prefix="/api/scan", tags=["scan"])
    app.include_router(analysis.router, prefix="/api/analysis", tags=["analysis"])
    app.include_router(clusters.router, prefix="/api/clusters", tags=["clusters"])
    app.include_router(playlists.router, prefix="/api/playlists", tags=["playlists"])
    app.include_router(users.router, prefix="/api/users", tags=["users"])
    app.include_router(collab.router, prefix="/api/collab", tags=["collab"])
    app.include_router(wave.router, prefix="/api/wave", tags=["wave"])
    app.include_router(notifications.router, prefix="/api/notifications", tags=["notifications"])
    app.include_router(lyrics.router, prefix="/api/lyrics", tags=["lyrics"])
    app.include_router(yandex.router, prefix="/api/yandex", tags=["yandex"])
    app.include_router(cron.router, prefix="/api/cron", tags=["cron"])
    app.include_router(covers.router, prefix="/api/covers", tags=["covers"])
    app.include_router(bridge.router, prefix="/api/bridge", tags=["bridge"])
    app.include_router(library_sync.router, prefix="/api/library-sync", tags=["library-sync"])
    app.include_router(sonar.router, prefix="/api/sonar", tags=["sonar"])
    app.include_router(now_playing.router, prefix="/api/now-playing", tags=["now-playing"])
    app.include_router(devices.router, prefix="/api/me/devices", tags=["devices"])
    app.include_router(devices.tokens_router, prefix="/api/me/tokens", tags=["devices"])
    app.include_router(resolve.router, prefix="/api/resolve", tags=["resolve"])
    app.include_router(i18n_api.public_router, prefix="/api/i18n", tags=["i18n"])
    app.include_router(i18n_api.router, prefix="/api/i18n", tags=["i18n"])
    app.include_router(year_api.router, prefix="/api/me/year", tags=["year"])
    app.include_router(year_api.admin_router, prefix="/api/year", tags=["year"])
    app.include_router(push_api.router, prefix="/api/push", tags=["push"])
    app.include_router(push_api.admin_router, prefix="/api/push", tags=["push"])
    app.include_router(audiobooks_api.router, prefix="/api/audiobooks", tags=["audiobooks"])

    return app


app = create_app()
