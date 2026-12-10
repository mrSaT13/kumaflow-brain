"""Микромодель вариантов: обучение на confirmed-алиасах и ручные правки."""
import uuid as _uuid

from app.db import models
from app.db.database import SessionLocal
from app.services import alias_model, query_learning


def _setup(db):
    srv = db.query(models.MediaServer).first()
    if srv is None:
        srv = models.MediaServer(type="navidrome", name="t", url="http://x")
        db.add(srv)
        db.flush()
    pairs = [
        ("эминем", "Eminem"), ("пиано гайс", "Piano Guys"),
        ("лусе юрселф", "Lose Yourself"), ("битлз", "Beatles"),
        ("куин", "Queen"), ("эй си ди си", "ACDC"),
        ("мулен руж", "Moulin Rouge"), ("грийн дей", "Green Day"),
        ("нирвана", "Nirvana"), ("пинк флойд", "Pink Floyd"),
    ]
    for alias, target in pairs:
        query_learning.confirm_alias(db, alias, target)
    db.flush()
    return srv


def test_train_variants_and_manual_edits():
    db = SessionLocal()
    try:
        _setup(db)
        res = alias_model.train(db, force=True)
        assert res["ok"] is True, res
        assert res["trained_pairs"] >= 8
        assert "accuracy" in res["metrics"]

        state = alias_model.state(db)
        assert state["confirmed_pairs"] >= 8
        assert state["rules"]["sub"] >= 0

        vs = alias_model.variants(db, "эминем", top_k=5)
        assert vs and vs[0]["source"] in alias_model.SOURCES
        assert all("score" in v for v in vs)

        before = alias_model.get_model(db)["weights"]["table"]
        alias_model.set_weight(db, "table", 0.9)
        assert alias_model.get_model(db)["weights"]["table"] == 0.9

        alias_model.add_rule(db, "a", "e", count=2)
        assert alias_model.get_model(db)["sub"]["a"]["e"] == 2
        alias_model.remove_rule(db, "a", "e")
        assert "e" not in alias_model.get_model(db)["sub"].get("a", {})

        alias_model.set_enabled(db, True)
        assert alias_model.state(db)["enabled"] is True
        alias_model.set_enabled(db, False)
    finally:
        db.close()
