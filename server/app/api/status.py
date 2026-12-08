from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.auth import require_admin
from app.core.config import get_settings
from app.db.database import get_db

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/db-pool")
def db_pool() -> dict:
    from app.db.database import engine

    pool = engine.pool
    out = {"status": pool.status()}
    for name in ("size", "checkedin", "checkedout", "overflow"):
        try:
            fn = getattr(pool, name)
            out[name] = fn() if callable(fn) else None
        except Exception:
            out[name] = None
    try:
        out["pool_type"] = type(pool).__name__
    except Exception:
        pass
    return out


@router.get("/version")
def version() -> dict:
    from app.core.time import resolve_tz_name, server_now, server_tz

    s = get_settings()
    now = server_now()
    try:
        off = int(now.utcoffset().total_seconds()) if now.utcoffset() else 0
    except Exception:
        off = 0
    try:
        tz = server_tz()
        key = getattr(tz, "key", None) or resolve_tz_name()
    except Exception:
        key = resolve_tz_name()
    return {"name": s.app_name, "version": s.app_version, "env": s.env,
            "tz": str(key), "utc_offset_sec": off, "now": now.isoformat()}


@router.get("/updates")
def updates() -> dict:
    """О программе: своя версия + чейнджлог из CHANGELOG.md."""
    from app.services import updates as _up

    return {"ok": True, "current": _up.current_version(),
            "changelog": _up.local_changelog()}


@router.post("/updates/check")
def updates_check() -> dict:
    """Ручная проверка обновлений с GitHub (кнопка в О программе).

    Та же проверка, что ежедневный крон: есть новее — уведомит
    в колокольчик один раз на версию (дедуп по AppSetting).
    """
    from app.db.database import session_scope
    from app.services import updates as _up

    with session_scope() as db:
        res = _up.check_and_notify(db)
    out = {"ok": True, **res}
    if res.get("latest") is None:
        out["note"] = "GitHub недоступен — попробуй позже"
    return out


@router.get("/skip-model")
def skip_model_status(db: Session = Depends(get_db)):
    """Состояние скип-предиктора: есть ли модель и почему её нет.

    Модель обучается на PlayEvent (нужно 5000 размеченных событий и 200
    ранних скипов) и переобучается по крону раз в час. Пока данных мало —
    `active: false`, и волна работает на эвристике `skip_risk`.
    """
    from app.services import skip_model as _sm

    try:
        st = _sm.status(db)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}
    st.setdefault("min_labeled", _sm.MIN_LABELED)
    st.setdefault("min_positive", _sm.MIN_POSITIVE)
    st["ok"] = True
    st["hint"] = (
        "Модель активна — волна учитывает вероятность раннего скипа."
        if st.get("active") else
        "Модели пока нет: не хватает размеченных событий. Волна работает "
        "на эвристике; переобучение — по крону раз в час."
    )
    return st


@router.get("/debug/pool")
def debug_pool() -> dict:
    """Живое состояние пула БД: кто держит слоты. Открыт как /health —
    счётчики не чувствительны, а при QueuePool timeout это первый вопрос.
    """
    out: dict = {"ok": False}
    try:
        from app.db.database import engine

        pool = engine.pool
        try:
            out["checkedout"] = pool.checkedout()
        except Exception:
            out["checkedout"] = None
        try:
            out["checkedin"] = pool.checkedin()
        except Exception:
            out["checkedin"] = None
        try:
            out["overflow"] = pool.overflow()
        except Exception:
            out["overflow"] = None
        try:
            out["size"] = pool.size()
        except Exception:
            out["size"] = None
        out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:200]
    return out


@router.get("/rec-metrics", dependencies=[Depends(require_admin)])
def recommendation_metrics(
    user_id: str | None = None,
    days: int = 30,
    db: Session = Depends(get_db),
):
    """Метрики рекомендаций/поведения: скипы <30с, дослушивания, лайки, отказы по жанрам/артистам."""
    from datetime import timedelta

    from sqlalchemy import case, func

    from app.db.models import Favorite, MediaUser, PlayEvent, Track, TrackDislike

    days = max(1, min(int(days or 30), 90))
    since = datetime.utcnow() - timedelta(days=days)

    q = db.query(PlayEvent).filter(PlayEvent.created_at >= since)
    if user_id:
        q = q.filter(PlayEvent.user_id == str(user_id))
    events = q.all()

    counts: dict[str, int] = {}
    early_skips = 0
    by_day: dict[str, dict] = {}
    by_user: dict[str, dict] = {}
    for e in events:
        a = str(e.action or "")
        counts[a] = counts.get(a, 0) + 1
        uid = str(e.user_id)
        day = e.created_at.date().isoformat() if e.created_at else "unknown"
        d = by_day.setdefault(day, {"date": day, "plays": 0, "skips": 0, "early_skips": 0, "completes": 0, "likes": 0, "dislikes": 0})
        u = by_user.setdefault(uid, {"user_id": uid, "plays": 0, "skips": 0, "early_skips": 0, "completes": 0, "likes": 0, "dislikes": 0})
        if a in ("play", "skip", "complete"):
            d[a + "s"] = d.get(a + "s", 0) + 1
            u[a + "s"] = u.get(a + "s", 0) + 1
        if a in ("like", "dislike"):
            d[a + "s"] = d.get(a + "s", 0) + 1
            u[a + "s"] = u.get(a + "s", 0) + 1
        if a == "skip" and e.position_sec is not None and int(e.position_sec) < 30:
            early_skips += 1
            d["early_skips"] += 1
            u["early_skips"] += 1

    fq = db.query(Favorite).filter(Favorite.starred_at >= since)
    dq = db.query(TrackDislike).filter(TrackDislike.created_at >= since)
    if user_id:
        fq = fq.filter(Favorite.user_id == str(user_id))
        dq = dq.filter(TrackDislike.user_id == str(user_id))
    likes = fq.count()
    dislikes = dq.count()

    # имена пользователей
    user_ids = list(by_user.keys())
    if user_ids:
        for mu in db.query(MediaUser).filter(MediaUser.id.in_(user_ids)).all():
            by_user[str(mu.id)]["username"] = mu.username

    def _rejected(col, label):
        rows = (
            db.query(col, func.count(PlayEvent.id).label("cnt"),
                     func.sum(case((PlayEvent.position_sec < 30, 1), else_=0)).label("early"))
            .join(Track, PlayEvent.track_id == Track.id)
            .filter(PlayEvent.created_at >= since, PlayEvent.action == "skip")
            .filter(col.isnot(None), col != "")
        )
        if user_id:
            rows = rows.filter(PlayEvent.user_id == str(user_id))
        rows = rows.group_by(col).order_by(func.count(PlayEvent.id).desc()).limit(10).all()
        return [{label: str(v), "skips": int(c or 0), "early_skips": int(e or 0)} for v, c, e in rows if v]

    top_rejected_genres = _rejected(Track.genre, "genre")
    top_rejected_artists = _rejected(Track.artist_name, "artist")

    total_skips = counts.get("skip", 0)
    total_completes = counts.get("complete", 0)
    total_plays = counts.get("play", 0)
    by_day_rows = sorted(by_day.values(), key=lambda x: x["date"])
    by_user_rows = sorted(by_user.values(), key=lambda x: (-(x.get("skips", 0) + x.get("plays", 0)), x.get("username", "")))
    for u in by_user_rows:
        us = u.get("skips", 0)
        up = u.get("plays", 0)
        u["early_skip_rate"] = (u.get("early_skips", 0) / us) if us else None
        u["completion_rate"] = (u.get("completes", 0) / up) if up else None

    return {
        "ok": True,
        "user_id": str(user_id) if user_id else None,
        "days": days,
        "since": since.isoformat() + "Z",
        "events": counts,
        "likes": likes,
        "dislikes": dislikes,
        "early_skips": early_skips,
        "early_skip_rate": (early_skips / total_skips) if total_skips else None,
        "completion_rate": (total_completes / total_plays) if total_plays else None,
        "by_day": by_day_rows,
        "by_user": by_user_rows,
        "top_rejected_genres": top_rejected_genres,
        "top_rejected_artists": top_rejected_artists,
    }
