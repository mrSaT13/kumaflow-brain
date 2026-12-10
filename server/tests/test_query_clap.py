"""CLAP+LLM комитет в shadow-режиме: доказательства пишем, алиасы — нет."""
from app.db import models
from app.db.database import SessionLocal
from app.services import query_clap, query_learning


def test_shadow_batch_writes_evidence_only(monkeypatch):
    monkeypatch.setattr(query_clap, "_clap_ready", lambda: False)
    monkeypatch.setattr(query_clap, "_ask_llm", lambda rows: {})

    db = SessionLocal()
    try:
        srv = db.query(models.MediaServer).first()
        if srv is None:
            srv = models.MediaServer(type="navidrome", name="t", url="http://x")
            db.add(srv)
            db.flush()
        query_learning.note_miss(db, "пиано гайс", user_id=None, kind="artist")
        db.commit()

        before_aliases = db.query(models.QueryAlias).count()
        res = query_clap.run(db, limit=5, do_train=False)
        assert res["ok"] is True
        assert res["misses"] >= 1
        assert res["suggestions"] >= 1
        assert res["clap_ready"] is False

        rows = db.query(models.AiSuggestion).filter(
            models.AiSuggestion.source == "clap_llm").all()
        assert rows
        ev = rows[0].suggestions[0]
        assert ev["committee"] == "unsure"
        assert ev["clap_score"] == 0.0
        # Shadow: ни одного нового алиаса, промах остаётся открытым.
        assert db.query(models.QueryAlias).count() == before_aliases
        assert db.query(models.QueryMiss).filter(
            models.QueryMiss.resolved.is_(False)).count() >= 1
    finally:
        db.close()
