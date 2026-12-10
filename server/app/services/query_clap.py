"""CLAP + LLM комитет для «спасателя запроса» — только в фоне.

НЕ участвует в онлайн-резолве. Раз в сутки берёт неразобранные промахи,
сравнивает их (и варианты микромодели) с именами библиотеки через CLAP,
спрашивает LLM и кладёт результат в `ai_suggestions` как доказательства.
При `alias_model.enabled=False` (по умолчанию) НИКАКИХ алиасов не пишет.

Если CLAP-сессия не загружена, `get_text_embedding()` даёт хеш-вектор без
семантики — такой результат в комитет не идёт (только LLM + правила).
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.core.logging import get_logger
from app.services import alias_model
from app.services.text_tools import norm_key, translit_ru_en

logger = get_logger("query_clap")

MAX_NAMES = 600
MAX_MISSES = 12
TOP_K = 3
CLAP_MIN = 0.55
LLM_MIN = 0.70
INDEX_TTL_SEC = 3600
_INDEX: dict[str, Any] = {"ts": 0.0, "names": [], "matrix": None}
_JSON_RE = re.compile(r"\[.*\]", re.DOTALL)


def _parse_array(raw: str) -> list[dict[str, Any]]:
    try:
        m = _JSON_RE.search(raw or "")
        data = json.loads(m.group(0) if m else (raw or "[]"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def _clap_ready() -> bool:
    try:
        from app.services import clap

        if not clap.is_available():
            return False
        # get_text_embedding() молча фолбэчится в хеш — проверяем реальную сессию.
        return clap._get_text_session() is not None and clap._get_tokenizer() is not None
    except Exception:
        return False


def _build_index(db) -> tuple[list[str], Any]:
    """Имена артистов/треков + их CLAP-вектора, кэш в памяти процесса."""
    import time as _time

    import numpy as np

    now = _time.monotonic()
    if _INDEX["matrix"] is not None and now - _INDEX["ts"] < INDEX_TTL_SEC:
        return list(_INDEX["names"]), _INDEX["matrix"]

    from sqlalchemy import func as _func

    from app.db.models import Artist, Track

    names: list[str] = []
    for (name,) in db.query(Artist.name).filter(Artist.name.is_not(None)).all():
        if name and str(name).strip():
            names.append(str(name).strip())
    for (title,) in db.query(Track.title).filter(Track.title.is_not(None)).all():
        if title and str(title).strip():
            names.append(str(title).strip())
    seen: set[str] = set()
    unique = []
    for name in names:
        k = norm_key(name)
        if k and k not in seen:
            seen.add(k)
            unique.append(name[:200])
        if len(unique) >= MAX_NAMES:
            break
    if not unique:
        return [], None

    from app.services import clap

    vecs = []
    for name in unique:
        v = clap.get_text_embedding(translit_ru_en(name))
        if v is None:
            v = clap.get_text_embedding(name)
        vecs.append(v or [0.0] * 512)
    matrix = np.asarray(vecs, dtype=np.float32)
    n = np.linalg.norm(matrix, axis=1, keepdims=True)
    matrix = matrix / np.maximum(n, 1e-9)
    _INDEX.update({"ts": now, "names": unique, "matrix": matrix})
    return unique, matrix


def _top_names(text: str, names: list[str], matrix, top_k: int = TOP_K) -> list[dict[str, Any]]:
    import numpy as np

    from app.services import clap

    if matrix is None or not names:
        return []
    vec = clap.get_text_embedding(translit_ru_en(text)) or clap.get_text_embedding(text)
    if not vec:
        return []
    v = np.asarray(vec, dtype=np.float32)
    n = float(np.linalg.norm(v))
    if n <= 0:
        return []
    scores = matrix @ (v / n)
    idx = np.argsort(-scores)[: max(1, min(len(names), top_k))]
    return [{"name": names[int(i)], "score": round(float(scores[int(i)]), 4)}
            for i in idx]


def _prompt(rows: list[dict[str, Any]]) -> str:
    payload = []
    for r in rows:
        payload.append({
            "query": r["query"],
            "translit": r["translit"],
            "variants": [v["text"] for v in r["variants"][:5]],
            "clap_top": r["clap_top"],
        })
    return (
        "Ты помощник музыкального поиска. Пользователь голосом или с ошибкой "
        "назвал исполнителя или трек. Ниже для каждого запроса: что распознано, "
        "транслит, варианты написания и семантически ближайшие имена из библиотеки "
        "с оценкой CLAP (0..1).\n"
        f"Запросы (JSON): {json.dumps(payload, ensure_ascii=False)}\n"
        "Верни СТРОГО JSON-массив без markdown: "
        '[{"query": "...", "name": "имя из clap_top или вариантов", '
        '"confidence": 0.0-1.0, "why": "почему"}].\n'
        "Правила: по одному элементу на каждый запрос в том же порядке; "
        "выбирай ТОЛЬКО имена из clap_top или вариантов; если ничего не подходит — "
        'name="" и confidence=0; не выдумывай названий.'
    )


def _ask_llm(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    try:
        from app.services import ai

        if not ai.is_configured():
            return {}
        answer = ai.chat(messages=[{"role": "user", "content": _prompt(rows)}],
                         temperature=0.1, max_tokens=1500)
        out = {}
        for item in _parse_array(str(answer or "")):
            q = str(item.get("query") or "")
            if q:
                out[q] = item
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("query_clap LLM failed: {}", e)
        return {}


def run(db, *, limit: int = MAX_MISSES, do_train: bool = True) -> dict[str, Any]:
    """Один пакет разбора. Ничего не меняет в онлайн-поиске.
    """
    from app.db.models import AiSuggestion, QueryMiss

    stats: dict[str, Any] = {"ok": True, "misses": 0, "suggestions": 0,
                             "agree": 0, "clap_ready": _clap_ready(),
                             "model": None}
    if do_train:
        stats["model"] = alias_model.train(db)

    misses = (db.query(QueryMiss)
              .filter(QueryMiss.resolved.is_(False))
              .order_by(QueryMiss.created_at.desc())
              .limit(max(1, min(30, int(limit or MAX_MISSES)))).all())
    if not misses:
        return stats

    model = alias_model.get_model(db)
    names: list[str] = []
    matrix = None
    if stats["clap_ready"]:
        try:
            names, matrix = _build_index(db)
        except Exception as e:  # noqa: BLE001
            logger.warning("query_clap index failed: {}", e)
            stats["clap_ready"] = False

    rows: list[dict[str, Any]] = []
    for miss in misses:
        q = str(miss.query or "").strip()
        if not q:
            continue
        variants = alias_model.variants(db, q, top_k=5, model=model)
        clap_top = []
        if stats["clap_ready"]:
            for text in [q, translit_ru_en(q), *(v["text"] for v in variants[:4])]:
                for hit in _top_names(text, names, matrix):
                    if not any(h["name"] == hit["name"] for h in clap_top):
                        clap_top.append(hit)
            clap_top = sorted(clap_top, key=lambda x: -x["score"])[:TOP_K]
        rows.append({"query": q, "miss": miss, "kind": miss.kind or "artist",
                     "translit": translit_ru_en(q), "variants": variants,
                     "clap_top": clap_top})
    if not rows:
        return stats

    answers = _ask_llm(rows)
    for row in rows:
        q = row["query"]
        # Не дублируем доказательства по тому же запросу.
        exists = (db.query(AiSuggestion.id)
                  .filter(AiSuggestion.query == q,
                          AiSuggestion.source == "clap_llm").first())
        if exists is not None:
            continue
        ans = answers.get(q) or {}
        llm_name = str(ans.get("name") or "").strip()
        try:
            llm_conf = float(ans.get("confidence") or 0.0)
        except Exception:
            llm_conf = 0.0
        clap_names = {h["name"] for h in row["clap_top"]}
        clap_score = float(row["clap_top"][0]["score"]) if row["clap_top"] else 0.0
        agree = bool(
            llm_name and llm_conf >= LLM_MIN and llm_name in clap_names
            and clap_score >= CLAP_MIN
        )
        best_variant = next((v for v in row["variants"] if v["text"] == llm_name), None)
        evidence = [{
            "name": llm_name or (row["clap_top"][0]["name"] if row["clap_top"] else ""),
            "score": round(llm_conf, 4),
            "why": str(ans.get("why") or "")[:300],
            "source": "clap_llm",
            "clap_score": clap_score,
            "clap_top": row["clap_top"],
            "variant": best_variant["text"] if best_variant else "",
            "variant_source": best_variant["source"] if best_variant else "",
            "committee": "agree" if agree else "unsure",
        }]
        db.add(AiSuggestion(user_id=row["miss"].user_id, query=q, kind=row["kind"],
                            suggestions=evidence, source="clap_llm",
                            status="open"))
        stats["suggestions"] += 1
        stats["agree"] += int(agree)

        # Авто-запись выключена по умолчанию (shadow mode). Включается ЯВНО,
        # только после проверки метрик; онлайн-резолвер при этом флаге не меняется.
        if agree and model.get("enabled") and llm_name:
            try:
                from app.services.query_learning import _upsert_alias

                if _upsert_alias(db, q, llm_name, user_id=row["miss"].user_id,
                                 kind=row["kind"], score=llm_conf,
                                 source="clap_llm"):
                    row["miss"].resolved = True
            except Exception as e:  # noqa: BLE001
                logger.warning("clap alias write failed: {}", e)

    try:
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("query_clap save failed: {}", e)
        db.rollback()
    stats["misses"] = len(rows)
    return stats


def probe(db, query: str, top_k: int = 5) -> dict[str, Any]:
    """Ручная проверка в /resolve: варианты + CLAP-топ, без записи в БД."""
    q = str(query or "").strip()
    if not q:
        return {"ok": True, "query": "", "variants": [], "clap_top": []}
    model = alias_model.get_model(db)
    variants = alias_model.variants(db, q, top_k=top_k, model=model)
    clap_top = []
    if _clap_ready():
        try:
            names, matrix = _build_index(db)
            for text in [q, translit_ru_en(q), *(v["text"] for v in variants[:3])]:
                for hit in _top_names(text, names, matrix):
                    if not any(h["name"] == hit["name"] for h in clap_top):
                        clap_top.append(hit)
            clap_top = sorted(clap_top, key=lambda x: -x["score"])[:TOP_K]
        except Exception as e:  # noqa: BLE001
            logger.warning("query_clap probe failed: {}", e)
    return {"ok": True, "query": q, "variants": variants,
            "clap_top": clap_top, "clap_ready": _clap_ready()}
