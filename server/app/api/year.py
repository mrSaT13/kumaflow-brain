"""Итоги года для своего пользователя (изоляция — как /api/me/devices).

user_id НЕ принимается извне: владелец берётся из токена. Админский env-токен
и открытая LAN без владельца — только явный ?user_id= (там авторизации нет).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.auth import require_admin, require_brain_auth
from app.db import get_db
from app.services import year_wrap

router = APIRouter(dependencies=[Depends(require_brain_auth)])
admin_router = APIRouter(dependencies=[Depends(require_admin)])


def _me(request: Request, user_id: str | None = None) -> str:
    info = getattr(request.state, "brain_token", None) or {}
    owner = info.get("owner_user_id")
    if owner:
        return str(owner)
    if user_id:
        return str(user_id)
    raise HTTPException(
        403,
        "токен без владельца: укажите ?user_id= (открытая LAN) "
        "или войдите пользовательским токеном",
    )


@router.get("")
@router.get("/")
def my_year(request: Request, year: int | None = None,
            user_id: str | None = None, lang: str | None = None,
            db: Session = Depends(get_db)) -> dict:
    """Итоги года: сохранённые, а если их ещё нет — цифры на лету."""
    from app.db.models import YearSummary

    uid = _me(request, user_id)
    y = int(year or 0) or (year_wrap.latest_year(db, uid) or 2026)
    y = max(2000, min(2100, y))
    row = (db.query(YearSummary)
           .filter(YearSummary.user_id == uid, YearSummary.year == y).first())
    if row is not None:
        # Старые сохранённые итоги не знают про обложки артистов и текстовый
        # комментарий — досчитываем цифры на лету, историю не трогаем.
        if year_wrap.needs_shape_refresh(row.numbers):
            try:
                row.numbers = year_wrap.year_numbers(db, uid, y)
                db.commit()
            except Exception:
                db.rollback()
        data = year_wrap.serialize(row, lang)
        if lang:
            data["comment"] = year_wrap.comment_of(row.numbers, row, lang)
        return data
    numbers = year_wrap.year_numbers(db, uid, y)
    # Формат ответа должен быть ОДИН на оба случая (сохранено / посчитано
    # на лету). Раньше здесь отдавалась «плоская» карта без ключа `numbers`,
    # а веб читал `data.numbers` — страница «Итоги года» оставалась пустой:
    # заголовок с кнопками есть, тела нет. Плоские поля оставлены для старых
    # клиентов, `numbers` — для веба и мобайла.
    return {**numbers, "numbers": numbers,
            "story": "", "comment": year_wrap.comment_of(numbers, lang=lang),
            "persona": year_wrap.persona_of(numbers, lang),
            "comment_source": "numbers", "story_lang": "ru",
            "model": "", "status": "computed", "draft": True,
            "user_id": uid,
            "generated_at": None}


@router.post("/generate")
def generate_year(request: Request, payload: dict | None = None,
                  user_id: str | None = None, db: Session = Depends(get_db)) -> dict:
    """Кнопка «пересчитать»: LLM добавится, если она настроена."""
    from app.services.i18n import locale_of

    body = payload or {}
    uid = _me(request, user_id or body.get("user_id"))
    y = int(body.get("year") or 0) or (year_wrap.latest_year(db, uid) or 2026)
    y = max(2000, min(2100, y))
    lang = str(body.get("lang") or locale_of(request))
    return year_wrap.generate(db, uid, y, lang=lang,
                              draft=bool(body.get("draft", False)),
                              force=bool(body.get("force", True)))


@admin_router.post("/run")
def run_year(payload: dict, db: Session = Depends(get_db)) -> dict:
    """Админ/крон: пересчитать всех пользователей за год (draft или финал)."""
    from app.core.time import utcnow

    now = utcnow()
    draft = bool(payload.get("draft", False))
    year = int(payload.get("year") or (now.year if draft else now.year - 1))
    lang = str(payload.get("lang") or "ru")
    return year_wrap.run_cron(db, year, draft=draft, lang=lang)
