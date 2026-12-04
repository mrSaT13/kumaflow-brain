"""Настройки ИИ, хранимые в БД (редактируются из веб-UI).

Приоритет: значения из БД (AppSetting.ai) перекрывают env-переменные.
Так провайдера/модель/ключи можно менять без перезапуска и без правок compose.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import AppSetting


_DEFAULTS: dict[str, Any] = {
    "provider": "",
    "model": "",
    "openai_api_key": "",
    "openai_server_url": "",
    "ollama_server_url": "",
    "ollama_cloud_api_key": "",
    "gemini_api_key": "",
    "mistral_api_key": "",
    "opencode_server_url": "",
    "opencode_chat_url": "",
    "opencode_api_key": "",
    "lmstudio_server_url": "",
    "lmstudio_api_key": "",
}


def get_ai_config(db: Session) -> dict[str, Any]:
    """Сохранённые в БД настройки ИИ (пусто — значит используются env)."""
    row = db.get(AppSetting, "ai")
    saved = dict(row.value) if row and isinstance(row.value, dict) else {}
    out = dict(_DEFAULTS)
    for k in out:
        v = saved.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


_SECRET_KEYS = {"openai_api_key", "ollama_cloud_api_key", "gemini_api_key", "mistral_api_key", "opencode_api_key", "lmstudio_api_key"}


def save_ai_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    existing = get_ai_config(db)
    value: dict[str, Any] = {}
    for k in _DEFAULTS:
        incoming = str(payload.get(k) or "").strip()
        if k in _SECRET_KEYS and not incoming:
            # Пустое значение = оставить прежний секрет (маскировка в API).
            value[k] = existing.get(k) or ""
        else:
            value[k] = incoming
    # provider нормализуем к верхнему регистру
    value["provider"] = value["provider"].upper()
    row = db.get(AppSetting, "ai")
    if row is None:
        row = AppSetting(key="ai", value=value)
        db.add(row)
    else:
        row.value = value
    db.commit()
    return value


def effective_ai() -> dict[str, Any]:
    """Итоговый конфиг ИИ: БД поверх env. Не падает без БД (fallback на env)."""
    s = get_settings()
    eff = {
        "provider": (s.ai_provider or "NONE").upper(),
        "model": "",
        "openai_api_key": s.openai_api_key or "",
        "openai_server_url": s.openai_server_url or "",
        "ollama_server_url": s.ollama_server_url or "",
        "ollama_model": s.ollama_model_name or "",
        "ollama_cloud_api_key": s.ollama_cloud_api_key or "",
        "ollama_cloud_model": s.ollama_cloud_model or "",
        "gemini_api_key": s.gemini_api_key or "",
        "mistral_api_key": s.mistral_api_key or "",
        "opencode_server_url": s.opencode_server_url or "",
        "opencode_chat_url": s.opencode_chat_url or "",
        "opencode_api_key": s.opencode_api_key or "",
        "lmstudio_server_url": s.lmstudio_server_url or "",
        "lmstudio_model": s.lmstudio_model_name or "",
        "lmstudio_api_key": s.lmstudio_api_key or "",
    }
    try:
        from app.db.database import session_scope

        with session_scope() as db:
            saved = get_ai_config(db)
        if saved.get("provider"):
            eff["provider"] = saved["provider"]
        if saved.get("model"):
            # явная модель из UI перекрывает модель провайдера по умолчанию
            eff["model"] = saved["model"]
            eff["ollama_model"] = saved["model"]
            eff["ollama_cloud_model"] = saved["model"]
            eff["lmstudio_model"] = saved["model"]
        for k in ("openai_api_key", "openai_server_url", "ollama_server_url",
                  "ollama_cloud_api_key", "gemini_api_key", "mistral_api_key",
                  "opencode_server_url", "opencode_chat_url", "opencode_api_key",
                  "lmstudio_server_url", "lmstudio_api_key"):
            if saved.get(k):
                eff[k] = saved[k]
        if not eff["model"]:
            eff["model"] = (
                eff["ollama_cloud_model"] if eff["provider"] == "OLLAMA_CLOUD"
                else eff["ollama_model"] if eff["provider"] == "OLLAMA"
                else eff["lmstudio_model"] if eff["provider"] == "LMSTUDIO"
                else ""
            )
    except Exception:
        pass
    return eff
