"""CLI: оффлайн replay-бенчмарк волны по реальным сессиям PlayEvent.

Примеры:
    python -m app.verify_wave_replay
    python -m app.verify_wave_replay --user-id <uuid> --json /tmp/replay.json
    python -m app.verify_wave_replay --baseline /tmp/replay_before.json --json /tmp/replay_after.json

Только чтение. Запускать на свободной БД (не во время тяжёлых задач).
"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay-бенчмарк волны (PlayEvent)")
    ap.add_argument("--user-id", default=None, help="только один пользователь")
    ap.add_argument("--max-events", type=int, default=120000)
    ap.add_argument("--top-k", type=int, default=50)
    ap.add_argument("--json", dest="json_out", default=None,
                    help="куда сохранить результат (JSON)")
    ap.add_argument("--baseline", default=None,
                    help="JSON прошлого прогона для сравнения метрик")
    args = ap.parse_args(argv)

    from app.db.database import SessionLocal
    from app.services import wave_replay as _wr

    db = SessionLocal()
    try:
        res = _wr.run_replay(db, user_id=args.user_id,
                             max_events=args.max_events, top_k=args.top_k)
    finally:
        db.close()

    print(f"Replay {res.get('version')} · sessions={res.get('sessions_evaluated')} "
          f"users={res.get('users_evaluated')} "
          f"events={((res.get('params') or {}).get('events_used'))}")
    print(f"{'channel':<16} {'R@10':>7} {'R@20':>7} {'nDCG@10':>8}")
    for ch, vals in (res.get("channels") or {}).items():
        print(f"{ch:<16} {vals.get('recall@10', 0):>7.4f} "
              f"{vals.get('recall@20', 0):>7.4f} {vals.get('ndcg@10', 0):>8.4f}")
    print(f"best_channel: {res.get('best_channel')}")

    if args.baseline:
        try:
            with open(args.baseline, "r", encoding="utf-8") as fh:
                base = json.load(fh)
            diff = _wr.compare_results(res, base)
            print("\nΔ vs baseline (current - baseline):")
            for ch, vals in diff.items():
                print(f"{ch:<16} " + " ".join(
                    f"{k}={v:+.4f}" for k, v in vals.items()))
            res["delta_vs_baseline"] = diff
        except Exception as e:  # noqa: BLE001
            print(f"baseline не прочитан: {e}", file=sys.stderr)

    if args.json_out:
        try:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump(res, fh, ensure_ascii=False, indent=2)
            print(f"\nJSON: {args.json_out}")
        except Exception as e:  # noqa: BLE001
            print(f"не удалось записать JSON: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
