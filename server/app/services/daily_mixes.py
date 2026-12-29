"""0.5.19: Daily Mix по CLAP-кластерам.

Вместо одного «KumaFlow Daily» из холодного старта собираем несколько
персональных миксов по звучанию:
  1. берём CLAP-эмбеддинги любимых/недавних треков пользователя
     (лайки + топ профиля) и кластеризуем их в k центров (kmeans++);
  2. для каждого центра ищем ближайшие по косинусу треки библиотеки
     (CLAP-матрица, multi-window если уже пересчитана);
  3. исключаем дизлайки/баны/неиграбельные, треки не повторяются между
     миксами; каждый микс получает имя из CLAP-тегов («Daily Mix 1 ·
     спокойное · акустика») и пояснение;
  4. старые daily-mix плейлисты пользователя заменяются новыми.

Если у пользователя ещё нет CLAP-векторов любимых треков (cold start) —
кластеризуем выборку библиотеки, чтобы всё равно получить осмысленные
миксы по звуку. Только чтение матрицы + запись плейлистов.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Callable

import numpy as np

from app.core.logging import get_logger

logger = get_logger("daily_mixes")
KIND = "daily_mix"


def _norm_rows(X):
    X = np.asarray(X, dtype=np.float32)
    if X.ndim == 1:
        X = X[None, :]
    n = np.linalg.norm(X, axis=1, keepdims=True)
    n = np.where(n > 0, n, 1.0)
    return X / n


def _kmeans(X: np.ndarray, k: int, *, iters: int = 15,
            seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    """Детерминированный kmeans++ для нормализованных CLAP-векторов."""
    X = _norm_rows(X)
    n = int(X.shape[0])
    k = max(1, min(int(k), n))
    rng = np.random.RandomState(seed)
    centers = [X[int(rng.randint(n))]]
    for _ in range(1, k):
        C = np.vstack(centers)
        d2 = np.min(1.0 - X @ C.T, axis=1)
        d2 = np.maximum(d2, 0.0)
        s = float(d2.sum())
        if s <= 1e-12:
            idx = int(rng.randint(n))
        else:
            idx = int(rng.choice(n, p=d2 / s))
        centers.append(X[idx])
    C = _norm_rows(np.vstack(centers))
    labels = np.zeros(n, dtype=np.int64)
    for _ in range(max(1, int(iters))):
        sims = X @ C.T
        new_labels = np.argmax(sims, axis=1)
        newC = []
        for j in range(k):
            mask = new_labels == j
            if not np.any(mask):
                # пустой кластер — оставляем прежний центр
                newC.append(C[j])
                continue
            v = X[mask].mean(axis=0)
            nv = float(np.linalg.norm(v))
            newC.append(v / nv if nv > 0 else C[j])
        C2 = _norm_rows(np.vstack(newC))
        if np.array_equal(new_labels, labels) and np.allclose(C2, C, atol=1e-6):
            labels, C = new_labels, C2
            break
        labels, C = new_labels, C2
    return C, labels


def _seed_ids(db, user_id: str, limit: int = 400) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    try:
        from app.db.models import Favorite
        for (tid,) in db.query(Favorite.track_id).filter(
                Favorite.user_id == str(user_id)).order_by(
                Favorite.created_at.desc()).limit(200).all():
            t = str(tid or "")
            if t and t not in seen:
                seen.add(t)
                ids.append(t)
    except Exception:
        pass
    try:
        from app.services import taste as _taste
        prof = _taste.user_profile(db, str(user_id), top_n=200)
        for row in (prof.get("top_tracks") or []):
            t = str(row.get("track_id") or "")
            if t and t not in seen:
                seen.add(t)
                ids.append(t)
                if len(ids) >= limit:
                    break
    except Exception:
        pass
    return ids[:limit]


def _labels_for_tags(db, ids: list[str]) -> list[str]:
    """2 главные подписи (настроение + жанр/инструмент) из CLAP-тегов треков."""
    try:
        from app.services import clap_tags as _ct
        tag_map = _ct.tags_for(db, ids, limit=5)
    except Exception:
        return []
    acc_mood: dict[str, float] = {}
    acc_other: dict[str, float] = {}
    for tags in (tag_map or {}).values():
        for t in tags:
            try:
                lab = str(t.get("label") or "").strip()
                cat = str(t.get("cat") or "")
                sc = float(t.get("score") or 0.0)
            except Exception:
                continue
            if not lab:
                continue
            target = acc_mood if cat == "mood" else acc_other
            target[lab] = target.get(lab, 0.0) + max(0.0, sc)
    out: list[str] = []
    for acc in (acc_mood, acc_other):
        if acc:
            best = sorted(acc.items(), key=lambda kv: -kv[1])[0][0]
            if best and best not in out:
                out.append(best)
    return out


def _library_index(db):
    try:
        from app.services import recall as _rc
    except Exception:
        return None
    got = None
    try:
        got = _rc._matrix_for_model("clap_audio", wait=1.5)
    except Exception:
        got = None
    if got is None:
        try:
            got = _rc._load_matrix_sync("clap_audio")
        except Exception:
            got = None
    if not got or got[0] is None or got[1] is None:
        return None
    ids, M, row_of = got
    if not row_of:
        row_of = {str(t): i for i, t in enumerate(ids)}
    return list(ids), M, row_of


def build_daily_mixes(db, user_id: str, *, n: int = 30, mixes: int = 4,
                      library_index=None,
                      seed_ids: list[str] | None = None,
                      now: date | None = None) -> dict[str, Any]:
    """Собрать k daily-mix плейлистов по CLAP-кластерам и сохранить в БД."""
    from sqlalchemy import or_
    from app.db.models import MediaUser, Playlist, PlaylistTrack

    uid = str(user_id)
    try:
        n = max(5, min(int(n or 30), 100))
        mixes = max(1, min(int(mixes or 4), 6))
    except (TypeError, ValueError):
        n, mixes = 30, 4
    idx = library_index if library_index is not None else _library_index(db)
    if idx is None:
        return {"ok": False, "error": "CLAP-матрица недоступна (нет эмбеддингов/recall)",
                "playlists": []}
    ids, M, row_of = idx
    ids = [str(x) for x in ids]
    M = np.asarray(M, dtype=np.float32)
    if M.ndim != 2 or M.shape[0] != len(ids) or len(ids) == 0:
        return {"ok": False, "error": "пустая CLAP-матрица", "playlists": []}

    seeds = list(seed_ids) if seed_ids is not None else _seed_ids(db, uid)
    seed_rows = []
    for s in seeds:
        ri = row_of.get(str(s))
        if ri is not None and ri < M.shape[0]:
            seed_rows.append(int(ri))
    mode = "clap_clusters"
    if seed_rows:
        X = M[seed_rows]
        if X.shape[0] > 400:
            X = X[:400]
        k = min(mixes, int(X.shape[0]))
    else:
        # cold start: кластеризуем выборку библиотеки (не всю — 3000 векторов)
        mode = "cold_clusters"
        rng = np.random.RandomState(42)
        take = min(len(ids), 3000)
        sample = rng.choice(len(ids), size=take, replace=False)
        X = M[sample]
        k = min(mixes, int(X.shape[0]))
    if k <= 0:
        return {"ok": False, "error": "недостаточно векторов для кластеров",
                "playlists": []}
    centers, _labels = _kmeans(X, k)

    try:
        from app.services import smart as _smart
        dis, bans = _smart._exclusions(db, uid)
    except Exception:
        dis, bans = set(), set()
    try:
        from app.services.artist_names import is_banned as _is_banned_tok

        def _is_banned_artist(nm) -> bool:
            return _is_banned_tok(nm, bans)
    except Exception:
        _ban_norm = {str(b or "").strip().lower() for b in bans if b}

        def _is_banned_artist(nm) -> bool:
            return bool(str(nm or "").strip().lower() in _ban_norm)
    try:
        from app.services import playable as _pl
        has_nav = bool(_pl.has_navidrome(db))
    except Exception:
        _pl = None
        has_nav = False
    from app.db.models import Track

    used: set[str] = set()
    built: list[dict[str, Any]] = []
    for ci in range(int(centers.shape[0])):
        c = centers[ci]
        sims = M @ c
        # берём верхний срез, затем фильтруем по метаданным
        want = min(len(ids), max(n * 6 + 100, 300))
        top_idx = np.argpartition(-sims, want - 1)[:want]
        top_idx = sorted((int(i) for i in top_idx),
                         key=lambda i: float(sims[i]), reverse=True)
        cand_ids = [ids[i] for i in top_idx]
        meta: dict[str, Any] = {}
        for pos in range(0, len(cand_ids), 500):
            chunk = cand_ids[pos:pos + 500]
            for t in db.query(Track).filter(Track.id.in_(chunk)).all():
                meta[str(t.id)] = t
        picks: list[str] = []
        for i in top_idx:
            tid = ids[i]
            if tid in used or tid in dis:
                continue
            t = meta.get(tid)
            if t is None:
                continue
            if _is_banned_artist(t.artist_name):
                continue
            if has_nav and _pl is not None and not _pl.is_playable(t.external_id):
                continue
            picks.append(tid)
            if len(picks) >= n:
                break
        if not picks:
            continue
        used.update(picks)
        built.append({"cue": ci, "tracks": picks,
                      "centroid": [round(float(x), 4) for x in c[:8]]})

    if not built:
        return {"ok": False, "error": "не удалось набрать треки для миксов",
                "playlists": []}

    # Мета сервера/пользователя и очистка старых daily-mix этого юзера.
    u = db.get(MediaUser, uid)
    server_id = str(u.server_id) if u is not None and u.server_id else None
    if not server_id:
        try:
            from app.services.media_server import resolve_active_server as _ras
            server_id = str(_ras(db).id)
        except Exception:
            server_id = None
    if not server_id:
        return {"ok": False, "error": "нет активного медиасервера", "playlists": []}
    try:
        old = db.query(Playlist).filter(
            Playlist.owner_user_id == uid,
            or_(Playlist.generated_playlist_type == KIND,
                Playlist.name.like("Daily Mix%"))).all()
        for pl in old:
            db.query(PlaylistTrack).filter(
                PlaylistTrack.playlist_id == pl.id).delete(
                synchronize_session=False)
            db.delete(pl)
        db.flush()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    today = now or date.today()
    gdate = datetime.combine(today, datetime.min.time())
    out: list[dict[str, Any]] = []
    for i, m in enumerate(built, 1):
        picks = m["tracks"]
        labels = _labels_for_tags(db, picks)
        suffix = (" · " + " · ".join(labels[:2])) if labels else ""
        name = f"Daily Mix {i}{suffix}"
        comment = (
            "CLAP-кластер по твоему звуку"
            + (f": {', '.join(labels)}" if labels else "")
            + f". {len(picks)} треков, ближайших по CLAP-эмбеддингу к центру кластера."
        )
        pl = Playlist(
            id=str(uuid.uuid4()), server_id=server_id, owner_user_id=uid,
            name=name[:512], comment=comment[:2000],
            is_auto_generated=True, generated_playlist_type=KIND,
            generated_for_date=gdate,
        )
        db.add(pl)
        db.flush()
        for pos, tid in enumerate(picks):
            db.add(PlaylistTrack(playlist_id=pl.id, track_id=tid, position=pos))
        out.append({"id": str(pl.id), "name": name, "comment": comment,
                    "tracks": len(picks), "track_ids": picks,
                    "labels": labels})
    db.commit()
    return {"ok": True, "mode": mode, "mixes": len(out),
            "seeds_used": len(seed_rows), "playlists": out}
