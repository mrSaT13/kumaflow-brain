"""Цепочка пачек (sonar/clap) не должна оставлять прогресс вида «70497 / 0»."""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

from app.db.database import SessionLocal
from app.db.models import MediaServer, ScanRun, Track
from app.services import scan_runs as sr


def test_group_runs_collapses_chained_batches():
    """Цепочка автопродолжения — одна строка истории с общим прогрессом."""
    from datetime import datetime, timedelta

    from app.api.scan import _group_runs

    base = datetime(2026, 12, 18, 6, 0, 0)
    r1 = ScanRun(id="11111111-1111-1111-1111-111111111111",
                 phase="clap_audio", status="partial",
                 total_items=86059, processed_items=100,
                 started_at=base, finished_at=base + timedelta(minutes=5))
    r2 = ScanRun(id="22222222-2222-2222-2222-222222222222",
                 phase="clap_audio", status="running",
                 total_items=86059, processed_items=300,
                 started_at=base + timedelta(minutes=5),
                 metadata_extra={"chained_from": str(r1.id)})
    grouped = _group_runs([r2, r1])
    assert len(grouped) == 1
    row = grouped[0]
    assert row["phase"] == "clap_audio"
    assert row["status"] == "running"
    assert row["processed_items"] == 300
    assert row["total_items"] == 86059
    assert row["batches"] == 2
    assert row["id"] == str(r2.id)
    assert row["started_at"] == base.isoformat()
    assert row["finished_at"] is None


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
