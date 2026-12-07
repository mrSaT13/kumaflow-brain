from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import AppSetting, MediaServer


def _norm_url(u: str | None) -> str:
    if not u:
        return ""
    u = u.strip().rstrip("/")
    if not u.startswith("http"):
        u = "http://" + u
    return u


def get_media_server_config(db: Session, *, include_secrets: bool = True) -> dict[str, Any]:
    """Сначала пробуем AppSetting.media_server, иначе fallback на .env.

    По умолчанию возвращает секреты (для внутреннего использования).
    Для ответов API передавай include_secrets=False — вернёт has_password/has_token.
    """
    row = db.get(AppSetting, "media_server")
    if row and isinstance(row.value, dict) and row.value.get("url"):
        v = row.value
        cfg = {
            "type": (v.get("type") or "navidrome").strip().lower(),
            "url": _norm_url(v.get("url")),
            "user": (v.get("user") or "").strip(),
            "password": v.get("password") or "",
            "token": (v.get("token") or "").strip(),
        }
    else:
        s = get_settings()
        cfg = {
            "type": (s.media_server_type or "navidrome").strip().lower(),
            "url": _norm_url(s.navidrome_url),
            "user": (s.navidrome_user or "").strip(),
            "password": s.navidrome_password or "",
            "token": "",
        }
    if include_secrets:
        return cfg
    return {
        "type": cfg["type"],
        "url": cfg["url"],
        "user": cfg["user"],
        "has_password": bool(cfg.get("password")),
        "has_token": bool(cfg.get("token")),
    }


def _clear_flag(payload: dict[str, Any], key: str) -> bool:
    """Read a boolean clear flag from JSON or form-like string values."""
    value = payload.get(key)
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


def save_media_server_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    existing = get_media_server_config(db, include_secrets=True)
    password = payload.get("password")
    token = payload.get("token")
    clear_token = _clear_flag(payload, "clear_token")
    value = {
        "type": (payload.get("type") or "navidrome").strip().lower(),
        "url": _norm_url(payload.get("url")),
        "user": (payload.get("user") or "").strip(),
        # Пустое значение = оставить прежний секрет (маскировка в API).
        # clear_token даёт явный способ удалить сохранённый apiKey и перейти
        # на логин/пароль — пустое поле само по себе ничего не очищает.
        "password": password if isinstance(password, str) and password else existing.get("password") or "",
        "token": "" if clear_token else (
            token.strip() if isinstance(token, str) and token.strip() else existing.get("token") or ""
        ),
    }
    row = db.get(AppSetting, "media_server")
    if row is None:
        row = AppSetting(key="media_server", value=value)
        db.add(row)
    else:
        row.value = value
    db.flush()
    # также заводим/обновляем строку в media_servers
    ensure_media_server_row(db, value)
    db.commit()
    return get_media_server_config(db, include_secrets=False)


def is_real_config(cfg: dict[str, str]) -> bool:
    """Настроен ли реальный сервер (а не заглушка localhost)."""
    url = (cfg.get("url") or "").strip()
    return bool(url) and url not in ("http://localhost", "https://localhost")

def build_subsonic_auth(cfg: dict[str, Any]):
    """Создать SubsonicAuth из конфига (password или OpenSubsonic apiKey/token)."""
    from app.services.navidrome.client import SubsonicAuth

    return SubsonicAuth(
        user=(cfg.get("user") or "").strip(),
        password=(cfg.get("password") or ""),
        api_key=(cfg.get("token") or cfg.get("api_key") or ""),
    )


def resolve_active_server(db: Session) -> MediaServer:
    """Активный сервер для всех операций: реальный из настроек или демо.

    Заменяет прямое использование ensure_demo_server в API: если пользователь
    настроил Navidrome в веб-UI — работаем с ним, иначе с демо-сервером.
    """
    from app.services.demo import ensure_demo_server

    cfg = get_media_server_config(db)
    if is_real_config(cfg):
        return ensure_media_server_row(db, cfg)
    return ensure_demo_server(db)


def ensure_media_server_row(db: Session, cfg: dict[str, str] | None = None) -> MediaServer:
    if cfg is None:
        cfg = get_media_server_config(db)
    url = cfg.get("url") or ""
    # ищем по url
    existing = None
    if url:
        existing = db.query(MediaServer).filter(MediaServer.url == url).first()
    if existing is None:
        # пробуем по типу demo если url пустой
        existing = db.query(MediaServer).filter(MediaServer.type == cfg.get("type", "navidrome")).first()
    if existing:
        existing.type = cfg.get("type") or existing.type
        existing.url = url or existing.url
        existing.name = cfg.get("type", "navidrome").title()
        existing.enabled = True
        db.flush()
        return existing
    row = MediaServer(
        id=str(uuid.uuid4()),
        type=cfg.get("type") or "navidrome",
        name=(cfg.get("type") or "navidrome").title(),
        url=url or "http://localhost",
        enabled=True,
    )
    db.add(row)
    db.flush()
    return row
