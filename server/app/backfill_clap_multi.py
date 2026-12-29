"""backfill_clap_multi.py — multi-window CLAP backfill (0.5.19).

Пересчитывает существующие `track_embeddings` (model='clap_audio') по 2–3
окнам трека (начало/середина/конец) и пишет ОДИН усреднённый 512-мерный
вектор обратно в ту же строку, помечая `windowed=True`. RAM recall-матрицы
не растёт; старые single-window векторы остаются fallback'ом до обработки.

Запуск в контейнере backend (тяжело по CPU — лучше на свободном сервере):

    docker compose exec backend python -m app.backfill_clap_multi --limit 500
    docker compose exec backend python -m app.backfill_clap_multi
    docker compose exec backend python -m app.backfill_clap_multi --status
"""
from __future__ import annotations

import argparse
import json


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-window CLAP backfill")
    ap.add_argument("--limit", type=int, default=0,
                    help="сколько треков обработать за запуск (0 = все pending)")
    ap.add_argument("--batch", type=int, default=25,
                    help="размер пачки (1..200)")
    ap.add_argument("--status", action="store_true",
                    help="только показать статус")
    args = ap.parse_args()

    from app.db.database import session_scope
    from app.services import clap as _clap
    from app.services import clap_multi as _cm

    with session_scope() as db:
        st = _cm.status(db)
        if args.status:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print("=" * 64)
        print("KumaFlow multi-window CLAP backfill")
        print("=" * 64)
        print(f"  всего clap_audio: {st['total']}  multi-window: {st['windowed']} "
              f"({st['coverage_pct']}%)  pending: {st['pending']}")
        print(f"  audio CLAP доступен: {_clap.is_audio_available()}")
        if not _clap.is_audio_available():
            print("  ОШИБКА: CLAP audio выключен или модель не найдена.")
            return 2

        def _prog(p):
            if int(p.get("processed") or 0) % 25 == 0:
                print(f"  обработано {p.get('processed')} "
                      f"(ok={p.get('ok')}, fail={p.get('fail')})", flush=True)

        res = _cm.backfill_sync(db, limit=args.limit, batch=args.batch,
                                progress=_prog)
        print("  результат:", json.dumps(res, ensure_ascii=False))
        st2 = _cm.status(db)
        print(f"  теперь multi-window: {st2['windowed']}/{st2['total']} "
              f"({st2['coverage_pct']}%)")
        return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
