"""0.5.18: явные ручки вкуса — «больше такого / меньше такого / не в этом вайбе».

Хранятся в `taste_feedback` (user_id, kind, value) с весом:
  +1 за каждое «больше такого», -1 за «меньше такого», кламп [-3, +3].
Волна читает карту на каждом скоринге (кэш в процессе TTL 20с, сбрасывается
при записи) и добавляет небольшой буст/штраф по артисту/жанру/настроению/
CLAP-тегу. Это мягкая настройка поверх банов/дизлайков, а не замена вкуса.
"""
from __future__ import annotations

import threading
import time
from typing import Any

KINDS = ("artist", "genre", "mood", "tag")
MIN_W = -3.0
MAX_W = 3.0
_CACHE_TTL = 20.0
_cache: dict[str, tuple[float, dict[str, dict[str, float]]]] = {}
_lock = threading.Lock()
# Пределы влияния на скор (за единицу веса, макс 3 единицы).
GAIN = {"artist": 0.12, "genre": 0.08, "mood": 0.06, "tag": 0.06}
PENALTY = {"artist": 0.22, "genre": 0.15, "mood": 0.12, "tag": 0.12}


def norm_value(kind: str, value: Any) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    # Все значения нормализуем в lower: волна сравнивает артиста/жанр в
    # нижнем регистре, иначе «Artist Alpha» не находил бы кандидата.
    return s.lower()[:512]


def _norm_map(raw: dict[str, Any]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {k: {} for k in KINDS}
    for kind, vals in (raw or {}).items():
        if kind not in out or not isinstance(vals, dict):
            continue
        for v, w in vals.items():
            try:
                ww = float(w)
            except (TypeError, ValueError):
                continue
            if ww != 0:
                out[kind][norm_value(kind, v)] = ww
    return out


def invalidate(user_id: str | None = None) -> None:
    with _lock:
        if user_id is None:
            _cache.clear()
        else:
            _cache.pop(str(user_id), None)


def get_map(db, user_id: str) -> dict[str, dict[str, float]]:
    uid = str(user_id)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(uid)
        if hit is not None and now - hit[0] < _CACHE_TTL:
            return hit[1]
    raw: dict[str, dict[str, float]] = {k: {} for k in KINDS}
    try:
        from app.db.models import TasteFeedback

        rows = db.query(TasteFeedback).filter(
            TasteFeedback.user_id == uid).all()
        for r in rows:
            kind = str(r.kind or "")
            if kind in raw:
                raw[kind][norm_value(kind, r.value)] = float(r.weight or 0.0)
    except Exception:
        pass
    out = _norm_map(raw)
    with _lock:
        _cache[uid] = (now, out)
    return out


def set_signal(db, user_id: str, kind: str, value: Any, action: str) -> dict[str, Any]:
    """action: more (+1) | less (-1) | clear (0). Возвращает запись и карту."""
    k = str(kind or "").strip().lower()
    if k not in KINDS:
        raise ValueError(f"unknown feedback kind: {kind}")
    act = str(action or "").strip().lower()
    if act not in ("more", "less", "clear"):
        raise ValueError(f"unknown action: {action}")
    val = norm_value(k, value)
    if not val:
        raise ValueError("value required")
    from app.db.models import TasteFeedback

    uid = str(user_id)
    row = db.get(TasteFeedback, (uid, k, val))
    if act == "clear":
        if row is not None:
            db.delete(row)
            db.commit()
        invalidate(uid)
        return {"kind": k, "value": val, "weight": 0.0,
                "feedback": get_map(db, uid)}
    delta = 1.0 if act == "more" else -1.0
    if row is None:
        w = max(MIN_W, min(MAX_W, delta))
        db.add(TasteFeedback(user_id=uid, kind=k, value=val, weight=w))
    else:
        w = max(MIN_W, min(MAX_W, float(row.weight or 0.0) + delta))
        row.weight = w
    db.commit()
    invalidate(uid)
    return {"kind": k, "value": val, "weight": float(w),
            "feedback": get_map(db, uid)}
