"""Фоновый перелив дублей: прогресс, отмена, API-ответ и итог в ScanRun."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.db.database import SessionLocal
from app.db.models import MediaServer, ScanRun, Track
from app.services.dedup import recannonicalize


def _server(db, server_id: str = "server-recan-async") -> None:
    db.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))


def _pair(db, server_id: str, n: int) -> tuple[str, str]:
    """Локальная копия + Navidrome-трек с одинаковыми тегами."""
    base = 1000 * n
    nav_id = f"{base + 1:08d}-1111-1111-1111-111111111111"
    local_id = f"{base + 2:08d}-2222-2222-2222-222222222222"
    for tid, ext, path in (
        (nav_id, f"nav-{n}", f"Artist {n}/Album/song{n}.mp3"),
        (local_id, f"disk:{n}", f"/music/Artist {n}/Album/song{n}.mp3"),
    ):
        db.add(Track(
            id=tid,
            server_id=server_id,
            external_id=ext,
            title=f"Song {n}",
            artist_name=f"Artist {n}",
            album_name="Album",
            duration_sec=180,
            path=path,
            play_count=0,
            starred=False,
            created_at=datetime.utcnow() - timedelta(days=2),
            updated_at=datetime.utcnow() - timedelta(days=1),
        ))
    return nav_id, local_id


def test_recannonicalize_reports_progress_and_merges():
    with SessionLocal() as db:
        _server(db)
        for n in range(1, 4):
            _pair(db, "server-recan-async", n)
        db.commit()

        events: list[tuple[str, int, int]] = []
        result = recannonicalize(
            db, dry_run=False, progress=lambda *a: events.append(a), should_stop=lambda: False,
        )

        assert result["stopped"] is False
        assert result["tracks_merged"] == 3
        assert result["failed"] == 0
        assert events[0] == ("plan", 0, 3)
        assert events[-1] == ("merge", 3, 3)
        assert db.query(Track).filter_by(server_id="server-recan-async").count() == 3


def test_recannonicalize_honours_stop_before_first_merge():
    with SessionLocal() as db:
        _server(db)
        for n in range(1, 3):
            _pair(db, "server-recan-async", n)
        db.commit()

        result = recannonicalize(db, dry_run=False, should_stop=lambda: True)

        assert result["stopped"] is True
        assert result["tracks_merged"] == 0
        assert db.query(Track).filter_by(server_id="server-recan-async").count() == 4


def test_api_queues_background_job_for_apply(monkeypatch):
    from app.api import library as library_api
    from app.api import scan as scan_api

    calls: dict = {}

    def fake_start_run(phase, fn, db, **kwargs):
        calls.update(phase=phase, fn=fn, **kwargs)
        return SimpleNamespace(
            id="11111111-1111-1111-1111-111111111111",
            phase=phase,
            status="running",
            total_items=kwargs.get("total", 0),
        )

    monkeypatch.setattr(scan_api, "_start_run", fake_start_run)
    with SessionLocal() as db:
        out = library_api.recannonicalize({"dry_run": False, "expected_tracks": 65366}, db=db)

    assert out["queued"] is True
    assert out["run_id"] == "11111111-1111-1111-1111-111111111111"
    assert calls["phase"] == "recanonicalize"
    assert calls["total"] == 65366
    assert calls["job_timeout"] == 14400


def test_worker_updates_scan_run_and_result():
    from app.api.scan import get_run
    from app.workers.tasks import recannonicalize_job

    with SessionLocal() as db:
        _server(db, "server-recan-worker")
        for n in range(1, 3):
            _pair(db, "server-recan-worker", n)
        run = ScanRun(
            id="22222222-2222-2222-2222-222222222222",
            server_id="server-recan-worker",
            phase="recanonicalize",
            status="running",
            total_items=0,
            processed_items=0,
            started_at=datetime.utcnow(),
        )
        db.add(run)
        db.commit()

    out = recannonicalize_job("22222222-2222-2222-2222-222222222222")
    assert out["status"] == "success"
    assert out["tracks_merged"] == 2

    with SessionLocal() as db:
        run = db.get(ScanRun, "22222222-2222-2222-2222-222222222222")
        assert run.status == "success"
        assert run.total_items == 2
        assert run.processed_items == 2
        assert (run.metadata_extra or {}).get("result", {}).get("tracks_merged") == 2
        payload = get_run("22222222-2222-2222-2222-222222222222", db=db)
        assert payload["run"]["result"]["tracks_merged"] == 2
        assert db.query(Track).filter_by(server_id="server-recan-worker").count() == 2
