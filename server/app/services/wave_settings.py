"""Общие настройки «Моей волны»: одна волна на всех устройствах.

Пилюли (mood/activity/characteristic/language), выбранные на любом плеере,
хранятся в таблице wave_settings (user_id PK) — остальные устройства
подхватывают их при старте. Сброс на одном (PUT {} / DELETE) виден всем:
version растёт, очередь перестраивается следующей докруткой.

Семантика слияния с запросом waveContinue:
  - ключ ЕСТЬ в запросе (хоть пустой) — побеждает запрос, только на этот раз;
  - ключа НЕТ — подставляется stored. Пустой выбор («авто») в запросе
    НЕ тянет stored-пилюлю: «авто» значит «авто» именно здесь.
PUT пишет stored (merge; пустая строка стирает пилюлю).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

KEYS = ("mood", "activity", "characteristic", "language", "country")
_MAX_LEN = 64

# Внешние клиенты (колонка / Rotor-совместимые) могут слать канонические
# сиды Яндекса вместо наших ключей. Приводим их к тем же четырём пилюлям:
# в БД по-прежнему хранятся только canonical KEYS, схема не меняется.
_INPUT_KEY_ALIASES = {
    "settingdiversity": "characteristic",
    "settingmoodenergy": "mood",
    "settinglanguage": "language",
}


def canonical_input(settings: dict | None) -> dict:
    """Ключи запроса -> канон. Известные setting* мапятся, остальные не трогаем.

    Неизвестные значения НЕ отбрасываются: живой каталог mood'ов динамический,
    а лишние ключи ниже отрезаются циклом по KEYS. Никаких запросов в БД нет.
    """
    out: dict = {}
    for k, v in (settings or {}).items():
        key = str(k or "").strip()
        out[_INPUT_KEY_ALIASES.get(key.lower(), key)] = v
    return out

# Канонические коды KumaFlow для пилюль, которые приходят из других плееров.
# Неизвестные значения остаются как есть: волна не должна ломаться.
ALIASES: dict[str, dict[str, str]] = {
    "mood": {
        # Yandex settingMoodEnergy
        "active": "energetic",
        "fun": "happy",
        "all": "",
        # русские/старые forms
        "бодрое": "energetic",
        "весёлое": "happy",
        "веселое": "happy",
        "спокойное": "calm",
        "грустное": "sad",
    },
    "activity": {
        "wake-up": "wakeup",
        "fall-asleep": "sleep",
        "просыпаюсь": "wakeup",
        "засыпаю": "sleep",
    },
    "characteristic": {
        # Yandex settingDiversity
        "discover": "unfamiliar",
        "default": "",
        "all": "",
        "любимое": "favorite",
        "незнакомое": "unfamiliar",
        "популярное": "popular",
    },
    "language": {
        # Yandex settingLanguage
        "russian": "ru",
        "not-russian": "foreign",
        "without-words": "instrumental",
        "any": "",
        "all": "",
        "default": "",
        "русский": "ru",
        "иностранный": "foreign",
        "без слов": "instrumental",
    },
    "country": {},
}


def _norm(v: Any) -> str:
    return str(v or "").strip()[:_MAX_LEN]


def normalize_setting(key: str, value: Any) -> str:
    """Trim + alias -> canonical KumaFlow code. Empty means explicit auto/no filter."""
    s = _norm(value)
    if not s:
        return ""
    s = s.lower().replace("ё", "е")
    return ALIASES.get(str(key), {}).get(s, s)


def _shape(row) -> dict:
    upd = getattr(row, "updated_at", None) if row is not None else None
    try:
        upd_s = upd.isoformat() + "Z" if upd else None
    except Exception:
        upd_s = None
    return {
        "settings": dict(getattr(row, "settings", None) or {}) if row is not None else {},
        "version": int(getattr(row, "version", 1) or 1) if row is not None else 1,
        "updated_at": upd_s,
    }


def get_settings(db, user_id: str) -> dict:
    """Прочитать общие настройки (пусто + version 1, если не заданы)."""
    from app.db.models import WaveSettings as _WS

    row = db.get(_WS, str(user_id))
    return _shape(row)


def save_settings(db, user_id: str, patch: dict | None) -> dict:
    """Merge-патч stored-настроек. Пустая строка стирает пилюлю.
    Пустой патч ({} / None) — полный сброс: все пилюли сняты."""
    from app.db.models import WaveSettings as _WS

    patch = canonical_input(patch)
    row = db.get(_WS, str(user_id))
    if row is None:
        row = _WS(user_id=str(user_id), settings={}, version=1)
        db.add(row)
    if not patch:
        cur: dict = {}
    else:
        cur = dict(row.settings or {})
        for k in KEYS:
            if k in patch:
                v = normalize_setting(k, patch.get(k))
                if v:
                    cur[k] = v
                else:
                    cur.pop(k, None)
    row.settings = cur
    row.version = int(row.version or 1) + 1
    row.updated_at = datetime.utcnow()
    db.commit()
    return _shape(row)


def reset_settings(db, user_id: str) -> dict:
    """Полный сброс (как PUT {}): все пилюли сняты, version растёт."""
    return save_settings(db, user_id, {})


def touch_settings(db, user_id: str) -> dict:
    """Поднять version без изменения настроек (сигнал клиентам: пересобрать волну)."""
    from app.db.models import WaveSettings as _WS

    row = db.get(_WS, str(user_id))
    if row is None:
        row = _WS(user_id=str(user_id), settings={}, version=1)
        db.add(row)
    row.version = int(row.version or 1) + 1
    row.updated_at = datetime.utcnow()
    db.commit()
    return _shape(row)


def effective_settings(db, user_id: str, request_settings: dict | None) -> dict:
    """Итоговые настройки для одного waveContinue: stored + override запроса."""
    stored = get_settings(db, user_id)["settings"]
    eff = {k: normalize_setting(k, v) for k, v in stored.items() if k in KEYS}
    eff = {k: v for k, v in eff.items() if v}
    request_settings = canonical_input(request_settings)
    if isinstance(request_settings, dict):
        for k in KEYS:
            if k in request_settings:
                v = normalize_setting(k, request_settings.get(k))
                if v:
                    eff[k] = v
                else:
                    eff.pop(k, None)
    return eff


def settings_delta(db, user_id: str, request_settings: dict | None) -> dict:
    """Effective settings + explicit per-request changes vs stored pills."""
    stored = get_settings(db, user_id)["settings"]
    request_settings = canonical_input(request_settings)
    effective = effective_settings(db, user_id, request_settings)
    changed_keys: list[str] = []
    if isinstance(request_settings, dict):
        for k in KEYS:
            if k not in request_settings:
                continue
            wanted = normalize_setting(k, request_settings.get(k))
            if wanted != (stored.get(k) or ""):
                changed_keys.append(k)
    return {
        "settings": effective,
        "stored": stored,
        "changed_keys": changed_keys,
        "settings_changed": bool(changed_keys),
        "version": int(get_settings(db, user_id)["version"]),
    }
