"""Многоканальный recall для волны: кандидаты из ВСЕЙ библиотеки, а не случайные 2000.

Почему это НЕ положит Postgres (главный страх):
  * Матрица векторов грузится из БД ОДИН раз на процесс (один последовательный
    scan track_embeddings), дальше живёт в RAM. Обновление — раз в 30 минут в
    фоновом потоке; старая матрица обслуживает запросы, пока новая не готова.
  * k-NN — numpy matmul в RAM (~5-30 мс на 79k x 512), НОЛЬ SQL на запрос.
  * Случайная квота берётся из кэшированного списка playable id (один scan
    раз в 30 мин), а не ORDER BY random() по всей таблице на каждый запрос.
  * Co-occurrence («что звучало рядом с чем») строится из PlayEvent раз в час
    в фоне и отдаётся из dict в RAM.

Итог: нагрузка на Postgres ПАДАЕТ, а не растёт — убираем per-request
ORDER BY random() (полный скан+сортировка 79k строк) и per-request загрузку
blob-векторов для пула.

Всё включается флагом (AppSetting 'recall' / env RECALL_ENABLED), по умолчанию
ВЫКЛЮЧЕНО. Любая ошибка -> ([], {}), вызывающий код падает на старую сборку пула.
Новых зависимостей нет: numpy уже в requirements.txt.
"""
from __future__ import annotations

import os
import random
import threading
import time
from collections import defaultdict

# ---------------------------------------------------------------------------
# Флаги (паттерн automation.py: AppSetting + TTL-кэш + env-фолбэк)
# ---------------------------------------------------------------------------

_FLAGS_KEY = "recall"
_FLAGS_TTL_SEC = 30.0
_flags_cache: dict = {"at": 0.0, "val": None}

DEFAULTS = {
    "enabled": False,          # главный тумблер; без него сервис — no-op
    "model": "clap_audio",     # какая модель эмбеддингов для k-NN
    "knn": 300,                # кап канала k-NN по векторам
    "cooccur": 200,            # кап канала co-occurrence
    "collab": 150,             # кап коллаборативного канала (id передаёт вызывающий)
    "random_quota": 0.15,      # доля случайного добора внутри окна скоринга
    "matrix_ttl_sec": 1800,    # обновление матрицы, сек
    "cooccur_ttl_sec": 3600,   # обновление co-occurrence, сек
}


def _np():
    try:
        import numpy as np  # type: ignore
        return np
    except Exception:
        return None


def get_flags(db=None) -> dict:
    now = time.monotonic()
    if _flags_cache["val"] is not None and now - _flags_cache["at"] < _FLAGS_TTL_SEC:
        return _flags_cache["val"]
    val = dict(DEFAULTS)
    try:
        if os.environ.get("RECALL_ENABLED", "").strip() in ("1", "true", "yes"):
            val["enabled"] = True
    except Exception:
        pass
    try:
        from app.db.models import AppSetting
        if db is not None:
            row = db.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
        else:
            from app.db.database import session_scope
            with session_scope() as s:
                row = s.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
        if row is not None and isinstance(row.value, dict):
            for k in DEFAULTS:
                if k in row.value:
                    val[k] = row.value[k]
    except Exception:
        pass
    # Аккуратные границы: веб-панель может прислать что угодно.
    try:
        val["enabled"] = bool(val.get("enabled"))
        val["knn"] = min(max(int(val.get("knn") or 0), 0), 2000)
        val["cooccur"] = min(max(int(val.get("cooccur") or 0), 0), 2000)
        val["collab"] = min(max(int(val.get("collab") or 0), 0), 2000)
        val["random_quota"] = min(max(float(val.get("random_quota") or 0.0), 0.0), 1.0)
        val["matrix_ttl_sec"] = min(max(int(val.get("matrix_ttl_sec") or 1800), 60), 86400)
        val["cooccur_ttl_sec"] = min(max(int(val.get("cooccur_ttl_sec") or 3600), 60), 86400)
    except Exception:
        pass
    _flags_cache["at"] = now
    _flags_cache["val"] = val
    return val


def enabled(db=None) -> bool:
    try:
        return bool(get_flags(db).get("enabled"))
    except Exception:
        return False


def set_flags(db, patch: dict) -> dict:
    """Админская запись флагов (можно дернуть из shell или веб-панели)."""
    from app.db.models import AppSetting
    cur = dict(DEFAULTS)
    row = db.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
    if row is not None and isinstance(row.value, dict):
        cur.update(row.value)
    for k, v in (patch or {}).items():
        if k in DEFAULTS:
            cur[k] = v
    if row is None:
        db.add(AppSetting(key=_FLAGS_KEY, value=cur))
    else:
        row.value = cur
    db.commit()
    _flags_cache["val"] = None
    return cur


# ---------------------------------------------------------------------------
# Матрица эмбеддингов в RAM (load once, refresh in background)
# ---------------------------------------------------------------------------

_M: dict = {"ids": None, "matrix": None, "row_of": None, "at": 0.0,
            "loading": False, "none_at": 0.0, "model": None, "load_ms": 0}
_M_LOCK = threading.Lock()
_NEG_TTL_SEC = 120.0


def _load_matrix_sync(model: str):
    """Один последовательный scan track_embeddings. Возвращает (ids, M, row_of)."""
    np = _np()
    if np is None:
        return None
    from app.db.database import session_scope
    from app.db.models import TrackEmbedding
    t0 = time.monotonic()
    with session_scope() as db:
        rows = db.query(TrackEmbedding.track_id, TrackEmbedding.vector,
                        TrackEmbedding.dim).filter(
            TrackEmbedding.model == model).all()
    ids: list[str] = []
    vecs = []
    for tid, blob, dim in rows:
        try:
            v = np.frombuffer(blob, dtype=np.float32)
            if int(dim or 0) <= 0 or v.shape[0] != int(dim):
                continue
            n = float(np.linalg.norm(v))
            if n == 0.0 or not (n == n):
                continue
            ids.append(str(tid))
            vecs.append(v / n)
        except Exception:
            continue
    if not vecs:
        return None
    M = np.ascontiguousarray(np.vstack(vecs), dtype=np.float32)
    row_of = {t: i for i, t in enumerate(ids)}
    _M["load_ms"] = int((time.monotonic() - t0) * 1000)
    return ids, M, row_of


def _refresh_matrix_bg(model: str):
    def _run():
        try:
            res = _load_matrix_sync(model)
            with _M_LOCK:
                if res is not None:
                    _M["ids"], _M["matrix"], _M["row_of"] = res
                    _M["model"] = model
                    _M["at"] = time.monotonic()
                    _M["none_at"] = 0.0
                else:
                    _M["none_at"] = time.monotonic()
        except Exception:
            with _M_LOCK:
                _M["none_at"] = time.monotonic()
        finally:
            with _M_LOCK:
                _M["loading"] = False
    threading.Thread(target=_run, daemon=True, name="recall-matrix").start()


def get_matrix(db=None):
    """Матрица или None (ещё грузится / нет данных). Никогда не блокирует запрос."""
    np = _np()
    if np is None:
        return None
    model = str(get_flags(db).get("model") or "clap_audio")
    ttl = float(get_flags(db).get("matrix_ttl_sec") or 1800)
    now = time.monotonic()
    with _M_LOCK:
        fresh = (_M["matrix"] is not None and _M["model"] == model
                 and now - _M["at"] < ttl)
        if fresh:
            return _M["ids"], _M["matrix"], _M["row_of"]
        if _M["loading"]:
            # stale-while-revalidate: отдаём старую, если есть
            if _M["matrix"] is not None and _M["model"] == model:
                return _M["ids"], _M["matrix"], _M["row_of"]
            return None
        if now - _M["none_at"] < _NEG_TTL_SEC and _M["matrix"] is None:
            return None
        _M["loading"] = True
    _refresh_matrix_bg(model)
    with _M_LOCK:
        if _M["matrix"] is not None and _M["model"] == model:
            return _M["ids"], _M["matrix"], _M["row_of"]
    return None


def knn(query_ids: list[str], k: int = 300, exclude=frozenset(),
        db=None) -> list[str]:
    """k-NN по всей библиотеке в RAM. Multi-query: объединение top-k каждого
    опорного трека (сиды + сессия), а не косинус к центроиду — трек, похожий
    на ОДИН конкретный любимый, не теряется в среднем."""
    got = get_matrix(db)
    if got is None or not query_ids:
        return []
    np = _np()
    ids, M, row_of = got
    exclude = set(exclude or ())
    qrows = [row_of[str(q)] for q in query_ids if str(q) in row_of]
    if not qrows:
        return []
    k = max(1, min(int(k), 2000))
    per_q = max(8, k // len(qrows) + 4)
    best: dict[str, float] = {}
    for ri in qrows[:8]:  # не больше 8 опор — дороже, а точнее почти нет
        q = M[ri]
        sims = M @ q  # BLAS matmul, ~миллисекунды на 79k x 512
        kk = min(per_q, sims.shape[0] - 1)
        if kk <= 0:
            continue
        top = np.argpartition(-sims, kk)[:kk + 1]
        for j in top:
            tid = ids[int(j)]
            if tid in exclude or int(j) == ri:
                continue
            s = float(sims[int(j)])
            if s > best.get(tid, -2.0):
                best[tid] = s
    out = sorted(best, key=best.get, reverse=True)[:k]
    return out


def _matrix_for_model(model: str, wait: float = 0.0):
    """0.5.17: матрица конкретной модели эмбеддингов для якорного kNN.

    В отличие от get_matrix(), умеет синхронно дождаться первой загрузки
    (`wait` секунд): радио по якорю не должно в первый раз молча остаться
    без CLAP-соседей только потому, что матрица ещё не в RAM. Никогда не
    бросает: нет numpy/модели/данных -> None (вызывающий откатится на fallback).
    """
    np = _np()
    if np is None:
        return None
    try:
        deadline = time.monotonic() + max(0.0, float(wait or 0.0))
        while True:
            with _M_LOCK:
                if _M["matrix"] is not None and _M["model"] == model:
                    return _M["ids"], _M["matrix"], _M["row_of"]
                loading = bool(_M["loading"])
                if not loading and float(wait or 0.0) <= 0.0:
                    return None
                do_load = not loading
                if do_load:
                    _M["loading"] = True
            if do_load:
                try:
                    res = _load_matrix_sync(model)
                    with _M_LOCK:
                        if res is not None:
                            _M["ids"], _M["matrix"], _M["row_of"] = res
                            _M["model"] = model
                            _M["at"] = time.monotonic()
                            _M["none_at"] = 0.0
                        else:
                            _M["none_at"] = time.monotonic()
                finally:
                    with _M_LOCK:
                        _M["loading"] = False
                with _M_LOCK:
                    if _M["matrix"] is not None and _M["model"] == model:
                        return _M["ids"], _M["matrix"], _M["row_of"]
                return None
            # Матрицу грузит другой поток — ждём до дедлайна.
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
    except Exception:
        return None


def _embedding_models(preferred: str | None, db=None) -> list[str]:
    try:
        pref = str(preferred or get_flags(db).get("model") or "clap_audio")
    except Exception:
        pref = str(preferred or "clap_audio")
    out = [pref]
    if pref != "clap_text":
        out.append("clap_text")
    return out


def anchor_knn(query_ids: list[str], k: int = 200, exclude=frozenset(),
               db=None, model: str | None = None, wait: float = 2.5
               ) -> tuple[list[tuple[str, float]], str]:
    """0.5.17: CLAP kNN от якоря с оценками сходства (для anchor-движка).

    Сначала пробуем основную модель recall (clap_audio), если её матрицы нет
    или она пуста — clap_text. Возвращает ([(track_id, cos)], модель).
    Ошибка/нет матрицы -> ([], "") — вызывающий откатится на старый добор.
    """
    np = _np()
    try:
        qids = [str(q) for q in (query_ids or []) if q]
    except Exception:
        qids = []
    if np is None or not qids:
        return [], ""
    got = None
    used = ""
    for mname in _embedding_models(model, db):
        got = _matrix_for_model(mname, wait=wait)
        if got is not None:
            used = mname
            break
    if got is None:
        return [], ""
    try:
        ids, M, row_of = got
        exclude_set = {str(x) for x in (exclude or ())}
        qrows: list[int] = []
        for q in qids:
            ri = row_of.get(q)
            if ri is not None and ri not in qrows:
                qrows.append(ri)
        if not qrows:
            return [], used
        kk_req = max(1, min(int(k), 2000))
        per_q = max(8, kk_req // len(qrows) + 4)
        best: dict[str, float] = {}
        for ri in qrows[:8]:
            q = M[ri]
            sims = M @ q
            kk = min(per_q, sims.shape[0] - 1)
            if kk <= 0:
                continue
            top = np.argpartition(-sims, kk)[:kk + 1]
            for j in top:
                j = int(j)
                tid = ids[j]
                if tid in exclude_set or j == ri:
                    continue
                s = float(sims[j])
                if s > best.get(tid, -2.0):
                    best[tid] = s
        out = sorted(best.items(), key=lambda kv: kv[1], reverse=True)[:kk_req]
        return out, used
    except Exception:
        return [], ""


def text_knn(db, text: str, k: int = 100, exclude=frozenset(),
             model: str | None = None, wait: float = 2.0
             ) -> tuple[list[tuple[str, float]], str]:
    """0.5.17: zero-shot текстовый запрос → аудио-эмбеддинги CLAP (kNN в RAM).

    Нужен, чтобы радио по настроению/занятию/десятилетию находило треки «по
    смыслу» даже там, где нет жанра/фич или они врут. Только настоящий CLAP
    текст (ONNX+токенизатор): хеш-фолбэк дал бы случайные соседей.
    """
    np = _np()
    qtext = str(text or "").strip()
    if np is None or not qtext:
        return [], ""
    got = None
    used = ""
    for mname in _embedding_models(model, db):
        got = _matrix_for_model(mname, wait=wait)
        if got is not None:
            used = mname
            break
    if got is None:
        return [], ""
    try:
        ids, M, row_of = got
        from app.services import clap as _clap

        if not _clap.text_semantic_available():
            return [], ""
        vec = _clap.get_text_embedding(qtext, dim=int(M.shape[1]))
        if not vec:
            return [], ""
        qv = np.asarray(vec, dtype=np.float32)
        nq = float(np.linalg.norm(qv))
        if nq <= 0 or qv.shape[0] != M.shape[1]:
            return [], ""
        qv = qv / nq
        sims = M @ qv
        exclude_set = {str(x) for x in (exclude or ())}
        kk_req = max(1, min(int(k), 2000))
        kk = min(kk_req + len(exclude_set), sims.shape[0] - 1)
        if kk <= 0:
            return [], used
        top = np.argpartition(-sims, kk)[:kk + 1]
        top = sorted((int(i) for i in top), key=lambda i: float(sims[i]), reverse=True)
        out: list[tuple[str, float]] = []
        for i in top:
            s = float(sims[i])
            if s <= 0.0:
                break
            tid = ids[i]
            if tid in exclude_set:
                continue
            out.append((tid, s))
            if len(out) >= kk_req:
                break
        return out, used
    except Exception:
        return [], ""


# ---------------------------------------------------------------------------
# Co-occurrence: «что звучало рядом» из PlayEvent (обучаемый канал на своих данных)
# ---------------------------------------------------------------------------

_C: dict = {"map": None, "at": 0.0, "loading": False, "pairs": 0, "items": 0}
# 0.5.16: пер-юзерные карты co-occurrence. Раньше карта была ОДНА на процесс
# и строилась по PlayEvent ВСЕХ пользователей: «рядом с твоим треком звучало»
# на самом деле означало «рядом с чужим треком», т.е. скрытый канал чужих
# сигналов в волне (даже при выключенной коллаборации). Теперь по умолчанию
# каждый пользователь учится только на своих сессиях; общая карта остаётся
# только явным cross_user=True (коллаборация с opt-in).
_CU: dict[str, dict] = {}
_C_LOCK = threading.Lock()
_CU_LOCK = threading.Lock()
_CU_MAX = 32                # сколько пер-юзерных карт держим в RAM
_SESSION_GAP_SEC = 1800     # без session_id: разрыв >30 мин = новая сессия
_PAIR_WINDOW = 8            # пары внутри окна 8 треков
_TOP_NEIGHBORS = 50
_MAX_EVENTS = 300000


def _build_cooccur_sync(user_id: str | None = None, *,
                        with_meta: bool = False):
    """Карта «что звучало рядом». user_id=None — по всем (cross-user, opt-in).

    user_id задан -> только сессии этого пользователя: личный канал, не
    зависит от соседей и не тащит их вкусы в волну.
    Возвращает dict {track_id: [(neighbor, score)]}; with_meta=True ->
    (dict, pairs, items) для status/фонового обновления (старые вызовы
    `_build_cooccur_sync()` без аргументов получают dict, как раньше).
    """
    from app.db.database import session_scope
    from app.db.models import PlayEvent
    with session_scope() as db:
        q = db.query(PlayEvent.user_id, PlayEvent.session_id,
                     PlayEvent.track_id, PlayEvent.created_at).filter(
            PlayEvent.action.in_(("play", "complete", "like", "replay")))
        if user_id is not None:
            q = q.filter(PlayEvent.user_id == str(user_id))
        rows = q.order_by(PlayEvent.created_at.desc()).limit(_MAX_EVENTS).all()
    # Группировка по сессиям. Без session_id сессии выводятся по разрывам
    # >30 мин; текущий derived-ключ хранится на юзера, иначе события после
    # разрыва склеились бы с событиями до разрыва (утро + вечер = ложные пары).
    sessions: dict = defaultdict(list)
    last_seen: dict = {}
    derived: dict = {}
    for uid, sid, tid, when in reversed(rows):
        uid, tid = str(uid), str(tid)
        if sid:
            key = (uid, str(sid))
        else:
            prev = last_seen.get(uid)
            new_session = prev is None
            if not new_session and when is not None:
                try:
                    new_session = (when - prev).total_seconds() > _SESSION_GAP_SEC
                except Exception:
                    new_session = False
            if new_session or uid not in derived:
                ts = int(when.timestamp()) if when is not None else 0
                derived[uid] = (uid, "_d_%d" % ts)
            key = derived[uid]
        if when is not None:
            last_seen[uid] = when
        sessions[key].append(tid)
    pair_cnt: dict = defaultdict(int)
    pop: dict = defaultdict(int)
    for seq in sessions.values():
        seq = seq[:100]
        for t in set(seq):
            pop[t] += 1
        for i in range(len(seq)):
            for j in range(i + 1, min(i + _PAIR_WINDOW, len(seq))):
                a, b = seq[i], seq[j]
                if a == b:
                    continue
                pair_cnt[(a, b)] += 1
                pair_cnt[(b, a)] += 1
    # косинус на бинарных векторах сессий: count / sqrt(pop_a * pop_b)
    import math
    neigh: dict = defaultdict(list)
    for (a, b), c in pair_cnt.items():
        if c < 2:  # единичная встреча — шум
            continue
        s = c / math.sqrt(float(pop[a]) * float(pop[b]))
        neigh[a].append((b, s))
    out = {}
    for a, lst in neigh.items():
        lst.sort(key=lambda x: x[1], reverse=True)
        out[a] = lst[:_TOP_NEIGHBORS]
    if with_meta:
        return out, len(pair_cnt), len(out)
    return out


def _refresh_cooccur_bg(user_id: str | None = None):
    def _run():
        try:
            m, pairs, items = _build_cooccur_sync(user_id, with_meta=True)
            now = time.monotonic()
            if user_id is None:
                with _C_LOCK:
                    _C["map"] = m
                    _C["pairs"] = pairs
                    _C["items"] = items
                    _C["at"] = now
            else:
                with _CU_LOCK:
                    ent = _CU.get(str(user_id))
                    if ent is None:
                        ent = {"map": None, "at": 0.0, "loading": False,
                               "pairs": 0, "items": 0}
                        _CU[str(user_id)] = ent
                    ent["map"] = m
                    ent["pairs"] = pairs
                    ent["items"] = items
                    ent["at"] = now
                    # LRU-подобное ограничение: давно не обновлявшиеся — вон.
                    if len(_CU) > _CU_MAX:
                        for k in sorted(_CU, key=lambda x: _CU[x].get("at", 0.0)
                                        )[:len(_CU) - _CU_MAX]:
                            if k != str(user_id):
                                _CU.pop(k, None)
        except Exception:
            pass
        finally:
            if user_id is None:
                with _C_LOCK:
                    _C["loading"] = False
            else:
                with _CU_LOCK:
                    ent = _CU.get(str(user_id))
                    if ent is not None:
                        ent["loading"] = False
    threading.Thread(target=_run, daemon=True, name="recall-cooccur").start()


def get_cooccur(db=None, user_id: str | None = None,
                cross_user: bool = False):
    """Карта co-occurrence. По умолчанию (user_id задан, cross_user=False) —
    ТОЛЬКО сессии этого пользователя. user_id=None или cross_user=True —
    общая карта по всем (явный opt-in коллаборации)."""
    ttl = float(get_flags(db).get("cooccur_ttl_sec") or 3600)
    now = time.monotonic()
    if user_id is None or cross_user:
        with _C_LOCK:
            if _C["map"] is not None and now - _C["at"] < ttl:
                return _C["map"]
            if _C["loading"]:
                return _C["map"]
            _C["loading"] = True
        _refresh_cooccur_bg(None)
        return _C["map"]
    uid = str(user_id)
    with _CU_LOCK:
        ent = _CU.get(uid)
        if ent is None:
            ent = {"map": None, "at": 0.0, "loading": False,
                   "pairs": 0, "items": 0}
            _CU[uid] = ent
        if ent["map"] is not None and now - ent["at"] < ttl:
            return ent["map"]
        if ent["loading"]:
            return ent["map"]
        ent["loading"] = True
    _refresh_cooccur_bg(uid)
    return ent["map"]


def neighbors(query_ids: list[str], k: int = 200, exclude=frozenset(),
              db=None, user_id: str | None = None,
              cross_user: bool = False) -> list[str]:
    m = get_cooccur(db, user_id=user_id, cross_user=cross_user)
    if not m or not query_ids:
        return []
    exclude = set(exclude or ())
    best: dict[str, float] = {}
    for q in query_ids[:8]:
        for tid, s in m.get(str(q), []):
            if tid in exclude:
                continue
            if s > best.get(tid, -1.0):
                best[tid] = s
    return sorted(best, key=best.get, reverse=True)[:max(1, int(k))]


# ---------------------------------------------------------------------------
# Кэш playable id (замена per-request ORDER BY random())
# ---------------------------------------------------------------------------

_P: dict = {"ids": None, "at": 0.0, "loading": False}
_P_LOCK = threading.Lock()


def _load_playable_sync():
    from app.db.database import session_scope
    from app.db.models import Track
    from app.services import playable as _pl
    with session_scope() as db:
        q = db.query(Track.id)
        try:
            q = _pl.apply(q, db)
        except Exception:
            pass
        try:
            from app.services.content_guard import music_only_filter as _mf

            q = q.filter(_mf(Track))
        except Exception:
            pass
        return [str(r[0]) for r in q.all()]


def playable_ids(db=None) -> list[str]:
    """Список playable id. Первая загрузка синхронная, дальше — stale-while-revalidate:
    запрос никогда не ждёт полный перескан после истечения TTL."""
    ttl = float(get_flags(db).get("matrix_ttl_sec") or 1800)
    now = time.monotonic()
    with _P_LOCK:
        if _P["ids"] is not None:
            if now - _P["at"] < ttl:
                return _P["ids"]
            if not _P["loading"]:
                _P["loading"] = True
                _refresh_playable_bg()
            return _P["ids"]
        if _P["loading"]:
            return []
        _P["loading"] = True
    # первая загрузка синхронная (один scan только id, ~сотни мс)
    try:
        ids = _load_playable_sync()
        with _P_LOCK:
            _P["ids"] = ids
            _P["at"] = time.monotonic()
    except Exception:
        pass
    finally:
        with _P_LOCK:
            _P["loading"] = False
    return _P["ids"] or []


def _refresh_playable_bg():
    def _run():
        try:
            ids = _load_playable_sync()
            with _P_LOCK:
                _P["ids"] = ids
                _P["at"] = time.monotonic()
        except Exception:
            pass
        finally:
            with _P_LOCK:
                _P["loading"] = False
    threading.Thread(target=_run, daemon=True, name="recall-playable").start()


# ---------------------------------------------------------------------------
# Главная функция: пул кандидатов из каналов
# ---------------------------------------------------------------------------

def recall_pool(db, *, seed_ids: list[str], session_ids: list[str] | None,
                played, dis, limit: int,
                collab_ids: list[str] | None = None,
                score_window: int = 800,
                user_id: str | None = None,
                cross_user: bool = False) -> tuple[list[str], dict]:
    """Кандидаты: k-NN + co-occurrence + коллаборативка + случайная квота.

    Возвращает (candidates, stats). НИКОГДА не бросает: при любой проблеме
    ([], {}) — вызывающий код продолжает старым путём. Порядок: целевые
    каналы первыми (они попадают в окно скоринга cand[:score_window]),
    случайный добор — следом.

    0.5.16: co-occurrence по умолчанию пер-юзерный (user_id). Общая карта
    (все пользователи) — только cross_user=True при включённой коллаборации.
    Без user_id поведение прежнее (общая карта) — для старых вызовов/тестов.
    """
    t0 = time.monotonic()
    try:
        flags = get_flags(db)
        exclude = set(played or ()) | set(dis or ())
        out: list[str] = []
        seen: set[str] = set()

        def _add(ids):
            for tid in ids or []:
                tid = str(tid)
                if tid and tid not in exclude and tid not in seen:
                    seen.add(tid)
                    out.append(tid)

        qids = [str(s) for s in (list(seed_ids or [])
                                 + list(session_ids or [])[-3:]) if s]
        stats: dict = {"knn": 0, "cooccur": 0, "collab": 0, "random": 0}

        got = get_matrix(db)
        stats["matrix_rows"] = len(got[0]) if got else 0
        if got is not None:
            _knn = knn(qids, k=int(flags.get("knn") or 300), exclude=exclude, db=db)
            stats["knn"] = len(_knn)
            _add(_knn)

        _co = neighbors(qids, k=int(flags.get("cooccur") or 200),
                        exclude=exclude, db=db,
                        user_id=user_id, cross_user=bool(cross_user))
        stats["cooccur"] = len(_co)
        stats["cooccur_scope"] = ("global" if (cross_user or user_id is None)
                                  else "user")
        _add(_co)

        _cb = [str(t) for t in (collab_ids or [])][:int(flags.get("collab") or 150)]
        _before = len(out)
        _add(_cb)
        stats["collab"] = len(out) - _before

        # Случайная квота из RAM-списка (без ORDER BY random() в БД).
        # Квота считается от окна скоринга, чтобы исследование не умерло:
        # если целевые каналы забили всё окно, случайные треки не скорятся.
        rnd_n = max(30, int(float(flags.get("random_quota") or 0.15)
                            * max(100, int(score_window or 800))))
        pids = playable_ids(db)
        if pids:
            sample_n = min(len(pids), rnd_n * 2 + 100)
            sampled = random.sample(pids, sample_n)
            _before = len(out)
            _add(sampled)
            stats["random"] = len(out) - _before

        out = out[:max(1, int(limit))]
        stats["total"] = len(out)
        stats["ms"] = int((time.monotonic() - t0) * 1000)
        return out, stats
    except Exception:
        return [], {}


def invalidate():
    """Сбросить кэши после скана/анализа библиотеки (опциональный хук в tasks)."""
    with _M_LOCK:
        _M["at"] = 0.0
    with _P_LOCK:
        _P["at"] = 0.0
    with _C_LOCK:
        _C["at"] = 0.0
    with _CU_LOCK:
        for ent in _CU.values():
            ent["at"] = 0.0
    _flags_cache["val"] = None


def status(db=None, *, load: bool = False) -> dict:
    """Для веб-панели / verify.py: состояние кэшей без тяжёлой загрузки.

    load=False (по умолчанию) НЕ запускает скан матрицы — только читает то,
    что уже в памяти процесса. load=True — принудительно дернуть get_matrix.
    """
    if load:
        got = get_matrix(db)
    else:
        with _M_LOCK:
            got = ((_M["ids"], _M["matrix"], _M["row_of"])
                   if _M["matrix"] is not None else None)
    ram_mb = 0.0
    rows = 0
    if got is not None:
        try:
            rows = len(got[0])
            ram_mb = float(got[1].nbytes) / 1e6
        except Exception:
            rows = 0
            ram_mb = 0.0
    return {
        "flags": get_flags(db),
        "matrix_rows": rows,
        "matrix_ram_mb": round(ram_mb, 1),
        "matrix_load_ms": _M.get("load_ms"),
        "matrix_loading": bool(_M.get("loading")),
        "cooccur_items": _C.get("items") or 0,
        "cooccur_pairs": _C.get("pairs") or 0,
        "cooccur_loading": bool(_C.get("loading")),
        # 0.5.16: пер-юзерные карты co-occurrence (строятся лениво, по запросу).
        "cooccur_users": len(_CU),
        "cooccur_user_items": sum(int(v.get("items") or 0) for v in _CU.values()),
        "playable_ids": len(_P["ids"] or []),
    }
