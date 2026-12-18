"""API «спасателя запроса»: исправляем то, как голос услышали.

Сценарий: колонка/микрофон услышал «Эминем», ASR написал кириллицей, обычный
поиск не нашёл. Клиент шлёт сюда то, что распознал, — мозг отдаёт кандидатов
и, если уверен, сразу «правильное» имя.

Контракт:
  POST /api/resolve/query
      {"q": "Эминем", "kind": "artist", "top_k": 5, "source": "voice",
       "learn": true}
    → {"ok": true, "query", "best": {...}|null, "candidates": [...],
       "reason", "confident": bool}

  POST /api/resolve/confirm
      {"q": "Эминем", "name": "Eminem", "kind": "artist"}
    → мозг запоминает соответствие навсегда (подтверждение юзера).

  GET /api/resolve/aliases  → что мозг уже выучил.
  GET /api/resolve/misses   → где мозг пока спотыкается (неразобранные промахи).

Авторизация — общая мозговая (require_brain_auth), как у остальных клиентских
эндпоинтов. user_id берётся из токена; для открытой LAN можно передать явно.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.auth import require_admin, require_brain_auth
from app.core.time import utcnow
from app.db import get_db
from app.services.text_tools import norm_key

router = APIRouter(dependencies=[Depends(require_brain_auth)])


def _owner(request: Request, explicit: str | None = None) -> str | None:
    """Владелец запроса: из токена, иначе явный user_id (открытая LAN)."""
    info = getattr(request.state, "brain_token", None) or {}
    owner = info.get("owner_user_id")
    if owner:
        return str(owner)
    if explicit:
        return str(explicit)
    return None


@router.post("/query")
async def resolve_query(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Строка на входе → кандидаты на выходе.

    kind: artist | track | any (any — ищем и там, и там, но score один и тот же).
    learn: true (по умолчанию) — если ничего не нашлось, мозг запомнит промах
    и позже попробует догадаться сам.
    """
    from app.services import query_learning as _ql
    from app.services.query_resolver import is_confident, resolve as _resolve

    if not isinstance(payload, dict):
        payload = {}
    q = str(payload.get("q") or payload.get("query") or "").strip()
    kind = str(payload.get("kind") or "artist").strip().lower()
    if kind not in ("artist", "track", "any"):
        kind = "artist"
    try:
        top_k = int(payload.get("top_k") or payload.get("n") or 5)
    except Exception:
        top_k = 5
    source = str(payload.get("source") or "voice").strip() or "voice"
    learn = payload.get("learn", True)
    uid = _owner(request, payload.get("user_id"))

    if not q:
        return {"ok": True, "query": "", "best": None, "candidates": [],
                "reason": "пусто", "confident": False}

    res = _resolve(q, db, user_id=uid, kind=kind, top_k=top_k)

    # Не нашли уверенно — спросим ещё и Яндекс.Музыку (внешний каталог).
    if not is_confident(res):
        try:
            from app.services.yandex_music.client import search_artists

            ym = await search_artists(db, q, limit=top_k)
            names = [str(a.get("name") or "") for a in ym if a.get("name")]
            if names:
                res = _resolve(q, db, user_id=uid, kind=kind, top_k=top_k,
                               extra_names=names)
        except Exception:
            pass

    confident = is_confident(res)
    res["confident"] = confident

    # Журналируем ЛЮБОЙ запрос: удачный тоже нужен (иначе «скиндред» →
    # Skindred терялся и микромодель не училась). Уверенный ответ с другим
    # написанием закрепляется алиасом; промах — сырьё для самообучения.
    try:
        _ql.note_hit(db, q, res, user_id=uid, kind=kind, source=source)
        if not confident and learn:
            _ql.note_miss(db, q, user_id=uid, kind=kind, source=source)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return res


@router.post("/confirm")
def resolve_confirm(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Юзер подтвердил: «да, это Eminem» — запоминаем навсегда."""
    from app.services.query_learning import confirm_alias

    if not isinstance(payload, dict):
        payload = {}
    q = str(payload.get("q") or payload.get("query") or "").strip()
    name = str(payload.get("name") or payload.get("target") or "").strip()
    kind = str(payload.get("kind") or "artist").strip().lower() or "artist"
    uid = _owner(request, payload.get("user_id"))
    if not q or not name:
        return {"ok": False, "error": "нужны q и name"}
    out = confirm_alias(db, q, name, user_id=uid, kind=kind,
                        external_id=payload.get("external_id"))
    return out


@router.post("/suggest")
def resolve_suggest(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Спросить ИИ: что я имел в виду? (разовый запрос, не крон)

    Модель получает список названий из библиотеки и предлагает варианты;
    она не выдумывает id — резолв идёт по нашим названиям.
    """
    from app.services.query_ai import suggest

    if not isinstance(payload, dict):
        payload = {}
    q = str(payload.get("q") or payload.get("query") or "").strip()
    kind = str(payload.get("kind") or "artist").strip().lower()
    if kind not in ("artist", "track", "album", "any"):
        kind = "artist"
    uid = _owner(request, payload.get("user_id"))
    if not q:
        return {"ok": True, "query": "", "suggestions": [], "reason": "пусто"}
    try:
        top_k = int(payload.get("top_k") or 3)
    except Exception:
        top_k = 3
    suggestions = suggest(db, q, kind=kind, top_k=top_k, user_id=uid)
    return {"ok": True, "query": q, "kind": kind, "suggestions": suggestions,
            "reason": "есть варианты" if suggestions else "ИИ не нашёл вариантов"}


@router.get("/suggestions")
def resolve_suggestions(request: Request, db: Session = Depends(get_db),
                        user_id: str | None = None, limit: int = 50,
                        status: str = "open"):
    """Предложения ИИ, ждущие твоего решения.

    Старые мусорные записи (confidence=0, когда модель промолчала, а в имя
    подставлялся случайный CLAP-сосед) отфильтровываются: показываем только
    варианты с осмысленной уверенностью.
    """
    from app.db.models import AiSuggestion

    uid = _owner(request, user_id)
    try:
        q = db.query(AiSuggestion)
        if uid:
            q = q.filter((AiSuggestion.user_id == uid) | (AiSuggestion.user_id.is_(None)))
        if status and status != "all":
            q = q.filter(AiSuggestion.status == status)
        rows = (q.order_by(AiSuggestion.created_at.desc())
               .limit(max(1, min(400, int(limit or 50) * 4))).all())
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "suggestions": []}
    out = []
    for r in rows:
        sugs = []
        for s in (r.suggestions or []):
            try:
                if float(s.get("score") or 0.0) < 0.55 or not str(s.get("name") or "").strip():
                    continue
            except Exception:
                continue
            sugs.append(s)
        if not sugs:
            continue
        out.append({
            "id": r.id,
            "query": r.query,
            "kind": r.kind,
            "suggestions": sugs,
            "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
        if len(out) >= max(1, min(200, int(limit or 50))):
            break
    return {"ok": True, "suggestions": out}


@router.post("/decide")
def resolve_decide(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Твоё решение по предложению ИИ: принять (запомнить) или отклонить."""
    from app.db.models import AiSuggestion, QueryMiss
    from app.services.query_learning import confirm_alias

    if not isinstance(payload, dict):
        payload = {}
    uid = _owner(request, payload.get("user_id"))
    suggestion_id = str(payload.get("id") or "").strip()
    query_text = str(payload.get("query") or "").strip()
    name = str(payload.get("name") or "").strip()
    accept = payload.get("accept", True)
    if not accept:
        # Отклонил — промах закрыт, чтобы не крутился и не доставал снова.
        if suggestion_id:
            row = db.get(AiSuggestion, suggestion_id)
            if row is not None:
                row.status = "rejected"
                row.decided_at = utcnow()
        try:
            q = db.query(QueryMiss).filter(QueryMiss.norm == norm_key(query_text))
            if uid:
                q = q.filter((QueryMiss.user_id == uid) | (QueryMiss.user_id.is_(None)))
            for miss in q.filter(QueryMiss.resolved.is_(False)).all():
                miss.resolved = True
            db.commit()
        except Exception:
            pass
        return {"ok": True, "status": "rejected", "query": query_text}

    if not query_text or not name:
        return {"ok": False, "error": "нужны query и name"}
    row = None
    if suggestion_id:
        row = db.get(AiSuggestion, suggestion_id)
    out = confirm_alias(db, query_text, name, user_id=uid, kind="artist")
    if row is not None:
        row.status = "accepted"
        row.decided_at = utcnow()
    try:
        q = db.query(QueryMiss).filter(QueryMiss.norm == norm_key(query_text))
        if uid:
            q = q.filter((QueryMiss.user_id == uid) | (QueryMiss.user_id.is_(None)))
        for miss in q.filter(QueryMiss.resolved.is_(False)).all():
            miss.resolved = True
        db.commit()
    except Exception:
        pass
    out["status"] = "accepted"
    return out


@router.get("/aliases")
def resolve_aliases(request: Request, db: Session = Depends(get_db),
                    user_id: str | None = None, limit: int = 1000):
    """Что мозг уже выучил (для UI/отладки)."""
    from app.services.query_learning import list_aliases

    uid = _owner(request, user_id)
    return {"ok": True, "aliases": list_aliases(db, user_id=uid, limit=limit)}


@router.delete("/aliases")
def resolve_delete_alias(alias: str, request: Request, db: Session = Depends(get_db),
                         user_id: str | None = None, kind: str = "artist"):
    """Забыть соответствие: мозг понял неверно — юзер поправил."""
    from app.services.query_learning import delete_alias

    uid = _owner(request, user_id)
    ok = delete_alias(db, alias, user_id=uid, kind=kind)
    try:
        db.commit()
    except Exception:
        pass
    return {"ok": bool(ok), "alias": alias}


@router.post("/import")
def resolve_import(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Массово добавить соответствия из текста: «слово = артист» по строке.

    Тот же формат, что и экспорт, — файл можно скопировать туда-обратно.
    """
    from app.services.query_learning import import_aliases

    if not isinstance(payload, dict):
        payload = {}
    text = str(payload.get("text") or "")
    kind = str(payload.get("kind") or "artist").strip().lower() or "artist"
    uid = _owner(request, payload.get("user_id"))
    return import_aliases(db, text, user_id=uid, kind=kind)


@router.get("/misses")
def resolve_misses(request: Request, db: Session = Depends(get_db),
                   user_id: str | None = None, limit: int = 500):
    """Нерасшифрованные промахи — видно, где мозг спотыкается."""
    from app.services.query_learning import open_misses

    uid = _owner(request, user_id)
    return {"ok": True, "misses": open_misses(db, limit=limit)}


@router.get("/history")
def resolve_history(request: Request, db: Session = Depends(get_db),
                    user_id: str | None = None, limit: int = 100,
                    offset: int = 0, only_hits: bool = False):
    """Журнал запросов: удачные (включая голосовые) и промахи."""
    from app.services.query_learning import list_history

    uid = _owner(request, user_id)
    data = list_history(db, user_id=uid, limit=limit, offset=offset,
                        only_hits=only_hits)
    return {"ok": True, **data}


# --- CLAP + микромодель вариантов (только фон, онлайн-поиск не трогаем) ---

@router.get("/model")
def model_state(request: Request, db: Session = Depends(get_db)):
    """Состояние char-n-gram модели: метрики, веса роутера, ждущие пары."""
    from app.services import alias_model

    return alias_model.state(db)


@router.post("/model/probe")
def model_probe(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Проба: какие варианты написания и CLAP-имена даст модель. В БД не пишем."""
    from app.services import query_clap

    q = str((payload or {}).get("q") or "").strip()
    return query_clap.probe(db, q, top_k=int((payload or {}).get("top_k") or 5))


@router.post("/model/train", dependencies=[Depends(require_admin)])
def model_train(payload: dict | None = None, db: Session = Depends(get_db)):
    """Обучить модель на подтверждённых алиасах (или пропустить, если рано)."""
    from app.services import alias_model

    return alias_model.train(db, force=bool((payload or {}).get("force", True)))


@router.post("/model/rule", dependencies=[Depends(require_admin)])
def model_rule(payload: dict, db: Session = Depends(get_db)):
    """Ручная правка перехода: {src, dst, count} или remove: {src, dst}."""
    from app.services import alias_model

    body = payload or {}
    if body.get("remove"):
        return alias_model.remove_rule(db, str(body.get("src") or ""),
                                       str(body.get("dst") or ""))
    return alias_model.add_rule(db, str(body.get("src") or ""),
                                str(body.get("dst") or ""),
                                count=int(body.get("count") or 3))


@router.post("/model/weight", dependencies=[Depends(require_admin)])
def model_weight(payload: dict, db: Session = Depends(get_db)):
    """Ручная правка веса источника в роутере."""
    from app.services import alias_model

    body = payload or {}
    return alias_model.set_weight(db, str(body.get("source") or ""),
                                  float(body.get("weight") or 0))


@router.post("/model/enabled", dependencies=[Depends(require_admin)])
def model_enabled(payload: dict, db: Session = Depends(get_db)):
    """Включить АВТОЗАПИСЬ алиасов комитетом. По умолчанию выключено (shadow)."""
    from app.services import alias_model

    return alias_model.set_enabled(db, bool((payload or {}).get("enabled")))


@router.post("/clap/run", dependencies=[Depends(require_admin)])
def clap_run(payload: dict | None = None, db: Session = Depends(get_db)):
    """Поставить пакет разбора промахов CLAP+LLM в фон.

    Раньше эндпоинт делал всю работу синхронно (обучение + CLAP-индекс на
    сотни имён + LLM) и не влезал в 30-секундный таймаут веба. Теперь
    отвечаем сразу, а прогресс/результат отдаёт GET /clap/status.
    """
    from app.services import query_clap

    body = payload or {}
    limit = int(body.get("limit") or 12)
    do_train = bool(body.get("train", True))
    st = query_clap.run_state()
    if st.get("running"):
        return {"ok": True, "queued": False, "running": True,
                "job_id": None, "state": st}
    try:
        from app.services.queue import enqueue_light
        from app.workers.tasks import query_clap_job

        job_id = enqueue_light(query_clap_job, limit=limit, train=do_train,
                               job_timeout=1800)
        return {"ok": True, "queued": True, "running": False,
                "job_id": job_id}
    except Exception as e:  # noqa: BLE001
        # Очередь недоступна (например, в тестах/без Redis) — считаем сразу.
        try:
            out = query_clap.run(db, limit=limit, do_train=do_train)
            return {"ok": True, "queued": False, "running": False,
                    "job_id": None, "result": out}
        except Exception as e2:  # noqa: BLE001
            return {"ok": False, "error": f"{e}; {e2}"[:400]}


@router.get("/clap/status")
def clap_status():
    """Статус фонового разбора промахов (для опроса из веба)."""
    from app.services import query_clap

    st = query_clap.run_state()
    return {"ok": True, **st}
