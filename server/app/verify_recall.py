"""verify_recall.py — READ-ONLY проверка готовности сервера к recall/ranker/warm.

Ничего не пишет в БД. Запуск внутри контейнера backend:

    docker compose exec backend python -m app.verify_recall
    docker compose exec backend python -m app.verify_recall --full

По умолчанию — «лёгкий» режим: покрытие, флаги, Redis. `--full` дополнительно
грузит матрицу CLAP в память этого процесса, строит co-occurrence и датасет
ранкера. На маленькой RAM запускайте `--full` только когда сервер свободен:
это отдельный процесс, он завершится и память вернёт, но пик бывает заметный.
"""
from __future__ import annotations

import argparse
import time


def _print_coverage(db) -> None:
    from app.db.models import Track, TrackEmbedding, TrackFeatures

    n_tracks = db.query(Track).count()
    n_feat = db.query(TrackFeatures).count()
    emb = {}
    for model, in db.query(TrackEmbedding.model).distinct().all():
        emb[str(model)] = db.query(TrackEmbedding).filter(
            TrackEmbedding.model == model).count()

    print("\n[1] ПОКРЫТИЕ БИБЛИОТЕКИ")
    print(f"  треков всего:            {n_tracks}")
    print(f"  с аудио-фичами (librosa): {n_feat}"
          f"  ({100.0 * n_feat / max(1, n_tracks):.1f}%)")
    for m, c in emb.items():
        print(f"  эмбеддинги {m}: {c} ({100.0 * c / max(1, n_tracks):.1f}%)")
    clap_n = emb.get("clap_audio", 0)
    if clap_n == 0:
        print("  WARN: clap_audio пуст — k-NN канал не заработает.")
        print("        Сначала выполните задачу clap_embed (воркеры).")
    elif clap_n < n_tracks * 0.5:
        print("  WARN: покрытие CLAP < 50% — k-NN видит только половину")
        print("        библиотеки. Догоните clap_embed; co-occurrence и")
        print("        случайная квота работают уже сейчас.")
    ram_mb = clap_n * 512 * 4 / 1e6
    print(f"  матрица в RAM: ~{ram_mb:.0f} MB (x2 кратковременно при")
    print(f"  обновлении, x число uvicorn-воркеров). Проверьте free -h.")


def _print_flags(db) -> None:
    print("\n[2] ФЛАГИ ТЯЖЁЛЫХ ФУНКЦИЙ (по умолчанию всё выключено)")
    modules = {"recall": "recall", "ranker": "ranker", "warm": "warm_batch"}
    for name, module_name in modules.items():
        try:
            from importlib import import_module
            mod = import_module(f"app.services.{module_name}")
            st = mod.status(db)
            flags = st.get("flags") or {}
            print(f"  {name}: enabled={bool(flags.get('enabled'))} "
                  f"({st})")
        except Exception as e:
            print(f"  {name}: не установлен/ошибка: {e}")


def _print_redis() -> None:
    print("\n[3] REDIS (тёплые пачки)")
    try:
        from app.services.queue import get_redis
        r = get_redis()
        t0 = time.monotonic()
        r.ping()
        print(f"  ping OK за {(time.monotonic() - t0) * 1000:.1f} ms")
    except Exception as e:
        print(f"  WARN: Redis недоступен ({e}) — тёплые пачки выключатся сами")


def _full_recall(db) -> None:
    print("\n[4] RECALL: загрузка матрицы и k-NN (в памяти этого процесса)")
    try:
        from app.services import recall
        t0 = time.monotonic()
        got = recall._load_matrix_sync("clap_audio")
        load_ms = (time.monotonic() - t0) * 1000
        if got is None:
            print("  матрица пуста (нет эмбеддингов) — канал k-NN выключен сам")
            return
        ids, M, row_of = got
        print(f"  загружено {len(ids)} векторов за {load_ms:.0f} ms")
        print(f"  размер матрицы: {M.nbytes / 1e6:.1f} MB")
        # Примиряем кэш процесса, чтобы recall.knn видел эти данные. Это
        # только память короткоживущего verify-процесса, БД не трогаем.
        with recall._M_LOCK:
            recall._M.update({
                "ids": ids, "matrix": M, "row_of": row_of,
                "model": "clap_audio", "at": time.monotonic(),
                "none_at": 0.0, "loading": False,
            })
        from app.db.models import Favorite
        seeds = [str(r.track_id) for r in db.query(Favorite).limit(5).all()]
        seeds = [s for s in seeds if s in row_of] or ids[:3]
        t0 = time.monotonic()
        nn = recall.knn(seeds, k=300, exclude=set(seeds))
        knn_ms = (time.monotonic() - t0) * 1000
        print(f"  k-NN top-300 по {len(seeds)} сидам: {knn_ms:.1f} ms")
        from app.db.models import Track
        titles = {str(t.id): f"{t.artist_name} — {t.title}"
                  for t in db.query(Track).filter(
                      Track.id.in_(nn[:5])).all()}
        for tid in nn[:5]:
            print(f"    {titles.get(tid, tid)}")
    except Exception as e:
        print(f"  recall не установлен/ошибка: {e}")


def _full_cooccur() -> None:
    print("\n[5] CO-OCCURRENCE (что звучало рядом)")
    try:
        from app.services import recall
        t0 = time.monotonic()
        m = recall._build_cooccur_sync()
        ms = (time.monotonic() - t0) * 1000
        print(f"  построено за {ms:.0f} ms: {len(m)} треков с соседями")
        if m:
            sample = next(iter(m))
            print(f"  пример: {sample[:8]}... -> "
                  f"{[t[:8] for t, _ in m[sample][:3]]}")
        else:
            print("  пусто: нужно больше событий PlayEvent с сессиями")
    except Exception as e:
        print(f"  ошибка: {e}")


def _full_ranker(db) -> None:
    print("\n[6] РАНКЕР: готовность датасета из rec_feedback")
    try:
        from app.db.models import RecommendationFeedback
        from app.services import ranker
        total = db.query(RecommendationFeedback).count()
        decided = db.query(RecommendationFeedback).filter(
            RecommendationFeedback.outcome.isnot(None)).count()
        by_outcome = {}
        for o, in db.query(RecommendationFeedback.outcome).filter(
                RecommendationFeedback.outcome.isnot(None)).all():
            by_outcome[str(o)] = by_outcome.get(str(o), 0) + 1
        print(f"  показов всего: {total}, с исходом: {decided}")
        print(f"  исходы: {by_outcome}")
        X, y, _ = ranker.build_dataset(db)
        print(f"  размеченных строк для обучения: {len(X)}"
              f" (ранних скипов: {sum(y)})")
        if len(X) >= ranker.MIN_ROWS and sum(y) >= ranker.MIN_POS:
            print("  READY: данных хватает, модель обучится при включении")
        else:
            print(f"  WAIT: нужно >= {ranker.MIN_ROWS} строк /"
                  f" >= {ranker.MIN_POS} скипов. Ранкер безопасно ждёт.")
    except Exception as e:
        print(f"  ranker не установлен/ошибка: {e}")


def main() -> None:
    ap = argparse.ArgumentParser(description="read-only readiness check")
    ap.add_argument("--full", action="store_true",
                    help="грузить матрицу/co-occurrence/датасет (память!)")
    args = ap.parse_args()

    from app.db.database import session_scope

    print("=" * 64)
    print("KumaFlow heavy-features verify (read-only)")
    print("=" * 64)
    with session_scope() as db:
        _print_coverage(db)
        _print_flags(db)
        _print_redis()
        if args.full:
            _full_recall(db)
            _full_cooccur()
            _full_ranker(db)
        else:
            print("\n[4-6] пропущено (лёгкий режим). Для k-NN/co-occurrence/"
                  "датасета: --full")

    print("\nГотово. Ничего не записано в БД.")


if __name__ == "__main__":
    main()
