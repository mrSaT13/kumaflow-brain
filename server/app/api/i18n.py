"""Язык сервера и пользовательские переводы.

- `GET /api/i18n/config` и `GET /api/i18n/overrides` — публичные (без токена),
  их читает веб при старте, чтобы выбрать язык по умолчанию и подтянуть
  правки переводов, сделанные админом.
- `PUT /api/i18n/config` / `PUT /api/i18n/overrides` — только админ.

Ключ перевода — тот русский текст, который уже показан в интерфейсе.
Если перевода нет, веб показывает ключ как есть — русский не теряется.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.auth import require_admin
from app.db import get_db
from app.db.models import AppSetting
from app.services.i18n import (DEFAULT_LOCALE, LOCALE_KEY, OVERRIDES_KEY,
                               SUPPORTED, normalize)

public_router = APIRouter()
router = APIRouter(dependencies=[Depends(require_admin)])


def _get(db: Session, key: str) -> dict:
    row = db.get(AppSetting, key)
    if row is None or not isinstance(row.value, dict):
        return {}
    return dict(row.value)


def _set(db: Session, key: str, value: dict) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def _available(db: Session) -> list[str]:
    custom = set(_get(db, OVERRIDES_KEY).keys())
    return sorted(set(SUPPORTED) | {c for c in custom if c})


@public_router.get("/config")
def get_config(db: Session = Depends(get_db)) -> dict:
    """Глобальный язык сервера (дефолт для новых браузеров)."""
    cfg = _get(db, LOCALE_KEY)
    locale = normalize(str(cfg.get("locale") or DEFAULT_LOCALE))
    return {"ok": True, "locale": locale, "available": _available(db)}


@public_router.get("/overrides")
def get_overrides(db: Session = Depends(get_db)) -> dict:
    """Правки переводов, сделанные в админке. Секретом не являются."""
    return {"ok": True, "overrides": _get(db, OVERRIDES_KEY)}


@router.put("/config")
def put_config(payload: dict, db: Session = Depends(get_db)) -> dict:
    locale = normalize(payload.get("locale"))
    if locale not in _available(db):
        raise HTTPException(400, f"unknown locale: {locale}")
    cfg = _get(db, LOCALE_KEY)
    cfg["locale"] = locale
    _set(db, LOCALE_KEY, cfg)
    return {"ok": True, "locale": locale, "available": _available(db)}


@router.put("/overrides")
def put_overrides(payload: dict, db: Session = Depends(get_db)) -> dict:
    """Добавить/исправить переводы: {locale, strings: {ru: local}}."""
    locale = normalize(payload.get("locale"))
    strings = payload.get("strings")
    if not isinstance(strings, dict) or not strings:
        raise HTTPException(400, "strings: nonempty object required")
    clean = {str(k): str(v) for k, v in strings.items() if str(k).strip()}
    all_overrides = _get(db, OVERRIDES_KEY)
    bucket = dict(all_overrides.get(locale) or {})
    bucket.update(clean)
    all_overrides[locale] = bucket
    _set(db, OVERRIDES_KEY, all_overrides)
    return {"ok": True, "locale": locale, "strings": len(clean),
            "available": _available(db)}


@router.delete("/overrides")
def delete_override(payload: dict, db: Session = Depends(get_db)) -> dict:
    """Удалить одну правку: {locale, key}."""
    locale = normalize(payload.get("locale"))
    key = str(payload.get("key") or "")
    all_overrides = _get(db, OVERRIDES_KEY)
    bucket = dict(all_overrides.get(locale) or {})
    if key in bucket:
        del bucket[key]
        if bucket:
            all_overrides[locale] = bucket
        else:
            all_overrides.pop(locale, None)
        _set(db, OVERRIDES_KEY, all_overrides)
    return {"ok": True, "removed": key}
