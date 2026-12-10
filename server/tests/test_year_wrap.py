"""Итоги года: цифры, черновик/финал, одно уведомление, без LLM."""
import uuid as _uuid
from datetime import datetime

from app.db import models
from app.db.database import SessionLocal
from app.services import ai, year_wrap


def _setup(db):
    srv = db.query(models.MediaServer).first()
    if srv is None:
        srv = models.MediaServer(type="navidrome", name="t", url="http://x")
        db.add(srv)
        db.flush()
    u = models.MediaUser(server_id=srv.id, external_id="year-u", username="year-u")
    db.add(u)
    db.flush()
    tracks = []
    for i in range(3):
        t = models.Track(id=str(_uuid.uuid4()), server_id=srv.id,
                         external_id=f"year-t{i}", title=f"Year track {i}",
                         artist_name="Artist", genre="rock", duration_sec=180)
        db.add(t)
        tracks.append(t)
    db.flush()
    for i, t in enumerate(tracks):
        db.add(models.PlayHistory(user_id=str(u.id), track_id=str(t.id),
                                  played_at=datetime(2026, 12, 20 + i, 10)))
    db.flush()
    return str(u.id), [str(t.id) for t in tracks]


def test_year_numbers_and_generate(monkeypatch):
    monkeypatch.setattr(ai, "is_configured", lambda: False)
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        n = year_wrap.year_numbers(db, uid, 2026)
        assert n["plays"] == 3
        assert n["unique_tracks"] == 3
        assert n["minutes"] == 9
        assert n["active_days"] == 3
        assert n["top_artists"][0]["name"] == "Artist"
        assert n["top_artists"][0]["plays"] == 3

        draft = year_wrap.generate(db, uid, 2026, draft=True)
        assert draft["ok"] is True
        assert draft["draft"] is True
        assert draft["story"] == ""
        assert draft["status"] == "numbers"

        # повтор черновика не пересчитывает, уведомление одно
        again = year_wrap.generate(db, uid, 2026, draft=True)
        assert again["generated_at"] == draft["generated_at"]
        count = db.query(models.Notification).filter(
            models.Notification.user_id == uid).count()
        assert count == 1

        # финал 2 января перезаписывает черновик, но уведомление уже другое
        final = year_wrap.generate(db, uid, 2026, draft=False)
        assert final["draft"] is False
        assert final["generated_at"] >= draft["generated_at"]
        assert db.query(models.Notification).filter(
            models.Notification.user_id == uid).count() == 2
        assert db.query(models.YearSummary).count() == 1
    finally:
        db.close()
