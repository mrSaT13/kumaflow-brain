"""Итоги года: цифры по пользователю + (если настроена LLM) красивую историю.

Источники — готовые таблицы (PlayHistory/PlayEvent/Favorite/TrackDislike/
ArtistBan/Track), схему не меняем. Результат кладётся в year_summaries:
цифры можно отдать клиенту даже без модели, а историю веб покажет отдельно.

Запуск:
  * крон 24 декабря — черновик за текущий год (`draft=True`);
  * крон 2 января — финал за прошлый год (`draft=False`);
  * кнопка в вебе / POST /api/me/year/generate — пересчёт вручную.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.core.time import utcnow

logger = get_logger("year_wrap")


def _bounds(year: int) -> tuple[datetime, datetime]:
    return datetime(int(year), 1, 1), datetime(int(year) + 1, 1, 1)


def year_numbers(db, user_id: str, year: int) -> dict[str, Any]:
    """Агрегаты за год. Детерминировано, без LLM и без сети."""
    from app.db.models import (ArtistBan, Favorite, PlayEvent, PlayHistory,
                               Track, TrackDislike)

    start, end = _bounds(year)
    uid = str(user_id)
    hist = (db.query(PlayHistory).filter(
        PlayHistory.user_id == uid,
        PlayHistory.played_at >= start, PlayHistory.played_at < end,
    ).all())
    base: dict[str, Any] = {
        "ok": True, "year": int(year), "plays": 0, "unique_tracks": 0,
        "minutes": 0, "active_days": 0, "peak_hour": None, "hours": [0] * 24,
        "top_tracks": [], "top_artists": [], "top_genres": [],
        "discoveries": 0, "discoveries_sample": [], "top_months": [],
        "new_likes": 0, "new_dislikes": 0, "new_bans": 0,
        "skips": 0, "replays": 0, "completes": 0,
    }
    if not hist:
        return base

    tids = [str(h.track_id) for h in hist if h.track_id]
    meta = {str(t.id): t for t in db.query(Track).filter(Track.id.in_(tids)).all()} if tids else {}
    cnt = Counter(tids)
    minutes = sum((meta[t].duration_sec or 0) for t in tids if t in meta) // 60
    days = Counter(h.played_at.date() for h in hist if h.played_at)
    months = Counter(h.played_at.month for h in hist if h.played_at)
    hours = [0] * 24
    for h in hist:
        if h.played_at:
            hours[int(h.played_at.hour) % 24] += 1
    peak = max(range(24), key=lambda i: hours[i]) if any(hours) else None

    ac, gc = Counter(), Counter()
    for tid, n in cnt.items():
        t = meta.get(tid)
        if not t:
            continue
        if t.artist_name:
            ac[str(t.artist_name)] += n
        if t.genre:
            gc[str(t.genre)] += n

    before = {str(r[0]) for r in db.query(PlayHistory.track_id).filter(
        PlayHistory.user_id == uid, PlayHistory.played_at < start).all()}
    firsts = [t for t in cnt if t not in before]

    likes = db.query(Favorite).filter(
        Favorite.user_id == uid, Favorite.starred_at >= start,
        Favorite.starred_at < end).count()
    dislikes = db.query(TrackDislike).filter(
        TrackDislike.user_id == uid, TrackDislike.created_at >= start,
        TrackDislike.created_at < end).count()
    bans = db.query(ArtistBan).filter(
        ArtistBan.user_id == uid, ArtistBan.created_at >= start,
        ArtistBan.created_at < end).count()
    events = Counter(a[0] for a in db.query(PlayEvent.action).filter(
        PlayEvent.user_id == uid, PlayEvent.created_at >= start,
        PlayEvent.created_at < end).all())

    return {
        "ok": True, "year": int(year), "plays": len(hist),
        "unique_tracks": len(cnt), "minutes": int(minutes),
        "active_days": len(days), "peak_hour": peak, "hours": hours,
        "top_tracks": [
            {"track_id": tid, "title": (meta[tid].title if tid in meta else "—"),
             "artist_name": (meta[tid].artist_name if tid in meta else None),
             "plays": n}
            for tid, n in cnt.most_common(10)
        ],
        "top_artists": [{"name": name, "plays": n} for name, n in ac.most_common(8)],
        "top_genres": [{"name": name, "plays": n} for name, n in gc.most_common(8)],
        "discoveries": len(firsts),
        "discoveries_sample": [
            {"track_id": tid, "title": (meta[tid].title if tid in meta else "—"),
             "artist_name": (meta[tid].artist_name if tid in meta else None)}
            for tid in firsts[:12]
        ],
        "top_months": [{"month": m, "plays": n} for m, n in months.most_common(12)],
        "new_likes": int(likes), "new_dislikes": int(dislikes), "new_bans": int(bans),
        "skips": events.get("skip", 0), "replays": events.get("replay", 0),
        "completes": events.get("complete", 0),
    }


def _prompt(n: dict[str, Any], year: int, lang: str) -> str:
    ru = lang != "en"
    top_artists = ", ".join(f"{a['name']} ({a['plays']})" for a in n["top_artists"][:5]) or "—"
    top_tracks = ", ".join(f"{t['title']} ({t['plays']})" for t in n["top_tracks"][:5]) or "—"
    top_genres = ", ".join(g["name"] for g in n["top_genres"][:5]) or "—"
    facts = (
        f"year={year}; plays={n['plays']}; unique_tracks={n['unique_tracks']}; "
        f"minutes={n['minutes']}; active_days={n['active_days']}; "
        f"peak_hour={n['peak_hour']}; discoveries={n['discoveries']}; "
        f"new_likes={n['new_likes']}; skips={n['skips']}; replays={n['replays']}; "
        f"top_artists={top_artists}; top_tracks={top_tracks}; top_genres={top_genres}"
    )
    if ru:
        return (
            "Ты пишешь короткие «итоги года» для музыкального сервиса. "
            f"Вот точные данные пользователя за {year} год:\n{facts}\n"
            "Напиши 3–4 живых предложения, изображая пересечение этих цифр. "
            "Используй ТОЛЬКО эти факты: не выдумывай названия, числа и события. "
            "Обращайся на «ты», без заголовков и markdown, без эмодзи. "
            "Если данных мало — скажи об этом честно и тепло."
        )
    return (
        "You write a short year-in-review for a music service. "
        f"Here are the exact stats for {year}:\n{facts}\n"
        "Write 3–4 lively sentences connecting these numbers. Use ONLY these "
        "facts: never invent titles, numbers or events. Speak directly to the "
        "reader, no headings, no markdown, no emoji. If data is scarce, say so."
    )


def _story(numbers: dict[str, Any], year: int, lang: str) -> tuple[str, str, str]:
    """(текст, модель, статус). Без LLM — ('', '', 'numbers')."""
    try:
        from app.services import ai

        if not ai.is_configured():
            return "", "", "numbers"
        answer = ai.chat(
            messages=[{"role": "user", "content": _prompt(numbers, year, lang)}],
            temperature=0.7, max_tokens=500,
        )
        text = str(answer or "").strip()[:2000]
        if not text:
            return "", "", "numbers"
        model = ""
        try:
            from app.services.ai_config import effective_ai

            cfg = effective_ai()
            model = str(cfg.get("model") or cfg.get("ollama_model") or "")[:128]
        except Exception:
            pass
        return text, model, "ready"
    except Exception as e:  # noqa: BLE001
        logger.warning("year story failed (numbers kept): {}", e)
        return "", "", "numbers"


def serialize(row) -> dict[str, Any]:
    return {
        "ok": True, "user_id": str(row.user_id), "year": int(row.year),
        "numbers": row.numbers or {}, "story": row.story or "",
        "story_lang": row.story_lang or "ru", "model": row.model or "",
        "status": row.status or "ready", "draft": bool(row.draft),
        "generated_at": row.generated_at.isoformat() if row.generated_at else None,
    }


def _notify_once(db, user_id: str, year: int, phase: str, lang: str) -> None:
    """Одно завлекающее уведомление на (пользователь, год, фаза)."""
    from app.db.models import AppSetting
    from app.services import notify as _notify

    key = f"year_summary:notify:{user_id}:{year}:{phase}"
    try:
        if db.get(AppSetting, key) is not None:
            return
        if lang == "en":
            title = f"Your {year} year in review is ready"
            body = "A whole year of music in one page — take a look before it slips away."
        else:
            title = f"Итоги {year} года готовы"
            body = "Целый год музыки на одной странице — загляни, пока не забыл."
        if _notify.notify(db, "info", title, body, user_id=user_id,
                          link=f"/year?year={year}",
                          meta={"route": "wrapped", "year": int(year)}) is not None:
            db.add(AppSetting(key=key, value={"notified": True}))
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("year notification failed: {}", e)
        try:
            db.rollback()
        except Exception:
            pass


def generate(db, user_id: str, year: int, *, lang: str = "ru",
             draft: bool = False, force: bool = False) -> dict[str, Any]:
    """Посчитать/обновить итоги. Сеть (LLM) не роняет цифры."""
    from app.db.models import YearSummary

    year = int(year)
    uid = str(user_id)
    row = db.query(YearSummary).filter(
        YearSummary.user_id == uid, YearSummary.year == year).first()
    if row is not None and not force:
        # Финал уже есть — черновик не перезаписываем; черновик можно обновить финалом.
        if draft or not row.draft:
            return serialize(row)

    numbers = year_numbers(db, uid, year)
    story, model, status = _story(numbers, year, lang)
    if row is None:
        row = YearSummary(user_id=uid, year=year)
        db.add(row)
    row.numbers = numbers
    row.story = story or None
    row.story_lang = lang
    row.model = model or None
    row.status = status
    row.draft = bool(draft)
    row.generated_at = utcnow()
    try:
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("year summary save failed: {}", e)
        db.rollback()
        return {"ok": False, "error": str(e)[:200], "year": year, "user_id": uid}
    _notify_once(db, uid, year, "draft" if draft else "final", lang)
    logger.info("year summary {}:{} draft={} status={}", uid, year, draft, status)
    return serialize(row)


def run_cron(db, year: int, draft: bool, lang: str = "ru") -> dict[str, Any]:
    """Фон: пересчитать всех, у кого были прослушивания в этом году."""
    from sqlalchemy import distinct

    from app.db.models import PlayHistory

    start, end = _bounds(int(year))
    users = [str(r[0]) for r in db.query(distinct(PlayHistory.user_id)).filter(
        PlayHistory.played_at >= start, PlayHistory.played_at < end).all() if r[0]]
    out = {"ok": True, "year": int(year), "draft": bool(draft),
           "users": len(users), "done": 0, "failed": 0}
    for uid in users:
        try:
            res = generate(db, uid, int(year), lang=lang, draft=draft)
            out["done" if res.get("ok") else "failed"] += 1
        except Exception as e:  # noqa: BLE001
            out["failed"] += 1
            logger.warning("year cron failed for {}: {}", uid, e)
    return out


def latest_year(db, user_id: str) -> int | None:
    """Год с хоть одним прослушиванием (или None)."""
    from app.db.models import PlayHistory

    row = db.query(PlayHistory.played_at).filter(
        PlayHistory.user_id == str(user_id),
        PlayHistory.played_at.is_not(None),
    ).order_by(PlayHistory.played_at.desc()).first()
    return int(row[0].year) if row and row[0] else None
