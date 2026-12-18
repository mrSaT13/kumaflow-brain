"""recall_pool: каналы, исключения, дедуп, лимит, статистика.

Без numpy/CLAP: канал k-NN молчит (get_matrix -> None), co-occurrence из
кэша, случайная квота из подменного списка playable id. Контракт: пул
никогда не содержит сыгранное/дизлайки, не дублируется и уважает лимит.
"""
import time

from app.services import recall as _recall


def test_pool_channels_exclusions_and_limit(monkeypatch):
    monkeypatch.setattr(_recall, "get_matrix", lambda db=None: None)
    monkeypatch.setattr(_recall, "playable_ids",
                        lambda db=None: [f"r{i}" for i in range(500)])
    with _recall._C_LOCK:
        _recall._C["map"] = {
            "seed1": [("n1", 0.9), ("n2", 0.8), ("played1", 0.7)]}
        _recall._C["at"] = time.monotonic()
    try:
        cand, stats = _recall.recall_pool(
            None, seed_ids=["seed1"], session_ids=[],
            played={"played1"}, dis={"dis1"}, limit=100,
            collab_ids=["c1", "c2", "played1"], score_window=800)
        assert "n1" in cand and "n2" in cand
        assert "c1" in cand and "c2" in cand
        assert "played1" not in cand and "dis1" not in cand
        assert len(cand) <= 100
        assert len(set(cand)) == len(cand)
        assert stats["cooccur"] == 2      # n1, n2 (played1 отфильтрован)
        assert stats["collab"] == 2
        assert stats["random"] > 0
        assert stats["knn"] == 0          # матрицы нет — канал молчит
        # целевые каналы идут раньше случайного добора
        assert cand.index("n1") < 5
    finally:
        with _recall._C_LOCK:
            _recall._C["map"] = None
            _recall._C["at"] = 0.0


def test_pool_empty_inputs_never_raises():
    cand, stats = _recall.recall_pool(
        None, seed_ids=[], session_ids=None,
        played=set(), dis=set(), limit=10)
    assert isinstance(cand, list) and isinstance(stats, dict)
