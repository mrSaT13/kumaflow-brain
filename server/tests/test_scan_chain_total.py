"""Цепочка пачек (sonar/clap) не должна оставлять прогресс вида «70497 / 0»."""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

from app.db.database import SessionLocal
from app.db.models import MediaServer, ScanRun, Track
from app.services import scan_runs as sr


def test_chain_run_sets_total_for_backfill(monkeypatch):
    # Очередь не трогаем: проверяем только созданную запись run.
    monkeypatch.setattr("app.services.queue.enqueue", lambda *a, **k: "job-test")
    db = SessionLocal()
    try:
        srv = db.query(MediaServer).first()
        if srv is None:
            srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome",
                              name="t", url="http://x")
            db.add(srv)
            db.flush()
        for i in range(3):
            if db.query(Track).filter_by(external_id=f"chain-t{i}").first() is None:
                db.add(Track(id=str(_uuid.uuid4()), server_id=srv.id,
                             external_id=f"chain-t{i}", title=f"Chain {i}"))
        parent = ScanRun(id=str(_uuid.uuid4()), server_id=srv.id, phase="sonar",
                         status="success", total_items=3, processed_items=3)
        db.add(parent)
        db.commit()

        new_id = sr.chain_run(str(parent.id), "sonar", lambda *a, **k: None,
                              job_timeout=60)
        assert new_id is not None
        child = db.get(ScanRun, new_id)
        assert child is not None
        assert child.total_items == db.query(Track).count()
        assert child.total_items > 0
        # Знаменатель известен сразу — UI не покажет «N / 0».
        assert child.phase == "sonar"
        assert child.status == "running"
    finally:
        db.close()
