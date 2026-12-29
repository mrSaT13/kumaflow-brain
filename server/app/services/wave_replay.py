"""0.5.16: оффлайн-бенчмарк волны (replay по реальным сессиям PlayEvent).

Зачем: до этого улучшения скоринга проверялись «на глаз» по фидбеку, а
сравнить «стало лучше или хуже» было нечем. Здесь честный replay-протокол
без утечки будущего:

  * события берём из PlayEvent (play/complete/like/replay), режем на сессии
    (session_id или разрыв > 30 минут, как в recall);
  * для каждого пользователя с >= 2 сессиями каждая сессия, начиная со
    второй, — тест: история = ВСЕ его предыдущие сессии, цель = уникальные
    треки тестовой сессии;
  * каналы строят список кандидатов (без треков из истории):
      - popularity     — самые прослушиваемые треки (без сессий этого юзера);
      - cooccur_user   — пары «звучало рядом» ТОЛЬКО по прошлым сессиям
                         этого пользователя (0.5.16: пер-юзерный канал);
      - cooccur_global — пары по сессиям ДРУГИХ пользователей (то, что
                         раньше подмешивалось в волну неявно);
      - hybrid         — RRF-смесь трёх каналов (что даёт сочетание);
  * метрики: Recall@10, Recall@20, nDCG@10 (бинарная релевантность).

Никаких сетевых/CPU-тяжёлых зависимостей: чистый Python + SQLAlchemy.
Запуск (когда БД не под нагрузкой, например после merge):
    python -m app.verify_wave_replay --out /tmp/replay.json
    python -m app.verify_wave_replay --baseline /tmp/replay_old.json
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Iterable

REPLAY_VERSION = "0.5.16"
_GAP_SEC = 1800
_PAIR_WINDOW = 8
_MAX_SESSION_TRACKS = 100
_MAX_HISTORY_TRACKS = 200
# Исключаем из рекомендаций только «свежие» треки (как волна исключает
# текущую очередь/недавнее), а не всю историю: иначе co-occurrence не мог бы
# вернуть ничего, кроме уже игранного.
_RECENT_EXCLUDE = 40
_CUTOFFS = (10, 20)


# ---------------------------------------------------------------------------
# Подготовка сессий
# ---------------------------------------------------------------------------

def sessionize(rows: Iterable[tuple]) -> list[dict[str, Any]]:
    """[(user_id, session_id|None, track_id, created_at)] -> сессии.

    Строки могут быть в любом порядке; сортируем по времени. Без session_id
    сессия рвётся при разрыве > 30 мин (как recall._build_cooccur_sync).
    Возвращает список {user_id, ts, tracks:[tid,...]} в хронологическом порядке.
    """
    clean = []
    for uid, sid, tid, when in rows:
        if not tid:
            continue
        clean.append((str(uid or ""), str(sid) if sid else None,
                      str(tid), when))
    clean.sort(key=lambda r: (r[3] or datetime.min))
    out: list[dict[str, Any]] = []
    cur_by_user: dict[str, dict[str, Any]] = {}
    last_by_user: dict[str, Any] = {}
    for uid, sid, tid, when in clean:
        if sid:
            key = f"sid:{sid}"
            # session_id может повторяться у разных юзеров — ключ с uid
            cur = cur_by_user.get(f"{uid}|{key}")
            if cur is None:
                cur = {"user_id": uid, "ts": when,
                       "tracks": [], "_sid": key}
                cur_by_user[f"{uid}|{key}"] = cur
                out.append(cur)
            cur["tracks"].append(tid)
            last_by_user[uid] = when
            continue
        prev = last_by_user.get(uid)
        gap = False
        if prev is not None and when is not None:
            try:
                gap = (when - prev).total_seconds() > _GAP_SEC
            except Exception:
                gap = False
        cur = cur_by_user.get(f"{uid}|derived")
        if cur is None or gap:
            cur = {"user_id": uid, "ts": when, "tracks": [], "_sid": None}
            cur_by_user[f"{uid}|derived"] = cur
            out.append(cur)
        cur["tracks"].append(tid)
        last_by_user[uid] = when
    # дедуп треков внутри сессии (порядок сохраняем), обрезаем длину
    for s in out:
        seen: set[str] = set()
        uniq: list[str] = []
        for tid in s["tracks"]:
            if tid not in seen:
                seen.add(tid)
                uniq.append(tid)
            if len(uniq) >= _MAX_SESSION_TRACKS:
                break
        s["tracks"] = uniq
    out.sort(key=lambda s: (s["user_id"], s["ts"] or datetime.min))
    return [s for s in out if s["tracks"]]


def _pairs_from_sessions(sessions: list[dict[str, Any]],
                         skip_user: str | None = None) -> tuple[dict, dict]:
    """Пары (a,b)->count и популярность (число сессий с треком)."""
    pair_cnt: dict[tuple[str, str], int] = defaultdict(int)
    pop: dict[str, int] = defaultdict(int)
    for s in sessions:
        if skip_user is not None and s["user_id"] == skip_user:
            continue
        seq = list(s["tracks"])[:_MAX_SESSION_TRACKS]
        for t in set(seq):
            pop[t] += 1
        for i in range(len(seq)):
            for j in range(i + 1, min(i + _PAIR_WINDOW, len(seq))):
                a, b = seq[i], seq[j]
                if a == b:
                    continue
                pair_cnt[(a, b)] += 1
                pair_cnt[(b, a)] += 1
    return pair_cnt, pop


def _pair_neighbors(pair_cnt: dict[tuple[str, str], int],
                    pop: dict[str, int], history: list[str],
                    exclude: set[str] | None = None,
                    k: int = 50) -> list[str]:
    """Соседи истории по нормированным парам (count / sqrt(pop_a*pop_b)).

    history — опорные треки (вся история пользователя/недавние);
    exclude — что нельзя рекомендовать (свежая очередь, как в волне).
    Старые треки из истории рекомендовать можно (кроме exclude): иначе
    пер-юзерный канал не мог бы вернуть ничего, кроме уже игранного —
    его пары целиком состоят из истории.
    """
    hist = list(dict.fromkeys(history))[-_MAX_HISTORY_TRACKS:]
    hset = set(hist)
    xset = set(exclude or ())
    scores: dict[str, float] = defaultdict(float)
    # один проход по парам: для бенчмарка на десятки тысяч пар это ок
    for (a, b), c in pair_cnt.items():
        if a in hset and b not in xset and c >= 2:
            pa = float(pop.get(a, 0) or 0)
            pb = float(pop.get(b, 0) or 0)
            if pa > 0 and pb > 0:
                scores[b] += c / math.sqrt(pa * pb)
    return [t for t, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:k]]


def _top_popular(pop: dict[str, int], exclude: set[str], k: int = 50) -> list[str]:
    return [t for t, _ in sorted(pop.items(), key=lambda kv: -kv[1])
            if t not in exclude][:k]


def _rrf(lists: list[list[str]], k: int = 50, c: int = 60,
         weights: list[float] | None = None) -> list[str]:
    acc: dict[str, float] = defaultdict(float)
    for i, lst in enumerate(lists):
        w = 1.0
        if weights and i < len(weights):
            try:
                w = float(weights[i])
            except (TypeError, ValueError):
                w = 1.0
        if w <= 0:
            continue
        for rank, tid in enumerate(lst):
            acc[tid] += w / (c + rank + 1)
    return [t for t, _ in sorted(acc.items(), key=lambda kv: -kv[1])[:k]]


def _hist_vec(index, hist_list: list[str], max_seeds: int = 8):
    """Средний вектор последних знакомых треков истории по индексу (ids, M[, row_of])."""
    try:
        import numpy as _np
        ids, M = index[0], index[1]
        row_of = index[2] if len(index) > 2 and index[2] else {
            str(t): i for i, t in enumerate(ids)}
        rows = []
        for tid in reversed(hist_list):
            ri = row_of.get(str(tid))
            if ri is not None:
                rows.append(M[ri])
                if len(rows) >= max_seeds:
                    break
        if not rows:
            return None
        q = _np.mean(_np.vstack(rows), axis=0).astype("float32")
        n = float(_np.linalg.norm(q))
        return (q / n) if n > 0 else None
    except Exception:
        return None


def _index_neighbors(index, hist_list: list[str], exclude: set[str],
                     k: int) -> list[str]:
    """kNN по готовой матрице эмбеддингов/тегов от среднего истории пользователя."""
    try:
        import numpy as _np
        q = _hist_vec(index, hist_list)
        if q is None:
            return []
        ids, M = index[0], index[1]
        sims = M @ q
        kk = min(int(k) + len(exclude) + 4, sims.shape[0])
        if kk <= 0:
            return []
        top = _np.argpartition(-sims, kk - 1)[:kk]
        top = sorted((int(i) for i in top),
                     key=lambda i: float(sims[i]), reverse=True)
        out: list[str] = []
        for i in top:
            tid = str(ids[i])
            if tid in exclude:
                continue
            if float(sims[i]) <= 0.0:
                break
            out.append(tid)
            if len(out) >= k:
                break
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Метрики
# ---------------------------------------------------------------------------

def metrics_for(recommended: list[str], target: set[str]) -> dict[str, float]:
    """Recall@10/20 и nDCG@10 при бинарной релевантности (цель = сессия)."""
    out: dict[str, float] = {}
    n_rel = len(target)
    if n_rel == 0:
        return {"recall@10": 0.0, "recall@20": 0.0, "ndcg@10": 0.0}
    for cut in _CUTOFFS:
        hits = sum(1 for t in recommended[:cut] if t in target)
        out[f"recall@{cut}"] = hits / float(n_rel)
    dcg = 0.0
    for i, t in enumerate(recommended[:10]):
        if t in target:
            dcg += 1.0 / math.log2(i + 2)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(min(n_rel, 10)))
    out["ndcg@10"] = (dcg / idcg) if idcg > 0 else 0.0
    return out


def _avg_metrics(acc: dict[str, dict[str, float]], count: int) -> dict[str, float]:
    if count <= 0:
        return {"recall@10": 0.0, "recall@20": 0.0, "ndcg@10": 0.0}
    return {k: round(sum(v.get(k, 0.0) for v in acc.values()) / count, 4)
            for k in ("recall@10", "recall@20", "ndcg@10")}


# ---------------------------------------------------------------------------
# Главная функция
# ---------------------------------------------------------------------------

def replay_from_sessions(sessions: list[dict[str, Any]],
                         top_k: int = 50,
                         recent_exclude: int = _RECENT_EXCLUDE,
                         clap_index=None, tag_index=None) -> dict[str, Any]:
    """Чистый расчёт по уже нарезанным сессиям (удобно тестировать).

    recent_exclude — сколько последних уникальных треков истории исключать
    из рекомендаций (аналог текущей очереди волны). Всё более старое может
    быть рекомендовано снова — как в реальной волне.
    """
    recent_exclude = max(0, int(recent_exclude))
    by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in sessions:
        by_user[s["user_id"]].append(s)
    for uid in by_user:
        by_user[uid].sort(key=lambda s: s["ts"] or datetime.min)

    # 0.5.18: в replay добавляются реальные каналы волны — CLAP kNN и
    # zero-shot теги (если индексы переданы). Без них поведение 1в1 как 0.5.16.
    channels_list = ["popularity", "cooccur_user", "cooccur_global"]
    if clap_index is not None:
        channels_list.append("clap_knn")
    if tag_index is not None:
        channels_list.append("tags")
    channels_list.append("hybrid")
    channels = tuple(channels_list)
    acc: dict[str, dict[str, dict[str, float]]] = {ch: {} for ch in channels}
    evaluated = 0
    tested_users = 0
    per_user: dict[str, int] = {}
    global_cache: dict[str, tuple[dict, dict]] = {}

    for uid, usessions in by_user.items():
        if len(usessions) < 2:
            continue
        tested_users += 1
        # глобальные пары без сессий этого пользователя (честное «чужое»)
        if uid not in global_cache:
            global_cache[uid] = _pairs_from_sessions(sessions, skip_user=uid)
        g_pairs, g_pop = global_cache[uid]
        # история пользователя пополняется по мере роста тестовых сессий
        u_pairs: dict[tuple[str, str], int] = defaultdict(int)
        u_pop: dict[str, int] = defaultdict(int)
        history: list[str] = []
        for idx, s in enumerate(usessions):
            if idx > 0:
                target = set(s["tracks"])
                hist_list = list(dict.fromkeys(history))[-_MAX_HISTORY_TRACKS:]
                rec_excl = set(hist_list[-recent_exclude:]) if recent_exclude else set()
                pop_rec = _top_popular(g_pop, rec_excl, k=top_k)
                user_rec = _pair_neighbors(dict(u_pairs), dict(u_pop),
                                           hist_list, exclude=rec_excl,
                                           k=top_k)
                glob_rec = _pair_neighbors(g_pairs, g_pop, hist_list,
                                           exclude=rec_excl, k=top_k)
                clap_rec = (_index_neighbors(clap_index, hist_list, rec_excl, top_k)
                            if clap_index is not None else [])
                tag_rec = (_index_neighbors(tag_index, hist_list, rec_excl, top_k)
                           if tag_index is not None else [])
                # 0.5.18: гибрид персонально-взвешенный — личный cooccur/CLAP/теги
                # весят больше, чем глобальная популярность и чужие сессии.
                # Без новых индексов веса те же, что и раньше (1:1:1).
                if clap_index is None and tag_index is None:
                    hyb_rec = _rrf([user_rec, glob_rec, pop_rec], k=top_k)
                else:
                    _lists = [user_rec, glob_rec, pop_rec]
                    _w = [1.0, 0.35, 0.35]
                    if clap_index is not None:
                        _lists.append(clap_rec)
                        _w.append(0.9)
                    if tag_index is not None:
                        _lists.append(tag_rec)
                        _w.append(0.7)
                    hyb_rec = _rrf(_lists, k=top_k, weights=_w)
                recs = {"popularity": pop_rec, "cooccur_user": user_rec,
                        "cooccur_global": glob_rec, "hybrid": hyb_rec}
                if clap_index is not None:
                    recs["clap_knn"] = clap_rec
                if tag_index is not None:
                    recs["tags"] = tag_rec
                for ch, rec in recs.items():
                    acc[ch][f"{uid}:{idx}"] = metrics_for(rec, target)
                evaluated += 1
                per_user[uid] = per_user.get(uid, 0) + 1
            # добавляем текущую сессию в историю/статистику пользователя
            seq = list(s["tracks"])[:_MAX_SESSION_TRACKS]
            for t in set(seq):
                u_pop[t] += 1
            for i in range(len(seq)):
                for j in range(i + 1, min(i + _PAIR_WINDOW, len(seq))):
                    a, b = seq[i], seq[j]
                    if a == b:
                        continue
                    u_pairs[(a, b)] += 1
                    u_pairs[(b, a)] += 1
            for t in s["tracks"]:
                if t not in history:
                    history.append(t)
            if len(history) > _MAX_HISTORY_TRACKS * 2:
                history = history[-_MAX_HISTORY_TRACKS:]

    out: dict[str, Any] = {
        "version": REPLAY_VERSION,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "protocol": "leave-future-out by session; user co-occurrence uses only "
                    "prior sessions; global uses other users only; last "
                    f"{recent_exclude} unique history tracks excluded; binary "
                    "relevance = test session tracks",
        "params_recent_exclude": recent_exclude,
        "sessions_evaluated": evaluated,
        "users_evaluated": tested_users,
        "sessions_per_user": per_user,
        "channels": {ch: _avg_metrics(acc[ch], evaluated)
                     for ch in channels},
    }
    # лучший канал — чтобы CLI/веб сразу видели, что реально работает
    try:
        out["best_channel"] = max(
            channels, key=lambda ch: out["channels"][ch]["ndcg@10"])
    except Exception:
        out["best_channel"] = None
    return out


def run_replay(db, *, user_id: str | None = None, max_events: int = 120000,
               top_k: int = 50,
               recent_exclude: int = _RECENT_EXCLUDE) -> dict[str, Any]:
    """Загрузить PlayEvent из БД и прогнать replay. Только чтение."""
    from app.db.models import PlayEvent

    q = db.query(PlayEvent.user_id, PlayEvent.session_id, PlayEvent.track_id,
                 PlayEvent.created_at).filter(
        PlayEvent.action.in_(("play", "complete", "like", "replay")))
    if user_id:
        q = q.filter(PlayEvent.user_id == str(user_id))
    rows = q.order_by(PlayEvent.created_at.desc()).limit(
        max(1, int(max_events))).all()
    sessions = sessionize(list(reversed(rows)))
    # 0.5.18: реальные каналы волны. Индексы read-only, ошибка/пустая база ->
    # канал просто не добавляется (старые 4 канала остаются).
    clap_index = None
    tag_index = None
    try:
        from app.services import recall as _rc
        got = _rc._load_matrix_sync("clap_audio")
        if got and got[0] and got[1] is not None:
            clap_index = got
    except Exception:
        clap_index = None
    try:
        from app.services import clap_tags as _ct
        got = _ct._load_index_sync()
        if got and got[0] and got[1] is not None:
            ids, mat = got[0], got[1]
            tag_index = (ids, mat, {str(t): i for i, t in enumerate(ids)})
    except Exception:
        tag_index = None
    res = replay_from_sessions(sessions, top_k=top_k,
                               recent_exclude=recent_exclude,
                               clap_index=clap_index, tag_index=tag_index)
    res["params"] = {"user_id": user_id, "max_events": int(max_events),
                     "top_k": int(top_k), "events_used": len(rows),
                     "recent_exclude": recent_exclude,
                     "clap_knn": clap_index is not None,
                     "tags": tag_index is not None}
    return res


def compare_results(current: dict, baseline: dict) -> dict[str, Any]:
    """Разница метрик current - baseline по каналам (для CLI/отчёта)."""
    out: dict[str, Any] = {}
    for ch, vals in (current.get("channels") or {}).items():
        base = ((baseline.get("channels") or {}).get(ch) or {})
        out[ch] = {m: round(float(v) - float(base.get(m, 0.0) or 0.0), 4)
                   for m, v in (vals or {}).items()}
    return out
