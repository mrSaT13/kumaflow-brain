"""0.5.17.1: фоновый replay-бенчмарк волны + baseline из веба.

`wave_replay.run_replay` — read-only расчёт по истории PlayEvent, но на
большой базе он может занять заметное время, поэтому из HTTP запускаем его
в фоновом потоке (как обучение ранкера). Результаты живут в AppSetting
(`wave_replay_last`, `wave_replay_baseline`, `wave_replay_run`), а не в
памяти воркера: веб видит один и тот же последний прогон и baseline с
любого uvicorn-воркера. Baseline можно сохранить из последнего прогона и
сравнивать с ним следующие (Δ по каналам).
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from app.core.logging import get_logger

logger = get_logger("replay_job")

KEY_LAST = "wave_replay_last"
KEY_BASE = "wave_replay_baseline"
KEY_RUN = "wave_replay_run"

_LOCK = threading.Lock()
_RUN_STALE_SEC = 1800  # зависший «running» старше 30 минут не блокирует новый


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _load(db, key: str) -> dict | None:
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, key)
        if row is not None and isinstance(row.value, dict):
            return dict(row.value)
    except Exception:
        pass
    return None


def _save(db, key: str, value: dict | None) -> None:
    from app.db.models import AppSetting

    row = db.get(AppSetting, key)
    if value is None:
        if row is not None:
            db.delete(row)
            db.commit()
        return
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def _clean_for_baseline(res: dict) -> dict:
    return {k: v for k, v in (res or {}).items()
            if k != "delta_vs_baseline"}


def run_sync(db, *, user_id: str | None = None, max_events: int = 120000,
             top_k: int = 50, save_baseline: bool = False) -> dict[str, Any]:
    """Синхронный прогон (CLI/тесты/небольшая база). Только чтение PlayEvent."""
    from app.services import wave_replay as _wr

    res = _wr.run_replay(db, user_id=user_id or None,
                         max_events=int(max_events), top_k=int(top_k))
    base = _load(db, KEY_BASE)
    if isinstance(base, dict) and base.get("channels"):
        try:
            res["delta_vs_baseline"] = _wr.compare_results(res, base)
        except Exception:
            pass
    try:
        _save(db, KEY_LAST, res)
        if save_baseline:
            _save(db, KEY_BASE, _clean_for_baseline(res))
    except Exception as e:  # noqa: BLE001 — расчёт важнее записи статуса
        logger.warning("replay_job: не удалось сохранить результат: {}", e)
        try:
            db.rollback()
        except Exception:
            pass
    return res


def _run_in_thread(user_id: str | None, max_events: int, top_k: int,
                   save_baseline: bool) -> None:
    from app.db.database import SessionLocal

    db = None
    err = ""
    try:
        db = SessionLocal()
        run_sync(db, user_id=user_id, max_events=max_events, top_k=top_k,
                 save_baseline=save_baseline)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"[:300]
        logger.warning("replay_job failed: {}", err)
        try:
            if db is not None:
                db.rollback()
        except Exception:
            pass
    finally:
        try:
            if db is not None:
                prev = _load(db, KEY_RUN) or {}
                _save(db, KEY_RUN, {
                    "running": False,
                    "started_at": prev.get("started_at"),
                    "finished_at": _now(),
                    "error": err,
                    "params": prev.get("params") or {},
                })
        except Exception:
            pass
        try:
            if db is not None:
                db.close()
        except Exception:
            pass


def _age_sec(started_at: str | None) -> float:
    try:
        if not started_at:
            return 0.0
        s = str(started_at).replace("Z", "").split(".")[0]
        dt = datetime.fromisoformat(s)
        return max(0.0, (datetime.utcnow() - dt).total_seconds())
    except Exception:
        return 0.0


def start_background(db, *, user_id: str | None = None,
                     max_events: int = 120000, top_k: int = 50,
                     save_baseline: bool = False) -> bool:
    """Запустить replay в фоне. False — уже идёт другой запуск."""
    with _LOCK:
        run = _load(db, KEY_RUN) or {}
        if run.get("running") and _age_sec(run.get("started_at")) < _RUN_STALE_SEC:
            return False
        try:
            _save(db, KEY_RUN, {
                "running": True,
                "started_at": _now(),
                "finished_at": None,
                "error": "",
                "params": {"user_id": user_id or None,
                           "max_events": int(max_events),
                           "top_k": int(top_k),
                           "save_baseline": bool(save_baseline)},
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("replay_job: не удалось отметить запуск: {}", e)
            try:
                db.rollback()
            except Exception:
                pass
            return False
    threading.Thread(target=_run_in_thread,
                     args=(user_id or None, int(max_events), int(top_k),
                           bool(save_baseline)),
                     daemon=True, name="wave-replay").start()
    return True


def status(db) -> dict[str, Any]:
    """Состояние для веба: последний прогон, baseline и Δ."""
    run = _load(db, KEY_RUN) or {}
    last = _load(db, KEY_LAST)
    base = _load(db, KEY_BASE)
    delta = None
    if isinstance(last, dict) and isinstance(base, dict) and base.get("channels"):
        try:
            from app.services import wave_replay as _wr
            delta = _wr.compare_results(last, base)
        except Exception:
            delta = None
    return {
        "ok": True,
        "running": bool(run.get("running")),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "error": str(run.get("error") or ""),
        "params": run.get("params") or {},
        "last": last,
        "has_baseline": bool(base),
        "baseline": ({"generated_at": base.get("generated_at"),
                      "channels": base.get("channels"),
                      "sessions_evaluated": base.get("sessions_evaluated"),
                      "users_evaluated": base.get("users_evaluated"),
                      "params": base.get("params")} if isinstance(base, dict) else None),
        "delta": delta,
    }


def set_baseline(db, *, clear: bool = False) -> dict[str, Any]:
    """Сохранить последний прогон как baseline или сбросить baseline."""
    if clear:
        _save(db, KEY_BASE, None)
        return status(db)
    last = _load(db, KEY_LAST)
    if not isinstance(last, dict) or not last.get("channels"):
        raise ValueError("нет последнего прогона replay — сначала запустите его")
    _save(db, KEY_BASE, _clean_for_baseline(last))
    return status(db)
