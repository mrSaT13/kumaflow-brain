"""Ранкер: разметка, признаки, гейты обучения, no-op при выключенном флаге.

Главное свойство безопасности: мало данных / плохой AUC / выключенный флаг
-> эвристика работает как раньше, запрос никогда не блокируется обучением.
"""
from app.db.database import SessionLocal
from app.services import ranker as _r


def test_labels():
    assert _r._label("early_skip", 10, None) == 1
    assert _r._label("disliked", None, None) == 1
    assert _r._label("skipped", 10, None) == 1
    assert _r._label("skipped", 120, None) is None
    assert _r._label("completed", None, None) == 0
    assert _r._label("liked", None, None) == 0
    assert _r._label("played", None, 200) == 0
    assert _r._label("played", None, 30) is None
    assert _r._label("abandoned", None, None) is None
    assert _r._label(None, None, None) is None


def test_features_shape():
    v = _r._features({"audio": 0.8, "knn": 0.5}, 1.2, 23)
    assert len(v) == len(_r.COMP_KEYS) + 4  # comps + score + 3 часовых
    assert v[-1] == 1.0                     # 23:00 — ночь
    v2 = _r._features(None, None, 12)       # битые данные не падают
    assert len(v2) == len(v)


def test_train_gates_small_data():
    # ниже MIN_ROWS — модели нет, даже без numpy/sklearn
    assert _r.train([[0.0] * 30] * 100, [0, 1] * 50) is None


def test_train_learns_separable_signal():
    # отделимый сигнал: audio > 0.5 -> ранний скип; AUC обязан быть высоким
    X, y = [], []
    for i in range(2400):
        a = (i % 100) / 100.0
        X.append(_r._features({"audio": a}, a, 12))
        y.append(1 if a > 0.5 else 0)
    res = _r.train(X, y)
    assert res is not None and not res.get("rejected")
    assert res["auc_holdout"] > 0.8


def test_apply_disabled_is_noop():
    db = SessionLocal()
    try:
        _r.set_flags(db, {"enabled": False, "weight": 0.25})
        ranked = [{"track_id": "x", "score": 0.9, "score_raw": 1.1,
                   "comp": {"audio": 0.5}}]
        out = _r.apply(db, "u", ranked)
        assert out[0]["score_raw"] == 1.1
        assert "ranker_skip" not in out[0]["comp"]
    finally:
        db.close()
