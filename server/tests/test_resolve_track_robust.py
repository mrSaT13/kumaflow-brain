"""Регрессы `/api/users/.../history` и безопасного резолва трека."""
import uuid

from app.api.users import _resolve_track
from app.db.database import SessionLocal
from app.db.models import MediaServer, Track, TrackStat


def test_resolve_track_accepts_external_id_and_uuid_and_unknown():
    db = SessionLocal()
    try:
        srv = MediaServer(
            id=str(uuid.uuid4()), type="navidrome", name="t",
            url="http://t.invalid", enabled=True,
        )
        db.add(srv)
        db.commit()
        ext = "4milqBWXUiePaqTVcVeewH"  # типичный Navidrome id, не UUID
        t = Track(
            id=str(uuid.uuid4()), server_id=srv.id, external_id=ext,
            title="x", artist_name="y",
        )
        db.add(t)
        db.commit()

        assert _resolve_track(db, ext).id == t.id
        assert _resolve_track(db, str(t.id)).id == t.id
        assert _resolve_track(db, "definitely-not-a-user") is None
        assert _resolve_track(db, "") is None
    finally:
        db.close()


def test_log_history_accepts_offset_aware_timestamp():
    """POST history с ISO `Z`/offset не должен падать naive vs aware."""
    from fastapi.testclient import TestClient

    from app.main import app

    db = SessionLocal()
    try:
        srv = MediaServer(
            id=str(uuid.uuid4()), type="navidrome", name="t",
            url="http://t.invalid", enabled=True,
        )
        db.add(srv)
        db.commit()
        user_id = None
        from app.db.models import MediaUser

        user = MediaUser(
            id=str(uuid.uuid4()), server_id=srv.id,
            external_id="history-user", username="history-user",
        )
        db.add(user)
        track = Track(
            id=str(uuid.uuid4()), server_id=srv.id, external_id="hist-ext",
            title="x", artist_name="y",
        )
        db.add(track)
        db.commit()
        user_id = user.id
        track_id = track.id

        c = TestClient(app)
        r1 = c.post(f"/api/users/{user_id}/history", json={
            "track_id": "hist-ext", "played_at": "2026-12-08T10:00:00Z",
        })
        assert r1.status_code == 200, r1.text
        r2 = c.post(f"/api/users/{user_id}/history", json={
            "track_id": "hist-ext", "played_at": "2026-12-08T13:00:00+03:00",
        })
        assert r2.status_code == 200, r2.text
        st = db.get(TrackStat, {"user_id": str(user_id), "track_id": str(track_id)})
        assert st is not None and st.plays == 2
        assert st.last_played is not None and st.last_played.tzinfo is None
    finally:
        db.close()
