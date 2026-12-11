"""FCM push (HTTP v1) с шифрованием service account и тумблерами по типам.

Ключ Firebase Admin хранится в AppSetting `push_fcm` в зашифрованном виде
(тот же Fernet-ключ, что и у taste vault). Токены устройств — отдельными
записями `push_tokens:<user_id>`.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.logging import get_logger

logger = get_logger("push_fcm")

CONFIG_KEY = "push_fcm"
TOKENS_PREFIX = "push_tokens:"

# Категории, которые пользователь включает/выключает в вебе.
DEFAULT_KINDS = {
    "discovery": True,
    "year": True,
    "playlists": True,
    "drift": True,
    "system": True,
}

_KIND_LABELS = {
    "discovery": "Новинки от артистов",
    "year": "Итоги года",
    "playlists": "Готовые плейлисты",
    "drift": "Дрейф вкуса",
    "system": "Служебные",
}

_token_cache: dict[str, Any] = {"token": "", "exp": 0.0, "key": ""}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(db, key: str):
    from app.db.models import AppSetting

    return db.get(AppSetting, key)


def _get_value(db, key: str) -> dict:
    row = _row(db, key)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def _set_value(db, key: str, value: dict) -> None:
    from app.db.models import AppSetting

    row = _row(db, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def _encrypt_json(payload: dict) -> str:
    from app.services import vault

    # Ключ сейфа создаётся сам при первом использовании (как для паролей).
    vault.ensure_vault_key()
    raw = json.dumps(payload, ensure_ascii=False)
    return base64.b64encode(vault.encrypt_password(raw)).decode("ascii")


def _decrypt_json(blob: str) -> dict:
    from app.services import vault

    raw = vault.decrypt_password(base64.b64decode(blob.encode("ascii")))
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("service account is not a JSON object")
    return data


def get_config(db, include_secret: bool = False) -> dict:
    cfg = _get_value(db, CONFIG_KEY)
    out: dict[str, Any] = {
        "ok": True,
        "enabled": bool(cfg.get("enabled", False)),
        "project_id": cfg.get("project_id", ""),
        "client_email": cfg.get("client_email", ""),
        "configured": bool(cfg.get("service_account_enc")),
        "kinds": {**DEFAULT_KINDS, **(cfg.get("kinds") or {})},
        "kind_labels": _KIND_LABELS,
        "updated_at": cfg.get("updated_at"),
    }
    if include_secret and cfg.get("service_account_enc"):
        try:
            out["service_account"] = _decrypt_json(cfg["service_account_enc"])
        except Exception as exc:  # noqa: BLE001
            out["secret_error"] = str(exc)
    return out


def save_config(db, payload: dict) -> dict:
    cfg = _get_value(db, CONFIG_KEY)
    kinds = {**DEFAULT_KINDS, **(cfg.get("kinds") or {})}
    incoming_kinds = payload.get("kinds")
    if isinstance(incoming_kinds, dict):
        for key in DEFAULT_KINDS:
            if key in incoming_kinds:
                kinds[key] = bool(incoming_kinds[key])

    if "enabled" in payload:
        cfg["enabled"] = bool(payload.get("enabled"))
    if "project_id" in payload:
        cfg["project_id"] = str(payload.get("project_id") or "").strip()
    raw_sa = payload.get("service_account")
    if isinstance(raw_sa, dict):
        raw_sa = json.dumps(raw_sa, ensure_ascii=False)
    if isinstance(raw_sa, str) and raw_sa.strip():
        try:
            sa = json.loads(raw_sa)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"service account JSON: {exc}") from exc
        if not sa.get("client_email") or not sa.get("private_key"):
            raise ValueError("service account JSON: нужны client_email и private_key")
        cfg["service_account_enc"] = _encrypt_json(sa)
        cfg["client_email"] = str(sa.get("client_email") or "")
        cfg["project_id"] = str(
            payload.get("project_id")
            or sa.get("project_id")
            or cfg.get("project_id")
            or ""
        ).strip()
        cfg["enabled"] = bool(payload.get("enabled", True))
    cfg["kinds"] = kinds
    cfg["updated_at"] = _now()
    _set_value(db, CONFIG_KEY, cfg)
    return get_config(db)


def _get_account(db) -> dict | None:
    cfg = _get_value(db, CONFIG_KEY)
    if not cfg.get("service_account_enc"):
        return None
    try:
        return _decrypt_json(cfg["service_account_enc"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("push: cannot decrypt service account: {}", exc)
        return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _access_token(account: dict) -> str:
    now = int(time.time())
    cache_key = f"{account.get('client_email')}|{account.get('project_id')}"
    if (_token_cache.get("token")
            and _token_cache.get("key") == cache_key
            and _token_cache.get("exp", 0) > now + 60):
        return str(_token_cache["token"])

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": account["client_email"],
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": account.get("token_uri") or "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = f"{_b64url(json.dumps(header).encode())}." \
                    f"{_b64url(json.dumps(claims).encode())}"
    key = serialization.load_pem_private_key(
        account["private_key"].encode("utf-8"), password=None)
    signature = key.sign(signing_input.encode("ascii"),
                         padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{signing_input}.{_b64url(signature)}"
    token_uri = account.get("token_uri") or "https://oauth2.googleapis.com/token"
    resp = httpx.post(
        token_uri,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
              "assertion": assertion},
        timeout=15,
    )
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("FCM: no access_token")
    _token_cache.update(token=token, exp=now + 3500, key=cache_key)
    return str(token)


def kind_of(kind: str, link: str | None, meta: dict | None,
            title: str = "") -> str:
    link = link or ""
    meta = meta or {}
    if link.startswith("/year") or meta.get("route") == "wrapped":
        return "year"
    if link.startswith("/playlists") or "плейлист" in title.lower() \
            or "playlist" in title.lower():
        return "playlists"
    if kind == "discovery":
        return "discovery"
    if kind == "drift":
        return "drift"
    return "system"


def _message(token: str, title: str, body: str | None,
             data: dict[str, Any] | None) -> dict:
    payload = {
        "message": {
            "token": token,
            "notification": {"title": title, "body": body or ""},
            "data": {str(k): str(v) for k, v in (data or {}).items()},
            "android": {
                "priority": "high",
                "notification": {
                    "channel_id": "kumaflow_push",
                    "icon": "ic_stat_sync",
                    "sound": "default",
                },
            },
        }
    }
    return payload


def _send_one(account: dict, token: str, title: str, body: str | None,
              data: dict[str, Any] | None) -> tuple[bool, str]:
    project = (account.get("project_id") or "").strip()
    if not project:
        return False, "project_id не задан"
    url = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
    try:
        access = _access_token(account)
        resp = httpx.post(
            url,
            headers={"Authorization": f"Bearer {access}"},
            json=_message(token, title, body, data),
            timeout=15,
        )
        if resp.status_code == 200:
            return True, "ok"
        return False, f"HTTP {resp.status_code}: {resp.text[:300]}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def list_tokens(db, user_id: str) -> list[dict]:
    value = _get_value(db, f"{TOKENS_PREFIX}{user_id}")
    items = value.get("items")
    return [dict(x) for x in items] if isinstance(items, list) else []


def register_token(db, user_id: str, token: str, platform: str = "android",
                   device: str = "") -> dict:
    token = (token or "").strip()
    if not token:
        raise ValueError("empty token")
    key = f"{TOKENS_PREFIX}{user_id}"
    value = _get_value(db, key)
    items = value.get("items")
    items = [dict(x) for x in items] if isinstance(items, list) else []
    now = _now()
    found = False
    for item in items:
        if item.get("token") == token:
            item.update(platform=platform, device=device, updated_at=now)
            found = True
            break
    if not found:
        items.append({"token": token, "platform": platform,
                      "device": device, "created_at": now, "updated_at": now})
    value["items"] = items[-20:]
    value["updated_at"] = now
    _set_value(db, key, value)
    return {"ok": True, "count": len(value["items"])}


def remove_token(db, user_id: str, token: str) -> dict:
    key = f"{TOKENS_PREFIX}{user_id}"
    value = _get_value(db, key)
    items = value.get("items")
    items = [dict(x) for x in items] if isinstance(items, list) else []
    items = [x for x in items if x.get("token") != token]
    value["items"] = items
    value["updated_at"] = _now()
    _set_value(db, key, value)
    return {"ok": True, "count": len(items)}


def send_test(db, *, user_id: str | None = None, token: str | None = None,
              title: str = "KumaFlow: тестовый push",
              body: str = "Если ты это видишь — FCM настроен.",
              data: dict[str, Any] | None = None) -> dict:
    cfg = get_config(db)
    if not cfg.get("enabled"):
        return {"ok": False, "error": "push выключен"}
    account = _get_account(db)
    if account is None:
        return {"ok": False, "error": "service account не задан/не расшифрован"}
    tokens: list[str] = []
    if token:
        tokens = [token.strip()]
    elif user_id:
        tokens = [x.get("token", "") for x in list_tokens(db, user_id)]
    else:
        # все токены всех пользователей (админский тест)
        from app.db.models import AppSetting
        for row in db.query(AppSetting).filter(
                AppSetting.key.like(f"{TOKENS_PREFIX}%")).all():
            val = row.value if isinstance(row.value, dict) else {}
            for item in (val.get("items") or []):
                if isinstance(item, dict) and item.get("token"):
                    tokens.append(str(item["token"]))
    tokens = [t for t in tokens if t]
    if not tokens:
        return {"ok": False, "error": "нет зарегистрированных устройств"}
    results = [_send_one(account, t, title, body, data) for t in tokens]
    ok = sum(1 for r in results if r[0])
    return {"ok": ok > 0, "sent": ok, "failed": len(results) - ok,
            "results": [{"ok": r[0], "error": r[1]} for r in results[:20]]}


def notify_push(db, *, user_id: str | None, kind: str, title: str,
                body: str | None, link: str | None, meta: dict | None) -> None:
    """Вызывается из notify(): читает настройки/токены и шлёт push в фоне."""
    if not user_id:
        return  # глобальные уведомления не пушим без адресата
    try:
        cfg = _get_value(db, CONFIG_KEY)
        if not cfg.get("enabled") or not cfg.get("service_account_enc"):
            return
        category = kind_of(kind, link, meta, title)
        kinds = {**DEFAULT_KINDS, **(cfg.get("kinds") or {})}
        if not kinds.get(category, False):
            return
        account = _get_account(db)
        if account is None:
            return
        tokens = [x.get("token", "") for x in list_tokens(db, str(user_id))]
        tokens = [t for t in tokens if t]
        if not tokens:
            return
        data: dict[str, Any] = {"route": "notifications", "kind": kind}
        if category == "year":
            data = {"route": "wrapped"}
            year = (meta or {}).get("year")
            if year:
                data["year"] = year
            elif link and "year=" in link:
                data["year"] = link.split("year=", 1)[1][:4]
        elif category == "playlists":
            data = {"route": "playlists"}
        elif category == "discovery":
            data = {"route": "notifications", "kind": "discovery"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("push: prepare failed: {}", exc)
        return

    def _worker() -> None:
        for token in tokens:
            ok, err = _send_one(account, token, title, body, data)
            if not ok:
                logger.info("push {} failed: {}", token[:12], err)

    threading.Thread(target=_worker, daemon=True,
                     name="kumaflow-fcm-push").start()
