"""ScanRun lifecycle: мёртвый job не должен вечно блокировать запуск фазы."""
from datetime import datetime, timedelta

from app.db.database import SessionLocal
from app.db.models import MediaServer, ScanLog, ScanRun
from app.services import scan_runs


def _server(db) -> None:
    db.add(MediaServer(id="s1", type="navidrome", name="n", url="http://x", enabled=True))
    db.flush()


def _run(db, run_id: str, *, started_at: datetime, phase: str = "clap",
         status: str = "running") -> ScanRun:
    r = ScanRun(id=run_id, server_id="s1", phase=phase, status=status,
                started_at=started_at, total_items=10, processed_items=0)
    db.add(r)
    return r


def test_fresh_run_is_alive():
    now = datetime.utcnow()
    with SessionLocal() as db:
        _server(db)
        r = _run(db, "r-fresh", started_at=now - timedelta(minutes=1))
        db.commit()
        assert scan_runs.stale_reason(db, r, now=now) is None


def test_old_run_without_progress_is_stale_and_recoverable():
    now = datetime.utcnow()
    with SessionLocal() as db:
        _server(db)
        _run(db, "r-old", started_at=now - timedelta(hours=3))
        db.commit()
        r = db.get(ScanRun, "r-old")
        reason = scan_runs.stale_reason(db, r, now=now)
        assert reason and "45" in reason
        assert scan_runs.recover_stale(db, phase="clap", now=now) == 1
        db.commit()
        r = db.get(ScanRun, "r-old")
        assert r.status == "failure"
        assert "Прервано" in (r.error or "")
        assert r.finished_at is not None


def test_hung_job_with_no_progress_is_stale_even_if_rq_says_started(monkeypatch):
    # RQ показывает 'started', но токенизатор/сеть могут висеть часами:
    monkeypatch.setattr(scan_runs, "job_alive", lambda job_id: True)
    now = datetime.utcnow()
    with SessionLocal() as db:
        _server(db)
        r = _run(db, "r-hung", started_at=now - timedelta(hours=4))
        r.metadata_extra = {"job_id": "rq-hung"}
        db.commit()
        r = db.get(ScanRun, "r-hung")
        assert "45" in (scan_runs.stale_reason(db, r, now=now) or "")


def test_recent_progress_keeps_old_run_alive(monkeypatch):
    monkeypatch.setattr(scan_runs, "job_alive", lambda job_id: True)
    now = datetime.utcnow()
    with SessionLocal() as db:
        _server(db)
        r = _run(db, "r-live", started_at=now - timedelta(hours=4))
        r.metadata_extra = {"job_id": "rq-live"}
        db.flush()
        db.add(ScanLog(id="log-live", run_id="r-live", level="info",
                       message="progress", created_at=now - timedelta(minutes=1)))
        db.commit()
        r = db.get(ScanRun, "r-live")
        assert scan_runs.stale_reason(db, r, now=now) is None


def test_terminal_run_is_never_stale():
    now = datetime.utcnow()
    with SessionLocal() as db:
        _server(db)
        r = _run(db, "r-ok", started_at=now - timedelta(days=2), status="success")
        db.commit()
        assert scan_runs.stale_reason(db, r, now=now) is None
        assert scan_runs.recover_stale(db, phase="clap", now=now) == 0


def test_kwargs_roundtrip_for_retry():
    with SessionLocal() as db:
        r = _run(db, "r-kw", started_at=datetime.utcnow(), status="failure")
        r.metadata_extra = {"job_kwargs": {"limit": 500, "force": True}}
        db.commit()
        assert scan_runs.kwargs_of(r) == {"limit": 500, "force": True}
