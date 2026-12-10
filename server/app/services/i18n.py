"""Лёгкая локализация серверных ответов.

Веб использует словари `web/src/locales/*.json` (ключ — русский текст,
значение — перевод); сервер хранит только глобальный язык по умолчанию и
админские оверрайды в `AppSetting`.

Здесь — то, что нужно самому API: понять `Accept-Language` и выбрать
русскую или английскую строку для ошибки/подсказки. Нет зависимости от
фронтенда и от БД — работает даже если настройки ещё не прочитаны.
"""
from __future__ import annotations

from typing import Any

DEFAULT_LOCALE = "ru"
SUPPORTED = ("ru", "en")

# Ключи AppSetting.
LOCALE_KEY = "i18n:locale"
OVERRIDES_KEY = "i18n:overrides"


def normalize(locale: str | None) -> str:
    """'en-US,en;q=0.9' -> 'en'; всё неизвестное -> 'ru'."""
    raw = str(locale or "").strip().lower()
    if not raw:
        return DEFAULT_LOCALE
    first = raw.split(",", 1)[0].split(";", 1)[0].strip()
    base = first.split("-", 1)[0]
    return base if base in SUPPORTED else DEFAULT_LOCALE


def locale_of(request: Any) -> str:
    """Язык запроса: Accept-Language (клиент) с фолбеком на 'ru'."""
    try:
        header = request.headers.get("accept-language", "")
    except Exception:
        header = ""
    return normalize(header)


def msg(request: Any, ru: str, en: str) -> str:
    """Одна строка ответа на языке запроса."""
    return en if locale_of(request) == "en" else ru
