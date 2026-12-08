"""Кеш проверки токена: один DB-раунд на TTL вместо транзакции на каждый запрос."""
import hashlib
import os

os.environ["REDIS_HOST"] = "localhost"

from fastapi.testclient import TestClient

from app.core import auth as _auth
from app.db import models
from app.db.database import SessionLocal
from app.main import app
from app.services import api_tokens as _tokens

client = TestClient(app)


def _make_token() -> str:
    db = SessionLocal()
    try:
        srv = db.query(models.MediaServer).first()
        if srv is None:
            srv = models.MediaServer(type="navidrome", name="t", url="http://x")
            db.add(srv)
            db.flush()
        u = models.MediaUser(server_id=srv.id, external_id="auth-cache-u",
                             username="auth-cache-u")
        db.add(u)
        db.flush()
        return _tokens.create_token(db, str(u.id), "cache", ["wave"])["token"]
    finally:
        db.close()


def _disable_directly(raw: str) -> None:
    """Выключить токен в обход api_tokens (чтобы не сбросить кеш)."""
    db = SessionLocal()
    try:
        row = (db.query(models.ApiToken)
               .filter(models.ApiToken.token_hash == hashlib.sha256(raw.encode()).hexdigest())
               .first())
        assert row is not None
        row.enabled = False
        db.commit()
    finally:
        db.close()


def test_auth_cache_serves_ttl_then_invalidation_rechecks_db(monkeypatch):
    monkeypatch.setenv(_auth.AUTH_CACHE_TTL_ENV, "60")
    _auth.invalidate_auth_cache()
    tok = _make_token()
    headers = {"Authorization": f"Bearer {tok}"}

    assert client.get("/api/wave/options", headers=headers).status_code == 200

    _disable_directly(tok)
    # В пределах TTL ответ из кеша: повторной проверки в БД нет.
    assert client.get("/api/wave/options", headers=headers).status_code == 200

    _auth.invalidate_auth_cache()
    assert client.get("/api/wave/options", headers=headers).status_code == 401


def test_auth_cache_can_be_disabled(monkeypatch):
    monkeypatch.setenv(_auth.AUTH_CACHE_TTL_ENV, "0")
    _auth.invalidate_auth_cache()
    tok = _make_token()
    headers = {"Authorization": f"Bearer {tok}"}

    assert client.get("/api/wave/options", headers=headers).status_code == 200
    _disable_directly(tok)
    # TTL=0 → каждый запрос проверяет БД заново.
    assert client.get("/api/wave/options", headers=headers).status_code == 401
