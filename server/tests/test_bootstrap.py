"""Одноразовый bootstrap-код: открытый режим, срок, одноразовость."""
from datetime import timedelta

from app.core.time import utcnow
from app.db.database import SessionLocal
from app.db.models import AppSetting
from app.services import api_tokens, bootstrap


def test_code_created_in_open_mode_and_one_time():
    with SessionLocal() as db:
        assert bootstrap.is_open_mode(db) is True
        code = bootstrap.ensure_code(db)
        assert code and "-" in code
        assert bootstrap.verify_code(db, code) is True
        assert bootstrap.verify_code(db, "AAAA-BBBB") is False
        # Код живёт до явного обмена/очистки.
        assert bootstrap.verify_code(db, code) is True
        bootstrap.clear_code(db)
        assert bootstrap.verify_code(db, code) is False


def test_no_code_when_token_exists():
    with SessionLocal() as db:
        api_tokens.create_token(db, None, "test-admin", ["admin"])
        assert bootstrap.is_open_mode(db) is False
        assert bootstrap.ensure_code(db) is None


def test_lan_trust_disables_bootstrap():
    with SessionLocal() as db:
        db.add(AppSetting(key="security", value={"lan_admin_enabled": True}))
        db.commit()
        assert bootstrap.is_open_mode(db) is False
        assert bootstrap.ensure_code(db) is None


def test_expired_code_is_replaced():
    with SessionLocal() as db:
        old = {
            "hash": bootstrap._hash("OLD1-CODE"),
            "expires_at": (utcnow() - timedelta(minutes=1)).isoformat(),
        }
        db.add(AppSetting(key=bootstrap.KEY, value=old))
        db.commit()
        code = bootstrap.ensure_code(db)
        assert code and code != "OLD1-CODE"
        assert bootstrap.verify_code(db, code) is True
        assert bootstrap.verify_code(db, "OLD1-CODE") is False
