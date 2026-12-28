"""0.5.12: оффлайн-оценка «Моей волны» на прошлых выдачах (только чтение БД).

Считает по RecommendationFeedback (source='wave'):
  * Recall@10 / Recall@20 — доля «хороших» треков (completed/liked), попавших
    в первые 10/20 позиций выданной пачки;
  * nDCG@10 — качество порядка внутри первых 10 позиций;
  * early-skip AUC — насколько раньше по списку стоят дослушанные/лайкнутые,
    чем early_skip/skipped/abandoned/disliked;
  * сколько пачек/треков попало в замер.

Запуск:
    python -m app.verify_wave_eval --days 30 --limit 20000
    python -m app.verify_wave_eval --days 30 --json data/wave_eval.json
Результат — строка `WAVE_EVAL {...}` в stdout и (опционально) JSON-файл.
Скрипт только читает БД и ничего не меняет в рекомендациях/профилях.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

GOOD_OUTCOMES = {"completed", "liked"}
BAD_OUTCOMES = {"early_skip", "skipped", "abandoned", "disliked"}


def compute_metrics(rows: Iterable[dict]) -> dict[str, Any]:
    """rows: [{batch, pos, outcome}] -> метрики (см. docstring модуля)."""
    batches: dict[Any, list[dict]] = defaultdict(list)
    for r in rows or []:
        batches[r.get("batch")].append(r)

    rec10: list[float] = []
    rec20: list[float] = []
    ndcg10: list[float] = []
    aucs: list[float] = []
    total_tracks = 0
    batches_with_pos = 0
    for _key, items in batches.items():
        if not items:
            continue
        total_tracks += len(items)
        items = sorted(items, key=lambda x: int(x.get("pos") if x.get("pos") is not None else 10**9))
        goods = [i for i, it in enumerate(items) if str(it.get("outcome") or "") in GOOD_OUTCOMES]
        if not goods:
            continue
        batches_with_pos += 1
        n_pos = len(goods)
        rec10.append(sum(1 for i in goods if i < 10) / n_pos)
        rec20.append(sum(1 for i in goods if i < 20) / n_pos)
        dcg = sum(1.0 / math.log2(i + 2) for i in goods if i < 10)
        ideal = sum(1.0 / math.log2(i + 2) for i in range(min(n_pos, 10)))
        ndcg10.append(dcg / ideal if ideal > 0 else 0.0)

        good_ranks = [i for i, it in enumerate(items) if str(it.get("outcome") or "") in GOOD_OUTCOMES]
        bad_ranks = [i for i, it in enumerate(items) if str(it.get("outcome") or "") in BAD_OUTCOMES]
        if good_ranks and bad_ranks:
            wins = 0.0
            for g in good_ranks:
                for b in bad_ranks:
                    if g < b:
                        wins += 1.0
                    elif g == b:
                        wins += 0.5
            aucs.append(wins / (len(good_ranks) * len(bad_ranks)))

    def _avg(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 4) if xs else None

    return {
        "batches": len(batches),
        "batches_with_positives": batches_with_pos,
        "tracks": total_tracks,
        "recall_at_10": _avg(rec10),
        "recall_at_20": _avg(rec20),
        "ndcg_at_10": _avg(ndcg10),
        "early_skip_auc": _avg(aucs),
    }


def _batch_key(row) -> tuple:
    uid = str(row.user_id)
    for val in (getattr(row, "batch_id", None), getattr(row, "radio_session_id", None),
                getattr(row, "session_id", None)):
        if val:
            return (uid, str(val))
    served = getattr(row, "served_at", None)
    return (uid, str(served)[:16] if served is not None else "")


def collect_rows(db, days: int = 30, limit: int = 20000,
                 user_id: str | None = None) -> list[dict]:
    from app.db.models import RecommendationFeedback as RF

    cutoff = datetime.utcnow() - timedelta(days=max(1, int(days)))
    q = (db.query(RF.user_id, RF.batch_id, RF.radio_session_id, RF.session_id,
                  RF.served_at, RF.rendered_position, RF.rank, RF.outcome)
         .filter(RF.source == "wave", RF.served_at >= cutoff))
    if user_id:
        q = q.filter(RF.user_id == str(user_id))
    raw = q.order_by(RF.served_at.asc()).limit(max(1, int(limit))).all()
    rows: list[dict] = []
    for r in raw:
        pos = r.rendered_position if r.rendered_position is not None else (
            r.rank if r.rank is not None else 10**6)
        rows.append({"batch": _batch_key(r), "pos": int(pos),
                     "outcome": str(r.outcome or "")})
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline wave evaluation (read-only)")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--limit", type=int, default=20000)
    ap.add_argument("--user", default="")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    from app.db.database import session_scope

    with session_scope() as db:
        rows = collect_rows(db, days=args.days, limit=args.limit,
                            user_id=args.user or None)
    report = compute_metrics(rows)
    report.update({"days": int(args.days), "limit": int(args.limit),
                   "user": args.user or "all", "rows": len(rows)})
    line = json.dumps(report, ensure_ascii=False)
    print("WAVE_EVAL " + line)
    if args.json:
        try:
            out = Path(args.json)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            print(f"WAVE_EVAL json write failed: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
