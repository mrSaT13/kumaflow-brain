from __future__ import annotations

import pytest
from fastapi import HTTPException

import app.db.database as database
from app.api.settings import check_database_pool, save_database_pool
from app.db import SessionLocal
from app.db.models import AppSetting


def test_database_pool_partial_update_persists_and_inherits_current(monkeypatch):
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    monkeypatch.delenv("DB_POOL_MAX_OVERFLOW", raising=False)
    monkeypatch.delenv("DB_POOL_TIMEOUT", raising=False)

    db = SessionLocal()
    try:
        result = save_database_pool({"pool_size": 12, "max_overflow": 4}, db=db)
        assert result["pool_size"] == 12
        assert result["max_overflow"] == 4
        assert result["pool_timeout"] == 30
        assert result["configured"] == {
            "pool_size": 12,
            "max_overflow": 4,
            "pool_timeout": 30,
        }
        row = db.get(AppSetting, database.DATABASE_POOL_SETTING_KEY)
        assert row is not None
        assert row.value == result["configured"]
    finally:
        db.close()


def test_database_pool_check_reports_db_without_500_on_unsupported_pool():
    result = check_database_pool()
    assert result["ok"] is True
    assert result["database"]["connected"] is True
    assert result["pool_settings_supported"] is False
    assert result["warnings"]


def test_database_pool_rejects_invalid_values_without_writing():
    db = SessionLocal()
    try:
        with pytest.raises(HTTPException) as exc:
            save_database_pool({"pool_size": 0}, db=db)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            save_database_pool({"max_overflow": -1}, db=db)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            save_database_pool({"pool_timeout": 1.5}, db=db)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            save_database_pool({"DB_POOL_SIZE": 20}, db=db)
        assert exc.value.status_code == 400
    finally:
        db.close()


def test_database_pool_saved_overrides_env(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "30")
    monkeypatch.setenv("DB_POOL_MAX_OVERFLOW", "40")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "50")
    assert database.env_pool_config() == {"pool_size": 30, "max_overflow": 40, "pool_timeout": 50}

    db = SessionLocal()
    try:
        row = db.get(AppSetting, database.DATABASE_POOL_SETTING_KEY)
        value = {"pool_size": 12, "max_overflow": 3, "pool_timeout": 9}
        if row is None:
            db.add(AppSetting(key=database.DATABASE_POOL_SETTING_KEY, value=value))
        else:
            row.value = value
        db.commit()
        assert database.effective_pool_config(db) == value
    finally:
        db.close()


def test_queuepool_hot_resize_preserves_checkedout_and_closes_extra_idle():
    from sqlalchemy.pool import QueuePool

    class FakeDBAPIConnection:
        def rollback(self):
            pass

        def close(self):
            pass

    pool = QueuePool(FakeDBAPIConnection, pool_size=10, max_overflow=20, timeout=30)
    old_pool = database.engine.pool
    database.engine.pool = pool
    try:
        connections = [pool.connect() for _ in range(10)]
        for conn in connections:
            conn.close()
        assert pool.checkedin() == 10
        assert pool.checkedout() == 0

        assert database.apply_pool_config({"pool_size": 4, "max_overflow": 8, "pool_timeout": 12})
        assert pool.checkedin() == 4
        assert pool.checkedout() == 0
        assert pool.size() == 4
        assert pool._max_overflow == 8
        assert pool._timeout == 12
        assert database.active_pool_config() == {"pool_size": 4, "max_overflow": 8, "pool_timeout": 12}
    finally:
        database.engine.pool = old_pool
        pool.dispose()


def test_queuepool_hot_resize_does_not_close_checkedout_connections():
    from sqlalchemy.pool import QueuePool

    class FakeDBAPIConnection:
        def rollback(self):
            pass

        def close(self):
            pass

    pool = QueuePool(FakeDBAPIConnection, pool_size=10, max_overflow=20, timeout=30)
    old_pool = database.engine.pool
    database.engine.pool = pool
    try:
        connections = [pool.connect() for _ in range(8)]
        database.apply_pool_config({"pool_size": 4, "max_overflow": 20, "pool_timeout": 30})
        assert pool.checkedout() == 8
        assert pool.checkedin() == 0
        for conn in connections:
            conn.close()
        # Checked-out connections remained valid; returning them drains overflow.
        assert pool.checkedout() == 0
        assert pool.checkedin() == 4
    finally:
        database.engine.pool = old_pool
        pool.dispose()


def test_pool_max_total_caps_env_and_saved_config(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "30")
    monkeypatch.setenv("DB_POOL_MAX_OVERFLOW", "40")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "20")
    monkeypatch.setenv(database.POOL_MAX_TOTAL_ENV, "12")
    assert database.effective_pool_config() == {
        "pool_size": 12, "max_overflow": 0, "pool_timeout": 20}

    db = SessionLocal()
    try:
        row = db.get(AppSetting, database.DATABASE_POOL_SETTING_KEY)
        value = {"pool_size": 4, "max_overflow": 20, "pool_timeout": 9}
        if row is None:
            db.add(AppSetting(key=database.DATABASE_POOL_SETTING_KEY, value=value))
        else:
            row.value = value
        db.commit()
        # Веб-настройка тоже не может обойти потолок процесса.
        assert database.effective_pool_config(db) == {
            "pool_size": 4, "max_overflow": 8, "pool_timeout": 9}
    finally:
        db.close()


def test_apply_pool_config_respects_max_total(monkeypatch):
    from sqlalchemy.pool import QueuePool

    class FakeDBAPIConnection:
        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    monkeypatch.delenv("DB_POOL_MAX_OVERFLOW", raising=False)
    monkeypatch.delenv("DB_POOL_TIMEOUT", raising=False)
    monkeypatch.setenv(database.POOL_MAX_TOTAL_ENV, "5")
    pool = QueuePool(FakeDBAPIConnection, pool_size=1, max_overflow=1, timeout=30)
    old_pool = database.engine.pool
    database.engine.pool = pool
    try:
        assert database.apply_pool_config({"pool_size": 10, "max_overflow": 20, "pool_timeout": 15})
        assert database.active_pool_config() == {
            "pool_size": 5, "max_overflow": 0, "pool_timeout": 15}
    finally:
        database.engine.pool = old_pool
        pool.dispose()


def test_connect_options_add_idle_timeout_only_when_configured(monkeypatch):
    monkeypatch.delenv(database.IDLE_IN_TX_TIMEOUT_ENV, raising=False)
    assert database._connect_options() == "-c statement_timeout=30000"
    assert database.idle_in_tx_timeout_ms() is None
    monkeypatch.setenv(database.IDLE_IN_TX_TIMEOUT_ENV, "180000")
    assert "idle_in_transaction_session_timeout=180000" in database._connect_options()
    assert database.idle_in_tx_timeout_ms() == 180000
    monkeypatch.setenv(database.IDLE_IN_TX_TIMEOUT_ENV, "abc")
    assert "idle_in_transaction" not in database._connect_options()


def test_web_max_total_tightens_but_never_raises_env_cap(monkeypatch):
    monkeypatch.setenv(database.POOL_MAX_TOTAL_ENV, "12")
    db = SessionLocal()
    try:
        result = save_database_pool({"max_total": 20}, db=db)
        # Env-кап контейнера остаётся верхней границей для веб-значения.
        assert result["max_total"] == 12
        assert result["max_total_saved"] == 20
        assert result["max_total_env"] == 12

        result = save_database_pool({"max_total": 6}, db=db)
        assert result["max_total"] == 6
        assert database.pool_max_total() == 6

        result = save_database_pool({"max_total": 0}, db=db)
        assert result["max_total"] == 12
        assert result["max_total_saved"] is None
    finally:
        db.close()
