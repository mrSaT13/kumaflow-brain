"""backfill_clap_tags.py — zero-shot CLAP-теги для треков (0.5.17).

Читает уже готовые аудио-эмбеддинги `track_embeddings` (model='clap_audio'),
считает сходство с ~109 текстовыми промптами (жанр/настроение/инструменты/
вокал/энергия/эпоха) и пишет компактные теги в `track_tags`. Аудио не
декодируется повторно — только матмул, поэтому 88k треков размечиваются
за секунды-минуты.

Запуск внутри контейнера backend:

    docker compose exec backend python -m app.backfill_clap_tags
    docker compose exec backend python -m app.backfill_clap_tags --limit 5000
    docker compose exec backend python -m app.backfill_clap_tags --force
    docker compose exec backend python -m app.backfill_clap_tags --status

Без `--force` уже размеченные треки пропускаются (keyset-пагинация, можно
прерывать и продолжать). Требуется настоящий CLAP-текст (ONNX +
токенизатор): без него скрипт честно завершится с ошибкой, а не насыплет
случайных тегов. Теги не обязательны для работы волны: при их отсутствии
радио просто не использует tag-фолбэк.
"""
from __future__ import annotations

import argparse
import json


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-shot CLAP tags backfill")
    ap.add_argument("--limit", type=int, default=0,
                    help="сколько треков разметить за запуск (0 = все)")
    ap.add_argument("--batch", type=int, default=1000,
                    help="размер батча чтения/записи (50..5000)")
    ap.add_argument("--force", action="store_true",
                    help="пересчитать уже размеченные треки")
    ap.add_argument("--status", action="store_true",
                    help="только показать статус и выйти")
    args = ap.parse_args()

    from app.db.database import session_scope
    from app.services import clap as _clap
    from app.services import clap_tags as _ct

    with session_scope() as db:
        st = _ct.status(db)
        if args.status:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print("=" * 64)
        print("KumaFlow CLAP tags backfill (zero-shot)")
        print("=" * 64)
        print(f"  промптов: {st.get('prompt_count')}  "
              f"эмбеддингов clap_audio: {st.get('embeddings')}  "
              f"уже размечено: {st.get('tagged')} ({st.get('coverage_pct')}%)")
        print(f"  включено флагом: {bool((st.get('flags') or {}).get('enabled'))}  "
              f"текстовый CLAP: {_clap.text_semantic_available()}")
        if not _clap.text_semantic_available():
            print("  ОШИБКА: настоящий CLAP-текст (ONNX + токенизатор) недоступен.")
            print("  Проверьте модели в server/ml/models и флаг automation.clap_enabled.")
            return 2
        res = _ct.backfill(db, limit=args.limit, batch=args.batch,
                           force=args.force)
        print("  результат:", json.dumps(res, ensure_ascii=False))
        st2 = _ct.status(db)
        print(f"  теперь размечено: {st2.get('tagged')} "
              f"({st2.get('coverage_pct')}% от эмбеддингов), "
              f"среднее тегов на трек: {st2.get('avg_tags')}")
        return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
