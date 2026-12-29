from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool

from app.core.config import get_settings

try:  # pragma: no cover - diagnostic safety net
    from sqlalchemy import event as _sa_event
except Exception:  # pragma: no cover
    _sa_event = None


class Base(DeclarativeBase):
    pass


DATABASE_POOL_SETTING_KEY = "database_pool"
POOL_CONFIG_FIELDS = ("pool_size", "max_overflow", "pool_timeout")
POOL_MIN_VALUES = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 1,
                   # Веб-потолок пула: 0 = снять веб-ограничение.
                   "max_total": 0}
POOL_ENV_VARS = {
    "pool_size": "DB_POOL_SIZE",
    "max_overflow": "DB_POOL_MAX_OVERFLOW",
    "pool_timeout": "DB_POOL_TIMEOUT",
}
POOL_DEFAULTS = {"pool_size": 10, "max_overflow": 20, "pool_timeout": 30}
# Жёсткий потолок пула на ОДИН процесс (pool_size + max_overflow).
# Веб-настройка database_pool общая для всех контейнеров, поэтому один и тот же
# pool_size применялся и к 2 uvicorn-воркерам, и к 4 RQ-процессам:
# 30 × 6 = 180 соединений при max_connections=100. Кап задаётся в compose
# отдельно каждому сервису (DB_POOL_MAX_TOTAL) и ограничивает любой источник
# (env ИЛИ веб-настройка), не ломая остальные ручки.
POOL_MAX_TOTAL_ENV = "DB_POOL_MAX_TOTAL"
# Веб-значение database_pool.max_total применяется без рестарта. Env-кап из
# compose остаётся верхней границей: веб может только ужесточить лимит.
_POOL_MAX_TOTAL_RUNTIME: int | None = None
# Сколько процесс может висеть idle in transaction, прежде чем Postgres сам
# закроет соединение (мс). Пусто = не ограничиваем. Рекомендуется только для
# backend (короткие HTTP-запросы), НЕ для воркеров с долгим анализом аудио.
IDLE_IN_TX_TIMEOUT_ENV = "DB_IDLE_IN_TX_TIMEOUT_MS"
# Имя в pg_stat_activity: kumaflow-<pid>. По pid совпадает со строкой SLOW в логе.
DB_APP_NAME_ENV = "DB_APP_NAME"


def validate_pool_value(field: str, value: object) -> int:
    """Strict integer validation for web/API values."""
    if field not in POOL_MIN_VALUES:
        raise ValueError(f"unknown pool setting: {field}")
    minimum = POOL_MIN_VALUES[field]
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer >= {minimum}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip():
        try:
            number = int(value.strip())
        except ValueError as exc:
            raise ValueError(f"{field} must be an integer >= {minimum}") from exc
    else:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    if number < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return number


def _env_int(field: str) -> int:
    """Lenient env parsing; bad env values keep the built-in defaults."""
    name = POOL_ENV_VARS[field]
    default = POOL_DEFAULTS[field]
    raw = os.environ.get(name, str(default)) or str(default)
    try:
        return validate_pool_value(field, raw)
    except ValueError:
        return default


def env_pool_config() -> dict[str, int]:
    return {field: _env_int(field) for field in POOL_CONFIG_FIELDS}


def _env_positive_int(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def pool_max_total() -> int | None:
    """Per-process cap for pool_size + max_overflow (None = no cap).

    Env cap (compose) is the ceiling; the web-saved value can only tighten it.
    """
    env_cap = env_pool_max_total()
    web_cap = _POOL_MAX_TOTAL_RUNTIME
    if web_cap is None:
        return env_cap
    if env_cap is None:
        return web_cap
    return min(env_cap, web_cap)


def env_pool_max_total() -> int | None:
    return _env_positive_int(POOL_MAX_TOTAL_ENV)


def set_pool_max_total(value: object) -> None:
    """Web override for the cap; 0/None removes it (env cap still applies)."""
    global _POOL_MAX_TOTAL_RUNTIME
    try:
        number = int(value) if value is not None else 0
    except (TypeError, ValueError):
        number = 0
    _POOL_MAX_TOTAL_RUNTIME = number if number > 0 else None


def idle_in_tx_timeout_ms() -> int | None:
    """Postgres idle-in-transaction cap for NEW connections (env, ms)."""
    return _env_positive_int(IDLE_IN_TX_TIMEOUT_ENV)



def _cap_pool_config(config: dict[str, int]) -> dict[str, int]:
    """Apply the per-process cap: shrink overflow first, then pool_size."""
    cap = pool_max_total()
    out = dict(config)
    if cap is None or out["pool_size"] + out["max_overflow"] <= cap:
        return out
    out["pool_size"] = max(1, min(out["pool_size"], cap))
    out["max_overflow"] = max(0, min(out["max_overflow"], cap - out["pool_size"]))
    return out


def _safe_pool_config(overrides: object, *, base: dict[str, int]) -> dict[str, int]:
    result = dict(base)
    if not isinstance(overrides, dict):
        return result
    for field in POOL_CONFIG_FIELDS:
        if field not in overrides or overrides[field] in (None, ""):
            continue
        try:
            result[field] = validate_pool_value(field, overrides[field])
        except ValueError:
            # DB is not a trusted config source. Bad legacy/web values must not
            # prevent the process from opening a pool.
            continue
    return result


def read_saved_pool_config(db: Session) -> dict[str, int | str]:
    """Raw saved web overrides (not merged with env), or {}."""
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, DATABASE_POOL_SETTING_KEY)
    except Exception:
        return {}
    if row is None or not isinstance(row.value, dict):
        return {}
    return dict(row.value)


def merged_pool_config(db: Session | None = None) -> dict[str, int]:
    """Saved web settings over env, WITHOUT the per-process cap applied."""
    base = env_pool_config()
    if db is None:
        return base
    return _safe_pool_config(read_saved_pool_config(db), base=base)


def effective_pool_config(db: Session | None = None) -> dict[str, int]:
    """Saved web settings override env; missing fields inherit env.

    The per-process `DB_POOL_MAX_TOTAL` cap applies last: it limits any
    source so one shared web setting cannot exhaust Postgres connections
    across every container.
    """
    return _cap_pool_config(merged_pool_config(db))


def active_pool_config() -> dict[str, int]:
    pool = engine.pool
    try:
        pool_size = int(pool.size())
    except Exception:
        pool_size = 1
    return {
        "pool_size": pool_size,
        "max_overflow": int(getattr(pool, "_max_overflow", 0) or 0),
        "pool_timeout": int(getattr(pool, "_timeout", 0) or 0),
    }


def release_read_only_transaction(db: Session) -> bool:
    """Release a read-only checkout while preserving loaded ORM attributes.

    SQLAlchemy `rollback()` releases the pool checkout but expires persistent
    objects. We snapshot attributes already loaded in memory, rollback, and
    restore them without triggering lazy refresh. This must only be called at a
    checkpoint where no ORM/DDL/DML writes are pending; `new`, `dirty`, `deleted`
    are checked, but callers are responsible for not having issued raw DML.

    Failure is best-effort: callers can simply retain their current checkout.
    """
    try:
        if not db.in_transaction():
            return False
        if db.new or db.dirty or db.deleted:
            return False
    except Exception:
        return False

    snapshots: list[tuple[object, dict[str, object]]] = []
    try:
        identity_values = list(db.identity_map.values())
    except Exception:
        identity_values = []
    for obj in identity_values:
        try:
            attrs = {k: v for k, v in vars(obj).items() if k != "_sa_instance_state"}
            snapshots.append((obj, attrs))
        except Exception:
            continue

    try:
        db.rollback()
    except Exception:
        try:
            db.rollback()
        except Exception:
            return False

    for obj, attrs in snapshots:
        try:
            vars(obj).update(attrs)
            state = getattr(obj, "_sa_instance_state", None)
            if state is not None:
                state.expired = False
                try:
                    state.expired_attributes.clear()
                except Exception:
                    pass
                try:
                    state.callables.clear()
                except Exception:
                    pass
        except Exception:
            continue
    return True


def pool_status() -> dict[str, object]:
    pool = engine.pool
    out: dict[str, object] = {"status": pool.status(), "pool_type": type(pool).__name__}
    for name in ("size", "checkedin", "checkedout", "overflow"):
        try:
            fn = getattr(pool, name)
            out[name] = fn() if callable(fn) else None
        except Exception:
            out[name] = None
    try:
        checkedin = int(out.get("checkedin") or 0)
        checkedout = int(out.get("checkedout") or 0)
        out["total_connections"] = checkedin + checkedout
    except Exception:
        out["total_connections"] = None
    return out


def pool_settings_supported() -> bool:
    return isinstance(getattr(engine, "pool", None), QueuePool)


def apply_pool_config(config: dict[str, int]) -> bool:
    """Apply pool size/overflow/timeout to this process without recreating it.

    SQLAlchemy QueuePool has no public resize API. Adjust its idle capacity,
    overflow budget and checkout timeout in place; checked-out connections are
    not closed. On shrink, extra idle connections are closed immediately and
    excess checked-out connections drain as they return. Other engines (SQLite
    StaticPool, custom pools) simply ignore these knobs.
    """
    if not pool_settings_supported():
        return False

    pool = engine.pool
    if not isinstance(pool, QueuePool):  # narrowing for type checkers
        return False

    merged = _cap_pool_config(_safe_pool_config(config, base=active_pool_config()))
    pool_size = merged["pool_size"]
    max_overflow = merged["max_overflow"]
    pool_timeout = merged["pool_timeout"]
    q = pool._pool  # SQLAlchemy Queue; resize is safe for new checkouts.
    overflow_lock = getattr(pool, "_overflow_lock", None)
    extra_idle = []

    with q.mutex:
        old_size = int(q.maxsize or 1)
        checkedout_before = max(0, int(pool.checkedout()))
        idle_before = max(0, int(q.qsize()))
        q.maxsize = pool_size
        # SQLAlchemy `_overflow == total_allocated - pool_size`.
        # Preserve actual checked-in + checked-out count when capacity changes.
        shift = old_size - pool_size
        if shift:
            if overflow_lock is None:
                pool._overflow += shift
            else:
                with overflow_lock:
                    pool._overflow += shift

        # If capacity shrank, close only idle connections that are no longer
        # needed. Checked-out connections are never interrupted.
        if pool_size < old_size:
            total_before = checkedout_before + idle_before
            close_count = min(idle_before, max(0, total_before - pool_size))
            while len(extra_idle) < close_count:
                try:
                    extra_idle.append(q.get(False))
                except Exception:  # queue.Empty; another consumer won the race
                    break
            if extra_idle:
                if overflow_lock is None:
                    pool._overflow -= len(extra_idle)
                else:
                    with overflow_lock:
                        pool._overflow -= len(extra_idle)

        pool._max_overflow = max_overflow
        pool._timeout = pool_timeout
        # Wake checkout/return waiters; they re-evaluate current limits.
        q.not_empty.notify_all()
        q.not_full.notify_all()

    for record in extra_idle:
        try:
            record.close()
        except Exception:
            pass
    return True


def sync_pool_settings_from_db(existing_db: Session | None = None) -> dict[str, int]:
    """Reload shared web settings in this worker; used at boot + periodic sync."""
    if not pool_settings_supported():
        return effective_pool_config(existing_db)

    own_db = existing_db is None
    db = SessionLocal() if own_db else existing_db
    if db is None:  # pragma: no cover - defensive
        return active_pool_config()
    try:
        # Веб-потолок из общей настройки действует и в остальных процессах.
        set_pool_max_total(read_saved_pool_config(db).get("max_total"))
        config = effective_pool_config(db)
        current = active_pool_config()
        if any(current.get(field) != config[field] for field in POOL_CONFIG_FIELDS):
            apply_pool_config(config)
        return config
    finally:
        if own_db:
            db.close()


def _connect_options() -> str:
    """libpq `options`: statement timeout + optional idle-in-transaction cap.

    `idle_in_transaction_session_timeout` is a PostgreSQL-side safety net:
    a session that holds a transaction with no query running for this long
    is terminated and its pool slot comes back. It resets on every query,
    so normal chunked work is unaffected.
    """
    opts = ["-c statement_timeout=30000"]
    idle_ms = _env_positive_int(IDLE_IN_TX_TIMEOUT_ENV)
    if idle_ms is not None:
        opts.append(f"-c idle_in_transaction_session_timeout={idle_ms}")
    return " ".join(opts)


def _application_name() -> str:
    """pg_stat_activity label; pid matches the SLOW log line."""
    base = (os.environ.get(DB_APP_NAME_ENV) or "kumaflow").strip()[:40] or "kumaflow"
    return f"{base}-{os.getpid()}"[:63]


def _make_engine(url: str, *, test: bool = False):
    """sqlite — StaticPool (один коннект, общий для потоков тестов);
    остальное — пул как раньше. Тестам — всегда тестовый режим."""
    if url.startswith("sqlite:") or test:
        return create_engine(
            url,
            pool_pre_ping=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            future=True,
        )
    _pool = _cap_pool_config(env_pool_config())
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=_pool["pool_size"],
        max_overflow=_pool["max_overflow"],
        pool_timeout=_pool["pool_timeout"],
        # Протухшие соединения PG (перезапуск, idle-timeout) иначе
        # возвращаются в пул мёртвыми и держат слот до первого запроса.
        pool_recycle=1800,
        # Страховка от убежавшего запроса: один медленный SELECT больше не
        # держит слот пула минутами, пул не уходит в TimeoutError каскадом.
        connect_args={
            "connect_timeout": 5,
            "application_name": _application_name(),
            "options": _connect_options(),
        },
        future=True,
    )


_settings = get_settings()
engine = _make_engine(_settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _attach_db_error_log(engine_obj) -> None:
    """Print ORIGINAL DB errors, including ones later swallowed by `except`.

    `InFailedSqlTransaction` always comes after an earlier DBAPI error in the
    same transaction. Application code has many best-effort `except Exception`
    blocks, so logging only endpoint tracebacks loses the actual cause.
    """
    if _sa_event is None:
        return
    try:
        @_sa_event.listens_for(engine_obj, "handle_error")
        def _log_original_db_error(context):  # pragma: no cover - diagnostic
            try:
                orig = getattr(context, "original_exception", None) or getattr(context, "exception", None)
                err_type = type(orig).__name__ if orig is not None else "Unknown"
                err_msg = str(orig or "")[:500]
                print(f"ORIGINAL_DB_ERROR {err_type}: {err_msg}", flush=True)
                stmt = getattr(context, "statement", None)
                if stmt:
                    print(f"ORIGINAL_DB_ERROR_SQL {str(stmt)[:1000]}", flush=True)
            except Exception:
                pass
    except Exception:
        pass


_attach_db_error_log(engine)


def reset_engine(url: str):
    """Пересоздать engine (для тестов): dispose + rebind SessionLocal.

    Прямых импортов сырого engine в коде нет — все идут через SessionLocal,
    поэтому перепривязка безопасна. Возвращает новый engine.
    """
    global engine
    try:
        engine.dispose()
    except Exception:
        pass
    engine = _make_engine(url, test=True)
    SessionLocal.configure(bind=engine)
    return engine


def allow_long_statements(db: Session, timeout_ms: int = 300000) -> None:
    """Поднять statement_timeout для тяжёлой read-only операции (только PostgreSQL).

    Глобальный ``statement_timeout=30000`` в ``_connect_options`` — страховка
    от убежавших запросов, но разбор источников / план перелива / фингерпринт
    легитимно читают всю библиотеку на 150k+ треков и на слабом CPU могут
    идти дольше 30 секунд. Без этого Postgres обрывает SELECT, и API отдаёт
    500. ``SET LOCAL`` действует только до конца текущей транзакции и после
    первого commit снова возвращается к глобальному лимиту.
    """
    try:
        bind = db.get_bind()
        if bind is None or bind.dialect.name != "postgresql":
            return
        ms = max(1000, int(timeout_ms))
        db.execute(text(f"SET LOCAL statement_timeout = {ms}"))
        db.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = {ms}"))
    except Exception:
        # sqlite в тестах / неожиданный bind — просто работаем без override
        pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def _schema_lock():
    """Один DDL-владелец на все воркеры uvicorn.

    Без блокировки несколько процессов одновременно делают create_all и
    падают с `duplicate key ... pg_type_typname_nsp_index` на новой таблице
    (было с wave_sessions). Advisory lock держится на отдельном соединении,
    поэтому его видят все остальные воркеры/процессы.
    """
    if engine.dialect.name != "postgresql":
        yield
        return
    _conn = engine.connect()
    try:
        _conn.execute(text("SELECT pg_advisory_lock(714733)"))
        yield
    finally:
        try:
            _conn.execute(text("SELECT pg_advisory_unlock(714733)"))
        except Exception:
            pass
        _conn.close()


def init_db() -> None:
    from app.core.config import get_settings as _gs

    from app.db import models  # noqa: F401  (register models)

    # prod: схема — через alembic, если есть версии; иначе create_all,
    # чтобы свежий прод не остался без таблиц (migrations/ пока пустая).
    # dev/sqlite: всегда create_all для быстрого старта.
    try:
        is_prod = _gs().env == "prod"
    except Exception:
        is_prod = False
    if is_prod:
        try:
            from pathlib import Path

            from alembic import command as _alembic_cmd
            from alembic.config import Config as _AlembicConfig

            _mig = Path(__file__).resolve().parent / "migrations"
            _versions = _mig / "versions"
            _has_versions = _versions.is_dir() and any(_versions.glob("*.py"))
            if _has_versions:
                _cfg = _AlembicConfig()
                _cfg.set_main_option("script_location", str(_mig))
                _cfg.set_main_option("sqlalchemy.url", _gs().database_url)
                _alembic_cmd.upgrade(_cfg, "head")
                return
        except Exception:
            pass
        import logging as _lg

        _lg.getLogger("db").warning(
            "prod init_db: версий alembic нет, создаём схему через create_all"
        )
    with _schema_lock():
        Base.metadata.create_all(bind=engine)
        # create_all создаёт только ОТСУТСТВУЮЩИЕ таблицы и никогда не
        # добавляет колонки в уже существующие. Без этого шага обновление
        # на живой базе даёт UndefinedColumn (playlists.comment и др.).
        try:
            from app.db.schema_patch import ensure_columns as _ensure_cols
            from app.db.schema_patch import ensure_indexes as _ensure_idx

            _ensure_cols(engine)
            _ensure_idx(engine)
        except Exception:
            import logging as _lg

            _lg.getLogger("db").warning("schema patch не отработал", exc_info=True)
    # Канон жанров для старых строк: distinct-жанров сотни, UPDATE только
    # по изменившимся (идемпотентно). Без этого рваные теги прошлых сканов
    # («numetal» vs «nu metal») вечно ломают похожих артистов.
    try:
        from app.services.genre_canon import backfill_genres as _bfg

        db = SessionLocal()
        try:
            n = _bfg(db)
            if n:
                import logging as _lg2

                _lg2.getLogger("db").info("genre canon backfill: %d правок", n)
        finally:
            db.close()
    except Exception:
        import logging as _lg3

        _lg3.getLogger("db").warning("genre canon backfill не отработал", exc_info=True)
