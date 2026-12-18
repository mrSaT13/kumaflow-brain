"""Тёплые пачки волны: предрассчитанная следующая выдача в Redis.

Идея (как у больших сервисов): тяжёлый скоринг не должен происходить внутри
POST /api/wave/continue. Пока пользователь слушает пачку, фоновый поток уже
считает следующую для состояния, в котором клиент обычно просит refill:
current = ПОСЛЕДНИЙ трек выданной пачки, queue = старый queue + выданная пачка
(все они уже сыграны и не должны повторяться). Когда клиент приходит за
следующей пачкой — отдаём готовое из Redis за миллисекунды.

Ключ = (user, sha1(settings + current_track + count + radio_session)).
Смена пилюли/настроения меняет ключ -> промах -> честный синхронный путь
(поведение 1в1 как сейчас). Скипы/дрейф тоже идут синхронным путём: тёплая
пачка отдаётся ТОЛЬКО когда запрос без rebuild_reason и без settings_changed.

Безопасность:
  * спекулятивный расчёт идёт с dry_run=True (патч 01): НЕ пишет apply_delta,
    НЕ пишет mark_served, НЕ трогает touch_settings — телеметрия не загрязняется;
  * single-flight на ключ + семафор на 2 параллельных расчёта на процесс;
  * любой сбой -> просто промах, клиент получает обычный синхронный ответ;
  * TTL 15 минут, Redis недоступен -> всё выключается само.

Флаг: AppSetting 'warm' / env WARM_BATCH_ENABLED. По умолчанию ВЫКЛЮЧЕНО —
без тумблера в веб-панели спекуляция не запускается и кэш не читается.
Зависимостей нет: redis уже в стеке (app.services.queue.get_redis).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

KEY_PREFIX = "wave:warm:"
TTL_SEC = 900
MAX_CONCURRENCY = 2
# Клиенты просят refill, когда очередь почти кончилась: mobile — при
# current = served[-3] (порог 2, чанк 5), desktop — при current = served[-6]
# (remaining <= 5, чанк 20). Один ключ «последний трек» почти всегда
# промахивался; кладём один расчёт под последние 6 треков (_speculate_keys).
SPECULATE_TAIL = 6


def _speculate_keys(served_tracks: list[dict]) -> list[str]:
    """id последних треков пачки (от последнего к более ранним, до 6)."""
    ids = [str(t.get("track_id") or "") for t in (served_tracks or [])]
    ids = [x for x in ids if x]
    if not ids:
        return []
    return list(reversed(ids[-SPECULATE_TAIL:]))

_FLAGS_KEY = "warm"
_FLAGS_TTL_SEC = 30.0
_flags_cache: dict = {"at": 0.0, "val": None}
DEFAULTS = {"enabled": False}

_sem = threading.Semaphore(MAX_CONCURRENCY)
_inflight: set[str] = set()
_lock = threading.Lock()
_dry_run_unsupported = False   # если патч 01 не применён — не спамим ошибками
_stats: dict = {"hit": 0, "miss": 0, "put": 0, "speculate": 0, "errors": 0}


# ---------------------------------------------------------------------------
# Флаги
# ---------------------------------------------------------------------------

def get_flags(db=None) -> dict:
    now = time.monotonic()
    if _flags_cache["val"] is not None and now - _flags_cache["at"] < _FLAGS_TTL_SEC:
        return _flags_cache["val"]
    val = dict(DEFAULTS)
    try:
        if os.environ.get("WARM_BATCH_ENABLED", "").strip() in ("1", "true", "yes"):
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
    val["enabled"] = bool(val.get("enabled"))
    _flags_cache["at"] = now
    _flags_cache["val"] = val
    return val


def enabled(db=None) -> bool:
    try:
        return bool(get_flags(db).get("enabled"))
    except Exception:
        return False


def set_flags(db, patch: dict) -> dict:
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


def status(db=None) -> dict:
    with _lock:
        stats = dict(_stats)
    return {"flags": get_flags(db), "ttl_sec": TTL_SEC,
            "max_concurrency": MAX_CONCURRENCY,
            "dry_run_unsupported": bool(_dry_run_unsupported),
            "stats": stats}


# ---------------------------------------------------------------------------
# Ключ и Redis
# ---------------------------------------------------------------------------

def _key(user_id: str, current_track_id, settings: dict | None,
         count: int, radio_session_id=None) -> str:
    payload = json.dumps({
        "s": settings or {},
        "c": str(current_track_id or ""),
        "n": int(count or 20),
        "r": str(radio_session_id or ""),
    }, sort_keys=True, ensure_ascii=False)
    h = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    return f"{KEY_PREFIX}{user_id}:{h}"


def get(user_id: str, current_track_id, settings: dict | None, count: int,
        radio_session_id=None, db=None) -> dict | None:
    if not enabled(db):
        return None
    try:
        from app.services.queue import get_redis
        raw = get_redis().get(_key(user_id, current_track_id, settings,
                                   count, radio_session_id))
        if not raw:
            with _lock:
                _stats["miss"] += 1
            return None
        d = json.loads(raw)
        if isinstance(d, dict) and d.get("tracks"):
            with _lock:
                _stats["hit"] += 1
            return d
    except Exception:
        with _lock:
            _stats["errors"] += 1
    with _lock:
        _stats["miss"] += 1
    return None


def put(user_id: str, current_track_id, settings: dict | None, count: int,
        result: dict, radio_session_id=None, db=None) -> None:
    if not enabled(db):
        return
    try:
        if not result or not result.get("tracks"):
            return
        from app.services.queue import get_redis
        payload = dict(result)
        payload["_warm_at"] = time.time()
        get_redis().setex(
            _key(user_id, current_track_id, settings, count, radio_session_id),
            TTL_SEC, json.dumps(payload, ensure_ascii=False))
        with _lock:
            _stats["put"] += 1
    except Exception:
        with _lock:
            _stats["errors"] += 1


def speculate(*, user_id: str, queue: list, served_tracks: list[dict],
              settings: dict | None, count: int,
              radio_session_id=None, base_seed=None, db=None) -> None:
    """Фоновый расчёт СЛЕДУЮЩЕЙ пачки. Вызывается после каждой выдачи.

    Не бросает исключений в вызывающий поток. dry_run=True — только чтение.
    """
    global _dry_run_unsupported
    if _dry_run_unsupported or not served_tracks or not enabled(db):
        return
    try:
        # Расчёт один — для состояния «вся пачка сыграна» (current = последний
        # трек). Результат кладём под ключи для всех последних 6 треков: так
        # его найдут и mobile (served[-3]), и desktop (served[-6]). Если
        # реальная очередь разошлась, filter_for_request погасит пересечения.
        keys = _speculate_keys(served_tracks)
        if not keys:
            return
        next_current = keys[0]
        inflight_keys = [
            _key(user_id, tid, settings, count, radio_session_id) for tid in keys
        ]
        key = inflight_keys[0]
        with _lock:
            if any(k in _inflight for k in inflight_keys):
                return
            for k in inflight_keys:
                _inflight.add(k)
            _stats["speculate"] += 1
        served_ids = [str(t.get("track_id")) for t in served_tracks
                      if t.get("track_id")]
        full_queue = [str(q) for q in (queue or [])] + served_ids

        def _run():
            global _dry_run_unsupported
            acquired = False
            try:
                acquired = _sem.acquire(timeout=2.0)
                if not acquired:
                    return
                from app.db.database import session_scope
                from app.services import wave as _wave
                with session_scope() as db:
                    try:
                        res = _wave.wave_continue(
                            db, str(user_id),
                            queue=full_queue,
                            current_track_id=next_current,
                            count=int(count or 20),
                            settings=dict(settings or {}),
                            radio_session_id=radio_session_id,
                            base_seed=base_seed,
                            dry_run=True,
                        )
                    except TypeError:
                        # патч 01 (dry_run) не применён — выключаем спекуляцию
                        _dry_run_unsupported = True
                        return
                if res and res.get("tracks"):
                    for tid in keys:
                        put(user_id, tid, settings, count, res,
                            radio_session_id)
            except Exception:
                with _lock:
                    _stats["errors"] += 1
                try:
                    from app.core.logging import get_logger
                    get_logger("warm_batch").warning(
                        "speculative wave failed for {}", str(user_id)[:8])
                except Exception:
                    pass
            finally:
                if acquired:
                    _sem.release()
                with _lock:
                    for k in inflight_keys:
                        _inflight.discard(k)

        threading.Thread(target=_run, daemon=True,
                         name=f"warm-wave-{str(user_id)[:8]}").start()
    except Exception:
        pass


def filter_for_request(warm: dict, queue: list, exclude_ids: list,
                       count: int) -> list[dict] | None:
    """Тёплая пачка могла считаться для предсказанной очереди. Реальная
    очередь могла разойтись (юзер прыгал по трекам). Вычищаем пересечения;
    если осталось мало — промах, пусть идёт синхронный путь."""
    try:
        qids = {str(x) for x in (queue or [])}
        qids |= {str(x) for x in (exclude_ids or [])}
        tracks = [t for t in warm.get("tracks", [])
                  if str(t.get("track_id")) not in qids]
        need = max(1, min(3, int(count or 20)))
        if len(tracks) < need:
            return None
        return tracks[:max(1, int(count or 20))]
    except Exception:
        return None
