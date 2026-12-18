"""CLAP+LLM комитет в shadow-режиме: доказательства пишем, алиасы — нет."""
from app.db import models
from app.db.database import SessionLocal
from app.services import query_clap, query_learning


def _fake_candidates(db, query, variants, kind="artist"):
    return [{"name": "The Piano Guys", "kind": "artist", "sub": "",
             "score": 0.9, "why": "похоже", "source": "library"}]


def test_shadow_batch_writes_evidence_only(monkeypatch):
    monkeypatch.setattr(query_clap, "_clap_ready", lambda: False)
    monkeypatch.setattr(query_clap, "_local_candidates", _fake_candidates)
    monkeypatch.setattr(query_clap, "_ask_llm", lambda rows: {
        "пиано гайс": {"query": "пиано гайс", "name": "The Piano Guys",
                       "confidence": 0.9, "why": "звучит похоже"},
    })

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
        assert ev["score"] == 0.9
        assert ev["name"] == "The Piano Guys"
        # Shadow: ни одного нового алиаса, промах остаётся открытым.
        assert db.query(models.QueryAlias).count() == before_aliases
        assert db.query(models.QueryMiss).filter(
            models.QueryMiss.resolved.is_(False)).count() >= 1
    finally:
        db.close()


def test_zero_confidence_and_hallucinations_not_saved(monkeypatch):
    monkeypatch.setattr(query_clap, "_clap_ready", lambda: False)
    monkeypatch.setattr(query_clap, "_local_candidates", _fake_candidates)
    monkeypatch.setattr(query_clap, "_ask_llm", lambda rows: {})

    db = SessionLocal()
    try:
        query_learning.note_miss(db, "маранди энджес", user_id=None, kind="artist")
        db.commit()
        res = query_clap.run(db, limit=5, do_train=False)
        assert res["suggestions"] == 0
        assert res["skipped"] >= 1
        assert db.query(models.AiSuggestion).filter(
            models.AiSuggestion.query == "маранди энджес").count() == 0

        monkeypatch.setattr(query_clap, "_ask_llm", lambda rows: {
            "маранди энджес": {"query": "маранди энджес", "name": "Сергей Шнуров",
                               "confidence": 0.95, "why": "выдумал"},
        })
        res2 = query_clap.run(db, limit=5, do_train=False)
        assert res2["suggestions"] == 0
        assert db.query(models.AiSuggestion).filter(
            models.AiSuggestion.query == "маранди энджес").count() == 0
    finally:
        db.close()
