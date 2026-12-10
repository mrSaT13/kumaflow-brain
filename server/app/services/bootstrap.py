"""Одноразовый код первого запуска.

Зачем: пока в системе нет ни одного admin-токена, старый bootstrap был открыт
всему LAN — любой мог выпустить себе admin. Теперь backend при старте печатает
код в лог контейнера, а bootstrap-эндпоинты требуют его один раз.

Без изменений схемы: код (точнее, его sha256) и срок живут в app_settings.
Пока есть admin-токен или задан BRAIN_API_TOKEN, код не создаётся и всё
работает как раньше.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import text

from app.core.config import get_settings
from app.core.time import utcnow
from app.db.models import AppSetting
from app.services import api_tokens

KEY = "bootstrap_code"
TTL_MINUTES = 30
_LOCK_ID = 714735


def _hash(code: str) -> str:
    normalized = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    return hashlib.sha256(normalized.encode()).hexdigest()


def _lan_trust_enabled(db) -> bool:
    try:
        row = db.get(AppSetting, "security")
        val = row.value if row and isinstance(row.value, dict) else {}
        return bool(val.get("lan_admin_enabled", False))
    except Exception:
        return False


def is_open_mode(db) -> bool:
    """Нет токенов, нет env-токена, LAN-доверие не включено явно."""
    try:
        if (get_settings().brain_api_token or "").strip():
            return False
        if api_tokens.count_tokens(db) > 0:
            return False
        return not _lan_trust_enabled(db)
    except Exception:
        # Не показываем bootstrap-окно из-за случайной ошибки БД.
        return False


def _expired(value: dict) -> bool:
    try:
        raw = str(value.get("expires_at") or "")
        if not raw:
            return True
        return datetime.fromisoformat(raw) <= utcnow()
    except Exception:
        return True


def _read(db) -> dict:
    try:
        row = db.get(AppSetting, KEY)
        return dict(row.value) if row and isinstance(row.value, dict) else {}
    except Exception:
        return {}


def ensure_code(db) -> str | None:
    """Создать код, если открытый режим. Возвращает plaintext только создателю."""
    locked = False
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_lock(:id)"), {"id": _LOCK_ID})
            locked = True
    except Exception:
        locked = False
    try:
        if not is_open_mode(db):
            row = db.get(AppSetting, KEY)
            if row is not None:
                db.delete(row)
                db.commit()
            return None
        current = _read(db)
        if current and not _expired(current):
            return None
        code = f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        value = {
            "hash": _hash(code),
            "expires_at": (utcnow() + timedelta(minutes=TTL_MINUTES)).isoformat(),
            "created_at": utcnow().isoformat(),
        }
        row = db.get(AppSetting, KEY)
        if row is None:
            db.add(AppSetting(key=KEY, value=value))
        else:
            row.value = value
        db.commit()
        return code
    finally:
        if locked:
            try:
                db.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": _LOCK_ID})
                db.commit()
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass


def verify_code(db, code: str) -> bool:
    current = _read(db)
    if not current or _expired(current):
        return False
    return hmac.compare_digest(str(current.get("hash") or ""), _hash(code))


def clear_code(db) -> None:
    try:
        row = db.get(AppSetting, KEY)
        if row is not None:
            db.delete(row)
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def verify_request_code(request) -> bool:
    """Код из заголовка X-Bootstrap-Code или ?bootstrap_code=."""
    code = ""
    try:
        code = (request.headers.get("x-bootstrap-code") or "").strip()
        if not code:
            code = (request.query_params.get("bootstrap_code") or "").strip()
    except Exception:
        code = ""
    if not code:
        return False
    try:
        from app.db.database import session_scope

        with session_scope() as db:
            return verify_code(db, code)
    except Exception:
        return False
