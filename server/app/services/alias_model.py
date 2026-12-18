"""Микромодель вариантов написания для «спасателя запроса» (только offline).

Модель НЕ участвует в онлайн-резолве: она по уже подтверждённым алиасам
учит частые замены/потери букв и предлагает top-N вариантов написания
для нового промаха. Каждый вариант затем оценивается комитетом CLAP+LLM
(см. query_clap.py). Так модель расширяет пространство кандидатов, а
решение принимается отдельно — исходный поиск не меняется и не тормозит.

Артефакт (счётчики переходов, веса роутера, метрики) лежит в
AppSetting['alias_model'] — его можно посмотреть и поправить из веба.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime as dt
from difflib import SequenceMatcher
from typing import Any

from app.core.logging import get_logger
from app.core.time import utcnow
from app.services.text_tools import norm_key, translit_ru_en

logger = get_logger("alias_model")

MODEL_KEY = "alias_model"
SOURCES = ("alias", "table", "model")
DEFAULT_WEIGHTS = {"alias": 0.45, "table": 0.35, "model": 0.20}
# Переобучение только при накоплении новых пар и не чаще суток.
MIN_NEW_PAIRS = 20
RETRAIN_EVERY_HOURS = 24
# Минимум пар, чтобы вообще пробовать обучение (раньше было 8, и при 7
# подтверждённых парах кнопка «Обучить» молча ничего не делала).
MIN_TRAIN_PAIRS = 4
MAX_BEAM = 32
MAX_EDITS = 2


def empty_model() -> dict[str, Any]:
    return {
        "enabled": False,          # shadow: модель предлагает, но не записывает алиасы
        "trained_at": None,
        "trained_pairs": 0,
        "weights": dict(DEFAULT_WEIGHTS),
        "sub": {},                 # {'a': {'e': 3}}
        "ins": {},                 # {'': {'s': 2}, 'e': {'s': 1}}
        "deletions": {},           # {'e': 4}
        "metrics": {},
        "wins": {s: 0 for s in SOURCES},
        "edits": [],               # ручные правки (аудит)
    }


def get_model(db) -> dict[str, Any]:
    from app.db.models import AppSetting

    row = db.get(AppSetting, MODEL_KEY)
    base = empty_model()
    if row is not None and isinstance(row.value, dict):
        for k, v in row.value.items():
            if k in ("sub", "ins"):
                base[k] = {str(a): dict(b or {}) for a, b in (v or {}).items()}
            elif k == "weights":
                base[k] = {s: float((v or {}).get(s, w)) for s, w in DEFAULT_WEIGHTS.items()}
            else:
                base[k] = v
    return base


def save_model(db, model: dict[str, Any]) -> None:
    from app.db.models import AppSetting

    row = db.get(AppSetting, MODEL_KEY)
    if row is None:
        db.add(AppSetting(key=MODEL_KEY, value=model))
    else:
        row.value = model
    db.commit()


def _learn_pair(model: dict[str, Any], src: str, dst: str) -> None:
    """Посчитать переходы по выравниванию двух транслитерированных строк."""
    sub: dict[str, dict[str, int]] = model["sub"]
    ins: dict[str, dict[str, int]] = model["ins"]
    dele: dict[str, int] = model["deletions"]
    sm = SequenceMatcher(a=src, b=dst, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace":
            for a, b in zip(src[i1:i2], dst[j1:j2]):
                sub.setdefault(a, {})[b] = sub.get(a, {}).get(b, 0) + 1
            # хвост замены, если длины не совпали
            if i2 - i1 > j2 - j1:
                for a in src[i1 + (j2 - j1):i2]:
                    dele[a] = dele.get(a, 0) + 1
            elif j2 - j1 > i2 - i1:
                prev = src[i1 - 1] if i1 else ""
                for b in dst[j1 + (i2 - i1):j2]:
                    ins.setdefault(prev, {})[b] = ins.get(prev, {}).get(b, 0) + 1
        elif tag == "delete":
            for a in src[i1:i2]:
                dele[a] = dele.get(a, 0) + 1
        elif tag == "insert":
            prev = src[i1 - 1] if i1 else ""
            for b in dst[j1:j2]:
                ins.setdefault(prev, {})[b] = ins.get(prev, {}).get(b, 0) + 1


def _confirmed_pairs(db) -> list[tuple[str, str, Any]]:
    """Все пары «как услышали → как правильно» для обучения.

    Берём не только ручные подтверждения: авто-алиасы (из удачных голосовых
    запросов) и вывод из поведения — тоже размеченные примеры. Раньше
    фильтр source == 'confirmed' оставлял модель без данных, хотя алиасы
    уже копились. Дубликаты схлопываем по паре, оставляя самый ранний.
    """
    from app.db.models import QueryAlias

    rows = (db.query(QueryAlias)
            .order_by(QueryAlias.created_at.asc()).all())
    out: list[tuple[str, str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        src = translit_ru_en(norm_key(r.alias))
        dst = translit_ru_en(norm_key(r.target_name))
        if not src or not dst:
            continue
        key = (src, dst)
        if key in seen:
            continue
        seen.add(key)
        out.append((src, dst, r.created_at))
    return out


def _sources_for(src: str, model: dict[str, Any], alias_map: dict[str, str]) -> dict[str, list[str]]:
    """Кандидаты от каждого источника (без обращения к сети и БД)."""
    table = translit_ru_en(src)
    out: dict[str, list[str]] = {
        "alias": [alias_map[src]] if src in alias_map else [],
        "table": [table] if table and table != src else [],
        "model": [],
    }

    # Character beam: замены/удаления/вставки, выученные на подтверждённых парах.
    sub = model.get("sub") or {}
    ins = model.get("ins") or {}
    dele = model.get("deletions") or {}
    beam: dict[str, int] = {src: 0}
    for _ in range(MAX_EDITS):
        nxt: dict[str, int] = dict(beam)
        for text, edits in beam.items():
            if edits >= MAX_EDITS:
                continue
            for i, ch in enumerate(text):
                prev = text[i - 1] if i else ""
                for rep, cnt in sorted((sub.get(ch) or {}).items(),
                                       key=lambda kv: -kv[1])[:3]:
                    cand = text[:i] + rep + text[i + 1:]
                    if len(cand) <= 120:
                        nxt[cand] = nxt.get(cand, 0) + edits + int(cnt)
                if dele.get(ch, 0) > 1 and len(text) > 2:
                    cand = text[:i] + text[i + 1:]
                    nxt[cand] = nxt.get(cand, 0) + edits + 1
                for add, cnt in sorted((ins.get(prev) or {}).items(),
                                       key=lambda kv: -kv[1])[:2]:
                    cand = text[:i] + add + text[i:]
                    if len(cand) <= 120:
                        nxt[cand] = nxt.get(cand, 0) + edits + int(cnt)
        # оставляем лучшие по правдоподобию
        beam = dict(sorted(nxt.items(), key=lambda kv: kv[1])[:MAX_BEAM])
    out["model"] = [t for t in beam if t != src]
    return out


def variants(db, query: str, top_k: int = 5, model: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """top-N вариантов написания + источник + вес роутера. Только offline."""
    m = model or get_model(db)
    src = translit_ru_en(norm_key(query))
    if not src:
        return []
    alias_map: dict[str, str] = {}
    try:
        from app.db.models import QueryAlias

        alias_map = {
            translit_ru_en(norm_key(r.alias)): translit_ru_en(norm_key(r.target_name))
            for r in db.query(QueryAlias).all()
        }
    except Exception:
        pass
    by_source = _sources_for(src, m, alias_map)
    weights = m.get("weights") or DEFAULT_WEIGHTS
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for source in SOURCES:
        for i, text in enumerate(by_source.get(source, [])):
            if not text or text in seen:
                continue
            seen.add(text)
            w = float(weights.get(source, 0.0) or 0.0)
            score = w / (1.0 + 0.35 * i)
            out.append({"text": text, "source": source, "score": round(score, 4)})
    out.sort(key=lambda x: -x["score"])
    return out[: max(1, min(20, int(top_k or 5)))]


def train(db, *, force: bool = False) -> dict[str, Any]:
    """Обучиться на подтверждённых алиасах; честный holdout по времени."""
    model = get_model(db)
    pairs = _confirmed_pairs(db)
    trained_at = str(model.get("trained_at") or "")
    since = None
    if trained_at:
        try:
            since = dt.fromisoformat(trained_at)
        except Exception:
            since = None
    new_count = sum(1 for _, _, when in pairs
                    if (since is None and when) or (since and when and when > since))
    age_h = 999.0
    if trained_at:
        try:
            age_h = (utcnow() - since).total_seconds() / 3600.0
        except Exception:
            pass
    if not force and (new_count < MIN_NEW_PAIRS or age_h < RETRAIN_EVERY_HOURS):
        return {"ok": True, "skipped": True, "new_pairs": new_count,
                "trained_pairs": model.get("trained_pairs", 0)}

    if len(pairs) < MIN_TRAIN_PAIRS:
        return {"ok": False,
                "error": f"мало пар для обучения (нужно ≥{MIN_TRAIN_PAIRS}, есть {len(pairs)})",
                "pairs": len(pairs)}

    split = max(1, int(len(pairs) * 0.8))
    train_pairs, holdout = pairs[:split], pairs[split:]
    fresh = empty_model()
    fresh["weights"] = dict(model.get("weights") or DEFAULT_WEIGHTS)
    fresh["enabled"] = bool(model.get("enabled"))
    fresh["edits"] = list(model.get("edits") or [])
    alias_map: dict[str, str] = {}
    for src, dst, _ in train_pairs:
        alias_map[src] = dst
        _learn_pair(fresh, src, dst)

    wins: Counter = Counter()
    hit = 0
    for src, dst, _ in holdout:
        local_map = dict(alias_map)
        by_source = _sources_for(src, fresh, local_map)
        matched = False
        for source in SOURCES:
            if any(norm_key(v) == norm_key(dst) for v in by_source.get(source, [])):
                wins[source] += 1
                matched = True
                break
        hit += int(matched)
    total = max(1, len(holdout))
    # Сглаживание: ни один источник не обнуляется полностью.
    sw = {s: wins.get(s, 0) + 1.0 for s in SOURCES}
    norm = sum(sw.values())
    fresh["weights"] = {s: round(v / norm, 4) for s, v in sw.items()}
    fresh["trained_at"] = utcnow().isoformat()
    fresh["trained_pairs"] = len(pairs)
    fresh["wins"] = {s: int(wins.get(s, 0)) for s in SOURCES}
    fresh["metrics"] = {
        "holdout": len(holdout), "hit": hit,
        "accuracy": round(hit / total, 4),
        "sub_rules": sum(len(v) for v in fresh["sub"].values()),
        "ins_rules": sum(len(v) for v in fresh["ins"].values()),
        "del_rules": len(fresh["deletions"]),
    }
    save_model(db, fresh)
    return {"ok": True, "skipped": False, "trained_pairs": len(pairs),
            "metrics": fresh["metrics"], "weights": fresh["weights"]}


def state(db) -> dict[str, Any]:
    """Что показывать в админке: артефакт + сколько новых пар ждут обучения."""
    m = get_model(db)
    pairs = _confirmed_pairs(db)
    since = None
    if m.get("trained_at"):
        try:
            since = dt.fromisoformat(str(m["trained_at"]))
        except Exception:
            pass
    new_count = sum(1 for _, _, when in pairs
                    if (since is None and when) or (since and when and when > since))
    try:
        from app.db.models import QueryAlias

        manual_pairs = int(db.query(QueryAlias).filter(
            QueryAlias.source == "confirmed").count())
    except Exception:
        manual_pairs = 0
    return {
        "ok": True, "enabled": bool(m.get("enabled")),
        "trained_at": m.get("trained_at"), "trained_pairs": m.get("trained_pairs", 0),
        "confirmed_pairs": len(pairs), "manual_pairs": manual_pairs,
        "new_pairs": new_count,
        "weights": m.get("weights") or DEFAULT_WEIGHTS,
        "metrics": m.get("metrics") or {}, "wins": m.get("wins") or {},
        "rules": {
            "sub": sum(len(v) for v in (m.get("sub") or {}).values()),
            "ins": sum(len(v) for v in (m.get("ins") or {}).values()),
            "del": len(m.get("deletions") or {}),
        },
        "edits": list(m.get("edits") or [])[-20:],
    }


def _log_edit(model: dict[str, Any], action: str, payload: dict[str, Any]) -> None:
    edits = list(model.get("edits") or [])
    edits.append({"at": utcnow().isoformat(), "action": action, **payload})
    model["edits"] = edits[-50:]


def add_rule(db, src: str, dst: str, *, count: int = 3) -> dict[str, Any]:
    """Ручная правка перехода: 'a' → 'e' (или '<удалить>' / '<вставка>')."""
    model = get_model(db)
    src = str(src or "").strip()[:8]
    dst = str(dst or "").strip()[:8]
    if not src or not dst:
        raise ValueError("нужны src и dst")
    n = max(1, min(50, int(count or 3)))
    if dst in ("∅", "-", "delete"):
        model["deletions"][src] = model["deletions"].get(src, 0) + n
        action = "delete"
    elif src in ("∅", "-", "insert"):
        model["ins"].setdefault("", {})[dst] = model["ins"].get("", {}).get(dst, 0) + n
        action = "insert"
    else:
        model["sub"].setdefault(src, {})[dst] = model["sub"].get(src, {}).get(dst, 0) + n
        action = "replace"
    _log_edit(model, action, {"src": src, "dst": dst, "count": n})
    save_model(db, model)
    return {"ok": True, "action": action, "src": src, "dst": dst}


def remove_rule(db, src: str, dst: str) -> dict[str, Any]:
    model = get_model(db)
    src, dst = str(src or "").strip()[:8], str(dst or "").strip()[:8]
    removed = False
    if src in (model.get("sub") or {}) and dst in model["sub"][src]:
        del model["sub"][src][dst]
        removed = True
    for ctx in (model.get("ins") or {}):
        if dst in model["ins"][ctx]:
            del model["ins"][ctx][dst]
            removed = True
    if src in (model.get("deletions") or {}):
        del model["deletions"][src]
        removed = True
    if removed:
        _log_edit(model, "remove", {"src": src, "dst": dst})
        save_model(db, model)
    return {"ok": True, "removed": removed}


def set_weight(db, source: str, weight: float) -> dict[str, Any]:
    model = get_model(db)
    if source not in SOURCES:
        raise ValueError(f"unknown source: {source}")
    model["weights"][source] = max(0.0, min(1.0, float(weight)))
    _log_edit(model, "weight", {"source": source, "weight": model["weights"][source]})
    save_model(db, model)
    return {"ok": True, "weights": model["weights"]}


def set_enabled(db, enabled: bool) -> dict[str, Any]:
    model = get_model(db)
    model["enabled"] = bool(enabled)
    _log_edit(model, "enabled", {"enabled": bool(enabled)})
    save_model(db, model)
    return {"ok": True, "enabled": bool(model["enabled"])}
