from __future__ import annotations

import uuid
from datetime import datetime, date

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db, models
from app.core.auth import check_body_user as _check_body_user, require_admin, require_scope
from app.db.models import Playlist, PlaylistTrack, Track
from app.services.demo import ensure_demo_server as _ensure_demo  # noqa: F401 (реэкспорт для совместимости)
from app.services.media_server import resolve_active_server
from app.services.queue import enqueue
from app.workers.tasks import daily_playlist, lyrics_fetch
from app.services.ml import cold_start_playlist

router = APIRouter(dependencies=[Depends(require_scope("playlists"))])


class GenerateIn(BaseModel):
    n: int = 30
    user_id: str | None = None
    query: str | None = None  # если указан — AI генератор (копия mobile ai_mix_service)


def _hidden_ids(db: Session) -> set[str]:
    """Скрытые плейлисты (AppSetting, без миграции — id списком)."""
    from app.db.models import AppSetting

    row = db.get(AppSetting, "hidden_playlists")
    val = row.value if row and isinstance(row.value, dict) else {}
    ids = val.get("ids") or []
    return {str(x) for x in ids if x}


def _auto_push(db: Session, playlist_id: str) -> dict:
    """Авто-выгрузка свежесозданного плейлиста в Navidrome за тумблером.

    Раньше maybe_auto_push вызывался только в /ai-generate, а кроновые джобы
    дёргали его отдельно. Из-за этого три кнопки на странице «Плейлисты»
    (холодный старт/daily, «Моя волна», «Открытия недели») флаг из настроек
    вообще не читали — плейлист создавался, но в Navidrome не появлялся.
    Теперь единая точка для всех веток создания.
    """
    try:
        from app.services.playlist_push import maybe_auto_push as _push

        return _push(db, str(playlist_id)) or {}
    except Exception as e:  # noqa: BLE001 — пуш не должен ронять генерацию
        try:
            from app.core.logging import get_logger

            get_logger("api.playlists").warning("auto-push {} failed: {}", playlist_id, e)
        except Exception:
            pass
        return {"ok": False, "error": str(e)[:200]}


def _push_in_background(playlist_id: str) -> None:
    """Авто-пуш после ответа: сеть до Navidrome не должна держать запрос.

    «Открытия недели» считаются по CLAP долго, и раньше выгрузка в Navidrome
    шла прямо в запросе: клиент получал таймаут 15 с, хотя подборка уже была
    готова. Теперь пуш — отдельная фоновая задача со своей сессией.
    """
    try:
        from app.db.database import session_scope

        with session_scope() as sdb:
            _auto_push(sdb, playlist_id)
    except Exception:
        pass


# Ретеншн Daily: храним последние 7 на юзера, старые с прошедшими датами сносим.
DAILY_KEEP = 7


def _prune_old_dailies(db: Session, server_id: str, owner_id: str | None, keep: int = DAILY_KEEP) -> int:
    """Удалить старые KumaFlow Daily сверх keep. Best-effort, не валит генерацию."""
    try:
        rows = db.query(Playlist).filter(
            Playlist.is_auto_generated.is_(True),
            Playlist.server_id == str(server_id),
            Playlist.name.like("KumaFlow Daily%"),
        ).all()
        want = None if owner_id is None else str(owner_id)
        rows = [p for p in rows if (None if p.owner_user_id is None else str(p.owner_user_id)) == want]
        def _key(p):
            return (p.generated_for_date is not None, str(p.generated_for_date or ""), str(getattr(p, "created_at", None) or ""))
        rows.sort(key=_key, reverse=True)
        doomed = rows[keep:] if len(rows) > keep else []
        for p in doomed:
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
        return len(doomed)
    except Exception:
        return 0


def _to_dict(p: Playlist, db: Session, owners: dict[str, str] | None = None) -> dict:
    count = (
        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).count()
    )
    return {
        "id": str(p.id),
        "name": p.name,
        "comment": p.comment,
        "external_id": p.external_id,
        "in_navidrome": bool(p.external_id),
        "is_public": p.is_public,
        "is_auto_generated": p.is_auto_generated,
        "generated_playlist_type": p.generated_playlist_type,
        "generated_for_date": (
            p.generated_for_date.isoformat() if p.generated_for_date else None
        ),
        "track_count": count,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "is_hidden": str(p.id) in _hidden_ids(db),
        "owner_user_id": str(p.owner_user_id) if p.owner_user_id else None,
        "owner_username": (owners or {}).get(str(p.owner_user_id)) if p.owner_user_id else None,
    }


def _assert_owner_or_admin(request, playlist: Playlist) -> None:
    """Удалять/выгружать чужой плейлист обычным токеном нельзя."""
    from fastapi import HTTPException as _HE

    info = getattr(getattr(request, "state", None), "brain_token", None)
    if info is None or info.get("is_admin"):
        return None
    owner = (info or {}).get("owner_user_id")
    if owner and playlist.owner_user_id and str(playlist.owner_user_id) == str(owner):
        return None
    raise _HE(403, "not your playlist")


def _owner_map(db: Session, rows: list[Playlist]) -> dict[str, str]:
    from app.db.models import MediaUser

    ids = {str(p.owner_user_id) for p in rows if p.owner_user_id}
    if not ids:
        return {}
    return {str(u.id): u.username for u in
            db.query(MediaUser).filter(MediaUser.id.in_(list(ids))).all()}


@router.get("", include_in_schema=False)
@router.get("/")
def list_playlists(show_hidden: bool = False, db: Session = Depends(get_db)):
    rows = db.query(Playlist).order_by(Playlist.created_at.desc()).limit(200).all()
    hidden = _hidden_ids(db)
    owners = _owner_map(db, rows)
    items = [_to_dict(p, db, owners) for p in rows]
    if not show_hidden:
        items = [it for it in items if it["id"] not in hidden]
    return {"playlists": items, "hidden_count": len(hidden)}


@router.post("/{playlist_id}/hide", dependencies=[Depends(require_admin)])
def hide_playlist(playlist_id: str, db: Session = Depends(get_db)):
    """Скрыть из списка (не удаляет, открывает по прямой ссылке)."""
    from app.db.models import AppSetting

    try:
        uuid.UUID(playlist_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    if not db.get(Playlist, playlist_id):
        raise HTTPException(404, "not found")
    row = db.get(AppSetting, "hidden_playlists")
    ids = {str(playlist_id)} | _hidden_ids(db)
    value = {"ids": sorted(ids)}
    if row is None:
        db.add(AppSetting(key="hidden_playlists", value=value))
    else:
        row.value = value
    db.commit()
    return {"ok": True, "is_hidden": True}


@router.post("/{playlist_id}/unhide", dependencies=[Depends(require_admin)])
def unhide_playlist(playlist_id: str, db: Session = Depends(get_db)):
    from app.db.models import AppSetting

    try:
        uuid.UUID(playlist_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    row = db.get(AppSetting, "hidden_playlists")
    ids = _hidden_ids(db) - {str(playlist_id)}
    if row is None:
        db.add(AppSetting(key="hidden_playlists", value={"ids": sorted(ids)}))
    else:
        row.value = {"ids": sorted(ids)}
    db.commit()
    return {"ok": True, "is_hidden": False}


@router.get("/kinds")
def list_kinds(lang: str | None = None) -> dict:
    """Каталог типов плейлистов Brain (для PC, мобилки и веба).

    Клиент рисует из него разделы, а генерацию просит через
    `POST /api/playlists/generate` с `{kind, n, params}`.
    """
    from app.services import playlist_kinds

    return {
        "ok": True,
        "kinds": playlist_kinds.catalog(),
        "defaults": {"n": 30, "min_n": 5, "max_n": 100},
        "lang": (lang or "ru")[:2].lower(),
    }


@router.get("/{playlist_id}")
def get_playlist(playlist_id: str, db: Session = Depends(get_db)):
    try:
        uuid.UUID(playlist_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    p = db.get(Playlist, playlist_id)
    if not p:
        raise HTTPException(404, "not found")
    items = (
        db.query(PlaylistTrack)
        .filter(PlaylistTrack.playlist_id == p.id)
        .order_by(PlaylistTrack.position.asc())
        .all()
    )
    tracks = []
    # bulk фичей одним запросом: настроение/тональность + схожесть с миксом
    tids = [str(it.track_id) for it in items]
    feat_map: dict = {}
    if tids:
        from app.db.models import TrackFeatures

        for f in db.query(TrackFeatures).filter(TrackFeatures.track_id.in_(tids)).all():
            feat_map[str(f.track_id)] = f
    # схожесть: косинус вектора трека к центроиду плейлиста (как MMR-скор)
    sim_map: dict[str, float] = {}
    try:
        from app.services.ml import _cosine, _feature_vector

        vecs = []
        for tid in tids:
            f = feat_map.get(tid)
            if f is not None:
                v = _feature_vector(None, f)  # type: ignore[arg-type]
                if v is not None:
                    vecs.append((tid, v))
        if len(vecs) >= 2:
            import numpy as _np

            centroid = _np.mean(_np.vstack([v for _, v in vecs]), axis=0)
            for tid, v in vecs:
                sim_map[tid] = round(float(_cosine(v, centroid)), 4)
    except Exception:
        sim_map = {}
    for it in items:
        t = db.get(Track, it.track_id)
        if t:
            f = feat_map.get(str(t.id))
            key = None
            if f and (f.key_name or f.scale):
                key = f"{f.key_name or ''} {f.scale or ''}".strip()
            tracks.append(
                {
                    "position": it.position,
                    "id": str(t.id),
                    "title": t.title,
                    "artist_name": t.artist_name,
                    "album_name": t.album_name,
                    "genre": t.genre,
                    "duration_sec": t.duration_sec,
                    "mood": list(f.mood_labels[:4]) if f and f.mood_labels else [],
                    "musical_key": key,
                    "energy": float(f.energy) if f and f.energy is not None else None,
                    "similarity": sim_map.get(str(t.id)),
                    "added_at": it.added_at.isoformat() if it.added_at else None,
                }
            )
    return {**_to_dict(p, db, _owner_map(db, [p])), "tracks": tracks}


@router.post("/generate-daily")
def generate_daily(payload: GenerateIn | None = None, request: Request = None, db: Session = Depends(get_db)):
    """Ежедневный: per-user cold-start + оркестратор волной. Если query указан — AI генератор."""
    _check_body_user(getattr(getattr(request, "state", None), "brain_token", None),
                     (payload.user_id if payload else None))
    n = (payload.n if payload else 30) or 30
    server = resolve_active_server(db)
    db.commit()

    today = date.today()
    # user_id резолв
    user_id = (payload.user_id if payload else None)
    resolved_user: str | None = None
    if user_id:
        try:
            from app.db.models import MediaUser

            u = db.get(MediaUser, user_id)
            if u:
                resolved_user = str(u.id)
            else:
                q = db.query(MediaUser).filter(MediaUser.external_id == user_id).first()
                resolved_user = str(q.id) if q else user_id
        except Exception:
            resolved_user = user_id

    # удалить прошлые авто-плейлисты за сегодня (per-user если user указан)
    stale = (
        db.query(Playlist)
        .filter(
            Playlist.is_auto_generated.is_(True),
            Playlist.server_id == server.id,
            Playlist.generated_for_date.isnot(None),
        )
        .all()
    )
    for p in stale:
        same_user = (p.owner_user_id == resolved_user) if resolved_user else (p.owner_user_id is None)
        if same_user and p.generated_for_date and p.generated_for_date.date() >= today:
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
    db.flush()

    # имя с пользователем
    suffix = f" · {resolved_user[:8]}" if resolved_user else ""
    p = Playlist(
        id=str(uuid.uuid4()),
        server_id=server.id,
        owner_user_id=resolved_user,
        name=f"KumaFlow Daily{suffix} · {today.isoformat()}",
        is_auto_generated=True,
        generated_for_date=datetime.combine(today, datetime.min.time()),
    )
    db.add(p)
    db.flush()

    # если query — AI генератор (копия mobile ai_mix_service)
    if payload and payload.query and payload.query.strip():
        from app.services.playlist_ai import generate_from_prompt

        res = generate_from_prompt(db, query=payload.query.strip(), desired=n,
                                   user_id=resolved_user)
        # оркестрация волной
        try:
            from app.services.orchestrator import create_energy_wave

            tracks = res.get("songs") or []
            waved = create_energy_wave(tracks)
            order = {str(t.id): idx for idx, t in enumerate(waved)} if waved else {}
            ids = res.get("ids") or []
            ids = sorted(ids, key=lambda tid: order.get(tid, 999))
        except Exception:
            ids = res.get("ids") or []
        for pos, tid in enumerate(ids):
            db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
        _prune_old_dailies(db, server.id, resolved_user)
        db.commit()
        push = _auto_push(db, str(p.id))
        return {"queued": True, "playlist_id": str(p.id), "tracks": len(ids), "name": res.get("name"), "comment": res.get("comment"), "from_fallback": res.get("from_fallback"), "mode": "ai",
                "pushed": bool(push.get("ok")), "push": push}
    # иначе cold-start per-user + единое ядро волны + оркестратор
    try:
        result = cold_start_playlist(str(server.id), n=max(n * 2, 60),
                                     user_id=resolved_user)
    except Exception as e:  # noqa: BLE001 — отдаём текст, а не голый 500
        from app.core.logging import get_logger as _gl

        _gl("api.playlists").exception("generate-daily cold-start failed")
        db.rollback()
        raise HTTPException(500, f"cold-start не удался: {str(e)[:400]}")
    # волной оркестрируем
    try:
        from app.services.orchestrator import create_energy_wave

        # резолв треков для волны
        tids = result["tracks"]
        if resolved_user:
            try:
                from app.services.wave import rerank_pool as _rr

                _ranked = _rr(db, resolved_user, tids[:120],
                              kind="daily", n=n, source="daily")
                if _ranked:
                    tids = _ranked
                else:
                    tids = tids[:n]
            except Exception:
                tids = tids[:n]
        else:
            tids = tids[:n]
        tracks = [db.get(Track, tid) for tid in tids]
        tracks = [t for t in tracks if t]
        waved = create_energy_wave(tracks)
        order = {str(t.id): i for i, t in enumerate(waved)}
        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
    except Exception:
        tids = result["tracks"]
    for pos, tid in enumerate(tids):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    _prune_old_dailies(db, server.id, resolved_user)
    db.commit()
    push = _auto_push(db, str(p.id))
    return {
        "queued": True,
        "playlist_id": str(p.id),
        "tracks": len(tids),
        "steps": result["steps"],
        "mode": "cold_start",
        "user_id": resolved_user,
        "pushed": bool(push.get("ok")),
        "push": push,
    }


@router.post("/daily-mixes")
def generate_daily_mixes(payload: dict, request: Request,
                         db: Session = Depends(get_db)):
    """0.5.19: несколько Daily Mix по CLAP-кластерам звука.

    Body: {user_id, n=30, mixes=4}. Кластеризует CLAP-эмбеддинги любимых/
    недавних треков пользователя (или выборку библиотеки на холодном старте)
    и создаёт k плейлистов «Daily Mix N · <настроение/жанр>» с ближайшими по
    звуку треками. Прошлые daily-mix этого пользователя заменяются.
    """
    _check_body_user(getattr(getattr(request, "state", None), "brain_token", None),
                     (payload or {}).get("user_id"))
    body = payload or {}
    user_id = str(body.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(400, "user_id required")
    u = _resolve_user(db, user_id)
    if u is None:
        raise HTTPException(404, "user not found")
    try:
        n = max(10, min(int(body.get("n") or 30), 50))
        mixes = max(2, min(int(body.get("mixes") or 4), 6))
    except (TypeError, ValueError):
        n, mixes = 30, 4
    from app.services.daily_mixes import build_daily_mixes

    try:
        res = build_daily_mixes(db, str(u.id), n=n, mixes=mixes)
    except Exception as e:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        raise HTTPException(500, f"daily-mixes failed: {str(e)[:300]}")
    if not res.get("ok"):
        raise HTTPException(503, str(res.get("error") or "daily-mixes unavailable"))
    return res


@router.post("/my-wave")
def my_wave(payload: dict, request: Request, db: Session = Depends(get_db)):
    """«Моя волна» как у Яндекс Музыки: бесконечный персональный поток вкуса.

    Body: {user_id (обязательно), n=30, seed_track_id?, mood?}.
    Новизна mobile (недавнее реже), дизлайки/баны исключены, сид — волна
    от трека, mood — волна по настроению. Сохраняется обычным (не авто)
    плейлистом «Моя волна», прошлая волна пользователя заменяется.
    """
    from app.services.ml import cold_start_playlist

    user_id = str((payload or {}).get("user_id") or "")
    _check_body_user(getattr(request.state, "brain_token", None), user_id)
    n = int((payload or {}).get("n") or 30)
    n = max(5, min(100, n))
    seed = (payload or {}).get("seed_track_id")
    mood = ((payload or {}).get("mood") or "").strip() or None
    if not user_id:
        raise HTTPException(400, "user_id required")
    from app.db.models import MediaUser

    u = db.get(MediaUser, user_id)
    if not u:
        try:
            u = db.query(MediaUser).filter(MediaUser.external_id == user_id).first()
        except Exception:
            u = None
    if not u:
        raise HTTPException(404, "user not found")
    server = resolve_active_server(db)
    db.commit()
    # прошлую волну пользователя заменяем (не копим)
    for p in db.query(Playlist).filter(
            Playlist.server_id == server.id, Playlist.owner_user_id == u.id,
            Playlist.is_auto_generated.is_(False),
            Playlist.name.like("Моя волна%")).all():
        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
        db.delete(p)
    db.flush()
    result = cold_start_playlist(str(server.id), n=max(n * 2, 60), user_id=str(u.id),
                                 seed_track_id=seed, mood=mood, novelty=True)
    tids = result["tracks"]
    try:
        from app.services.wave import rerank_pool as _rr2

        _ranked = _rr2(db, str(u.id), tids[:120], kind="my_wave",
                       n=n, source="wave")
        tids = _ranked or tids[:n]
    except Exception:
        tids = tids[:n]
    try:
        from app.services.orchestrator import create_energy_wave

        tracks = [db.get(Track, tid) for tid in tids]
        tracks = [t for t in tracks if t]
        waved = create_energy_wave(tracks)
        order = {str(t.id): i for i, t in enumerate(waved)}
        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
    except Exception:
        pass
    today = date.today()
    p = Playlist(id=str(uuid.uuid4()), server_id=server.id, owner_user_id=u.id,
                 name=f"Моя волна · {today.isoformat()}", is_auto_generated=False)
    db.add(p)
    db.flush()
    for pos, tid in enumerate(tids):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    db.commit()
    push = _auto_push(db, str(p.id))
    return {"playlist_id": str(p.id), "tracks": len(tids), "steps": result["steps"],
            "excluded_disliked": result.get("excluded_disliked", 0),
            "excluded_banned": result.get("excluded_banned", 0), "mode": "my_wave",
            "pushed": bool(push.get("ok")), "push": push}


@router.post("/weekly-discovery")
def weekly_discovery(payload: dict, request: Request,
                     background_tasks: BackgroundTasks,
                     db: Session = Depends(get_db)):
    """Открытия недели по CLAP: средний вектор лайков -> ближайшие неслушанные + объяснение."""
    from app.core.auth import check_body_user
    from app.core.time import utcnow
    from app.db.models import AppSetting, MediaUser

    user_id = str((payload or {}).get("user_id") or "")
    n = int((payload or {}).get("n") or 30)
    n = max(5, min(100, n))
    if not user_id:
        raise HTTPException(400, "user_id required")
    check_body_user(getattr(request.state, "brain_token", None), user_id)
    u = db.get(MediaUser, user_id)
    if not u:
        try:
            u = db.query(MediaUser).filter(MediaUser.external_id == user_id).first()
        except Exception:
            u = None
    if not u:
        raise HTTPException(404, "user not found")

    # Кэш на 12 часов: пересчёт по CLAP занимает десятки секунд, а мобильный
    # клиент ждёт 15 с на чтение. Второй и последующие заходы — мгновенные.
    # `refresh: true` в теле (или ?refresh=1) — принудительный пересчёт.
    _force = bool((payload or {}).get("refresh"))
    _cache_key = f"weekly_discovery_cache:{u.id}:{n}"
    if not _force:
        try:
            _row = db.get(AppSetting, _cache_key)
            _val = _row.value if _row and isinstance(_row.value, dict) else {}
            _at = str(_val.get("at") or "")
            _res = _val.get("res")
            if _res and _at:
                _age = (utcnow() - datetime.fromisoformat(_at)).total_seconds()
                if _age < 12 * 3600:
                    return _res
        except Exception:
            pass

    server = resolve_active_server(db)
    db.commit()
    from app.services.discovery import weekly_discovery as _wd

    res = _wd(db, str(u.id), n=n)
    tids = res.get("tracks") or []
    try:
        from app.services.orchestrator import create_energy_wave

        tracks = [db.get(Track, tid) for tid in tids]
        tracks = [t for t in tracks if t]
        waved = create_energy_wave(tracks)
        order = {str(t.id): i for i, t in enumerate(waved)}
        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
    except Exception:
        pass
    # прошлые открытия пользователя заменяем
    for p in db.query(Playlist).filter(
            Playlist.server_id == server.id, Playlist.owner_user_id == u.id,
            Playlist.is_auto_generated.is_(True),
            Playlist.name.like("Открытия недели%")).all():
        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
        db.delete(p)
    db.flush()
    today = date.today()
    p = Playlist(id=str(uuid.uuid4()), server_id=server.id, owner_user_id=u.id,
                 name=f"Открытия недели · {today.isoformat()}", is_auto_generated=True,
                 generated_for_date=datetime.combine(today, datetime.min.time()))
    db.add(p)
    db.flush()
    for pos, tid in enumerate(tids):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    try:
        from app.services import notify as _notify

        _notify.notify(db, "discovery", "Открытия недели готовы",
                       f"{u.username}: {len(tids)} треков ({res.get('mode')})",
                       user_id=str(u.id), link=f"/playlists/{p.id}")
    except Exception:
        pass
    db.commit()
    # Пуш — в фон: сеть до Navidrome раньше съедала остаток таймаута клиента.
    try:
        background_tasks.add_task(_push_in_background, str(p.id))
    except Exception:
        pass
    out = {"playlist_id": str(p.id), "tracks": len(tids),
           "mode": res.get("mode"),
           "explanations": res.get("explanations") or [],
           "steps": res.get("steps") or [],
           "pushed": False, "push": {"queued": True}}
    # Кэшируем готовый ответ вместе с объяснениями: мобила строит из них
    # причины и резолвит треки, поэтому отдать только id плейлиста нельзя.
    try:
        _cached = dict(out)
        _cached["push"] = {"queued": True}
        db.merge(AppSetting(key=_cache_key,
                            value={"at": utcnow().isoformat(), "res": _cached}))
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return out


@router.post("/ai-generate")
def ai_generate(payload: dict, request: Request, db: Session = Depends(get_db)):
    """AI генератор как на мобиле: query -> candidates -> LLM -> playlist."""
    _check_body_user(getattr(request.state, "brain_token", None),
                     str((payload or {}).get("user_id") or "") or None)
    q = (payload.get("query") or payload.get("q") or "").strip()
    n = int(payload.get("n") or payload.get("desiredCount") or 30)
    # Кламп обязателен: n уходит в LLM-вызов и в число кандидатов, а без
    # ограничения запрос вида {"n": 5000} держал бы провайдер десятки секунд
    # впустую (в отличие от my-wave/weekly-discovery, где кламм уже был).
    n = max(5, min(100, n))
    user_id = payload.get("user_id")
    if not q:
        raise HTTPException(400, "query required")
    server = resolve_active_server(db)
    db.commit()
    from app.services.playlist_ai import generate_from_prompt

    # Личный artist_cap: резолвим uuid (overlay лежит по нему), иначе глобал.
    _resolved_uid: str | None = None
    if user_id:
        try:
            from app.db.models import MediaUser as _MU

            _u = db.get(_MU, str(user_id))
            if _u is None:
                _u = db.query(_MU).filter(
                    _MU.external_id == str(user_id)).first()
            _resolved_uid = str(_u.id) if _u else None
        except Exception:
            _resolved_uid = None
    res = generate_from_prompt(db, query=q, desired=n, user_id=_resolved_uid)
    # Шаблонные имя/пояснение по доминирующим признакам. Нужны как запасной
    # путь, когда ИИ не настроен или провалился (тогда res пустой), и как
    # страховка, если модель вернула пустое имя.
    _name = str(res.get("name") or "").strip()
    _comment = str(res.get("comment") or "").strip()
    _hour = None
    try:
        from app.core.time import server_now as _sn

        _hour = _sn().hour
    except Exception:
        _hour = None
    try:
        from app.services import playlist_names as _pn

        _songs = res.get("songs") or []
        _desc = _pn._describe(db, _songs)
        if not _name:
            _name = _pn.make_name(_desc, query=q, hour=_hour)
        if not _comment:
            _comment = _pn.make_comment(_desc, query=q)
    except Exception as e:  # noqa: BLE001 — нейминг не должен ронять генерацию
        from app.core.logging import get_logger as _gl

        _gl("api.playlists").warning("playlist naming failed: {}", e)
    # создаём плейлист
    p = Playlist(
        id=str(uuid.uuid4()),
        server_id=server.id,
        owner_user_id=user_id,
        name=_name or f"AI Mix · {q[:24]}",
        # Пояснение («почему такой микс») теперь сохраняется, а не теряется:
        # оно показывается в вебе и уезжает в Navidrome
        # (updatePlaylist.comment), где его видят сторонние клиенты.
        comment=(_comment[:1000] or None),
        is_auto_generated=False,
        generated_playlist_type="ai",
        generated_for_date=None,
    )
    db.add(p)
    db.flush()
    try:
        from app.services.orchestrator import create_energy_wave

        tracks = res.get("songs") or []
        waved = create_energy_wave(tracks)
        order = {str(t.id): idx for idx, t in enumerate(waved)} if waved else {}
        ids = res.get("ids") or []
        ids = sorted(ids, key=lambda tid: order.get(tid, 999))
    except Exception:
        ids = res.get("ids") or []
    for pos, tid in enumerate(ids):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    db.commit()
    # ИИ-микс тоже уезжает в Navidrome за общим тумблером (как daily/my-wave/weekly)
    push = _auto_push(db, str(p.id))
    try:
        from app.services.playlist_retention import (AI_GENERATED_KEEP,
                                                     prune_old_ai_generated)

        retention = prune_old_ai_generated(
            db, server_id=server.id, owner_id=p.owner_user_id,
            keep=AI_GENERATED_KEEP,
        )
    except Exception as e:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:
            pass
        retention = {"error": str(e)[:200]}
    return {"playlist_id": str(p.id), "name": p.name, "comment": p.comment, "tracks": len(ids), "from_fallback": res.get("from_fallback"), "ids": ids,
            "pushed": bool(push.get("ok")), "push": push, "retention": retention}


class GenerateByKindIn(BaseModel):
    kind: str
    n: int | None = None
    user_id: str | None = None
    params: dict | None = None


def _resolve_user(db: Session, user_id: str | None):
    """id (uuid или внешний) → MediaUser. None — не нашли."""
    if not user_id:
        return None
    from app.db.models import MediaUser

    u = db.get(MediaUser, str(user_id))
    if u is not None:
        return u
    try:
        return db.query(MediaUser).filter(
            MediaUser.external_id == str(user_id)).first()
    except Exception:
        return None


def _generate_smart(db: Session, kind, smart_name: str, user_id: str | None,
                    n: int, params: dict) -> dict:
    """Типы discoveries/forgotten/night/sport — тот же генератор, что в воркере."""
    from datetime import date, datetime

    from app.services import smart as _smart
    from app.services.orchestrator import create_energy_wave

    u = _resolve_user(db, user_id)
    if u is None:
        raise HTTPException(404, "user not found")
    server = resolve_active_server(db)
    db.commit()
    gen = _smart.GENERATORS.get(smart_name)
    if gen is None:
        raise HTTPException(500, f"smart generator '{smart_name}' not found")
    kwargs: dict = {}
    if smart_name == "forgotten" and params.get("days") is not None:
        try:
            kwargs["days"] = max(1, int(params["days"]))
        except (TypeError, ValueError):
            pass
    if smart_name == "decade" and params.get("decade") is not None:
        try:
            kwargs["decade"] = int(params["decade"])
        except (TypeError, ValueError):
            pass
    tids = gen(db, str(u.id), n=n, **kwargs) or []
    if not tids:
        return {"playlist_id": None, "tracks": 0, "name": None,
                "mode": kind.producer, "pushed": False,
                "message": "нет данных для этого типа"}
    try:
        tracks = [t for t in (db.get(Track, tid) for tid in tids) if t]
        waved = create_energy_wave(tracks)
        order = {str(t.id): i for i, t in enumerate(waved)}
        tids = sorted(tids, key=lambda tid: order.get(tid, 999))
    except Exception:
        pass
    today = date.today()
    _pl_title = kind.title_ru
    if smart_name == "decade":
        _dv = int(kwargs.get("decade") or 2010)
        _pl_title = f"{(_dv // 10) * 10}-е"
    for old in db.query(Playlist).filter(
            Playlist.is_auto_generated.is_(True),
            Playlist.server_id == server.id,
            Playlist.owner_user_id == u.id,
            Playlist.name.like(f"{_pl_title} %")).all():
        db.query(PlaylistTrack).filter(
            PlaylistTrack.playlist_id == old.id).delete()
        db.delete(old)
    db.flush()
    p = Playlist(
        id=str(uuid.uuid4()), server_id=server.id, owner_user_id=u.id,
        name=f"{_pl_title} · {today.isoformat()}",
        comment=f"для {u.username}",
        is_auto_generated=True,
        generated_playlist_type=kind.id,
        generated_for_date=datetime.combine(today, datetime.min.time()),
    )
    db.add(p)
    db.flush()
    for pos, tid in enumerate(tids):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    db.commit()
    push = _auto_push(db, str(p.id))
    return {"playlist_id": str(p.id), "name": p.name, "comment": p.comment,
            "tracks": len(tids), "mode": kind.producer,
            "pushed": bool(push.get("ok")), "push": push}


@router.post("/generate")
def generate_by_kind(payload: GenerateByKindIn, request: Request,
                     db: Session = Depends(get_db)):
    """Единая генерация: `{kind, n, user_id, params}`.

    Алиасы (`daily-mix`, `discover-weekly`, `workout`, …) принимаются, чтобы
    клиенты PC и мобилки не переучивались. Старые endpoint'ы не тронуты.
    """
    from app.services import playlist_kinds as _pk

    kind = _pk.get(payload.kind)
    if kind is None:
        raise HTTPException(
            404,
            f"unknown kind: {payload.kind}. "
            f"Смотри /api/playlists/kinds",
        )
    params = dict(payload.params or {})
    n = _pk.clamp_n(kind, payload.n if payload.n is not None else params.get("n"))
    user_id = payload.user_id or params.get("user_id")
    user_id = str(user_id) if user_id else None
    _check_body_user(getattr(getattr(request, "state", None), "brain_token", None),
                     user_id)
    params.pop("user_id", None)
    params.pop("n", None)

    if kind.producer == "daily":
        query = str(params.get("query") or "").strip() or None
        res = generate_daily(GenerateIn(n=n, user_id=user_id, query=query),
                             request, db)
    elif kind.producer == "my_wave":
        res = my_wave({"user_id": user_id, "n": n,
                       "seed_track_id": params.get("seed_track_id"),
                       "mood": params.get("mood")}, request, db)
    elif kind.producer == "weekly_discovery":
        res = weekly_discovery({"user_id": user_id, "n": n}, request, db)
    elif kind.producer == "ai":
        query = str(params.get("query") or "").strip()
        if not query:
            raise HTTPException(400, "params.query required for kind=ai")
        res = ai_generate({"user_id": user_id, "n": n, "query": query},
                          request, db)
    else:
        smart_name = _pk.smart_kind(kind.producer) or kind.id
        res = _generate_smart(db, kind, smart_name, user_id, n, params)
    return {"ok": True, "kind": kind.id, **(res or {})}


@router.post("/{playlist_id}/export")
def export_playlist(playlist_id: str, request: Request, db: Session = Depends(get_db)):
    """Выгрузить плейлист в Navidrome (чтобы появился в родном клиенте).

    Создаёт плейлист через Subsonic createPlaylist из треков Navidrome
    (файлы с диска пропускаются — Navidrome их не знает). Повторный вызов
    пересоздаёт удалённый плейлист заново. ID в Navidrome запоминаем.
    """
    from app.services.playlist_push import push_playlist_to_navidrome as _push_shared

    _p = db.get(Playlist, playlist_id)
    if _p is None:
        raise HTTPException(404, "not found")
    _assert_owner_or_admin(request, _p)

    res = _push_shared(db, playlist_id)
    if not res.get("ok"):
        err = str(res.get("error") or "")
        if err in ("not found",):
            raise HTTPException(404, "not found")
        return {"ok": False, "error": err}
    return res


@router.delete("/{playlist_id}")
def delete_playlist(playlist_id: str, request: Request, db: Session = Depends(get_db)):
    try:
        uuid.UUID(playlist_id)
    except ValueError:
        raise HTTPException(400, "invalid id")
    p = db.get(Playlist, playlist_id)
    if not p:
        raise HTTPException(404, "not found")
    _assert_owner_or_admin(request, p)
    remote_id = p.external_id
    db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == p.id).delete()
    db.delete(p)
    db.commit()
    # заодно убрать копию в Navidrome (тихо — локальное удаление главнее)
    if remote_id:
        try:
            import asyncio

            from app.services.media_server import get_media_server_config
            from app.services.navidrome.client import SubsonicAuth, SubsonicClient

            try:
                cfg = get_media_server_config(db)
            except Exception:
                cfg = {}

            async def _rm() -> None:
                async with SubsonicClient(
                    cfg.get("url") or "", SubsonicAuth(cfg.get("user") or "", cfg.get("password") or "", cfg.get("token") or "")
                ) as client:
                    await client.delete_playlist(remote_id)

            if cfg.get("url") and (cfg.get("user") or cfg.get("token")):
                asyncio.run(_rm())
        except Exception:
            pass
    return {"ok": True}


@router.post("/fetch-lyrics", dependencies=[Depends(require_admin)])
def fetch_lyrics_now(db: Session = Depends(get_db)):
    """Запустить загрузку текстов + AI-анализ настроения прямо сейчас (как scan)."""
    server = resolve_active_server(db)
    db.commit()
    from app.db.models import ScanRun

    total = db.query(Track).filter_by(server_id=server.id).count()
    from app.db.models import ScanLog
    import uuid as _uuid

    run = ScanRun(
        id=str(_uuid.uuid4()),
        server_id=server.id,
        phase="lyrics",
        status="running",
        total_items=total,
        processed_items=0,
    )
    db.add(run)
    db.flush()
    job_id = enqueue(lyrics_fetch, str(run.id))
    db.add(
        ScanLog(
            id=str(_uuid.uuid4()),
            run_id=run.id,
            level="info",
            message=f"Запущена загрузка текстов (job {job_id})",
        )
    )
    db.commit()
    return {"queued": True, "run_id": str(run.id), "job_id": job_id}
