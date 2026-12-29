"""0.5.20: оценка «Моей волны» из веба — метрики по RecommendationFeedback.

Тот же расчёт, что ``python -m app.verify_wave_eval``: Recall@10/20, nDCG@10,
early-skip AUC по выданным пачкам волны (source='wave'). Только чтение.
Последний прогон и baseline хранятся в AppSetting (``wave_eval_last``,
``wave_eval_baseline``), как у replay-бенчмарка: снимите baseline ДО включения
adaptive-сидов (seed_session_adaptive=1), соберите новые данные — и следующее
«Посчитать» покажет Δ метрик.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.logging import get_logger

logger = get_logger("wave_eval_job")

KEY_LAST = "wave_eval_last"
KEY_BASE = "wave_eval_baseline"
_METRICS = ("recall_at_10", "recall_at_20", "ndcg_at_10", "early_skip_auc")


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


def compare_metrics(current: dict, baseline: dict) -> dict:
    """Δ (current - baseline) по основным метрикам; None/отсутствующие пропускаем."""
    out: dict[str, float] = {}
    for m in _METRICS:
        cv = (current or {}).get(m)
        bv = (baseline or {}).get(m)
        if cv is None or bv is None:
            continue
        try:
            out[m] = round(float(cv) - float(bv), 4)
        except (TypeError, ValueError):
            continue
    return out


def run_sync(db, *, days: int = 30, limit: int = 50000,
             user_id: str | None = None, save_baseline: bool = False) -> dict[str, Any]:
    """Посчитать метрики по свежим данным (read-only), сохранить last/Δ/baseline."""
    from app import verify_wave_eval as _ve

    days = max(1, min(int(days or 30), 365))
    limit = max(100, min(int(limit or 50000), 200000))
    rows = _ve.collect_rows(db, days=days, limit=limit, user_id=user_id or None)
    report = _ve.compute_metrics(rows)
    report.update({
        "days": days, "limit": limit, "user": user_id or "all",
        "rows": len(rows), "computed_at": _now(),
    })
    base = _load(db, KEY_BASE)
    if isinstance(base, dict) and base.get("rows"):
        report["delta_vs_baseline"] = compare_metrics(report, base)
    try:
        _save(db, KEY_LAST, report)
        if save_baseline:
            _save(db, KEY_BASE, {k: v for k, v in report.items()
                                 if k != "delta_vs_baseline"})
    except Exception as e:  # noqa: BLE001 — расчёт важнее записи статуса
        logger.warning("wave_eval: не удалось сохранить результат: {}", e)
        try:
            db.rollback()
        except Exception:
            pass
    return report


def status(db) -> dict[str, Any]:
    last = _load(db, KEY_LAST)
    base = _load(db, KEY_BASE)
    delta = None
    if isinstance(last, dict) and isinstance(base, dict):
        delta = compare_metrics(last, base)
    return {
        "ok": True,
        "last": last,
        "has_baseline": bool(base),
        "baseline": base,
        "delta": delta,
    }


def set_baseline(db, *, clear: bool = False) -> dict[str, Any]:
    if clear:
        _save(db, KEY_BASE, None)
        return status(db)
    last = _load(db, KEY_LAST)
    if not isinstance(last, dict) or "batches" not in last:
        raise ValueError("нет последнего расчёта — сначала нажмите «Посчитать»")
    _save(db, KEY_BASE, {k: v for k, v in last.items()
                         if k != "delta_vs_baseline"})
    return status(db)
