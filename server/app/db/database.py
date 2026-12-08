from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings

try:  # pragma: no cover - diagnostic safety net
    from sqlalchemy import event as _sa_event
except Exception:  # pragma: no cover
    _sa_event = None


class Base(DeclarativeBase):
    pass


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
    try:
        _pool_size = max(1, int(os.environ.get("DB_POOL_SIZE", "10") or 10))
    except ValueError:
        _pool_size = 10
    try:
        _max_overflow = max(0, int(os.environ.get("DB_POOL_MAX_OVERFLOW", "20") or 20))
    except ValueError:
        _max_overflow = 20
    try:
        _pool_timeout = max(1, int(os.environ.get("DB_POOL_TIMEOUT", "30") or 30))
    except ValueError:
        _pool_timeout = 30
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=_pool_size,
        max_overflow=_max_overflow,
        pool_timeout=_pool_timeout,
        # Протухшие соединения PG (перезапуск, idle-timeout) иначе
        # возвращаются в пул мёртвыми и держат слот до первого запроса.
        pool_recycle=1800,
        # Страховка от убежавшего запроса: один медленный SELECT больше не
        # держит слот пула минутами, пул не уходит в TimeoutError каскадом.
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=30000"},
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
