"""Регресс: /api/users/{id}/history и др. не должны 500 на Navidrome external_id.

`_resolve_track` раньше первым делом звал db.get(Track, s); на Postgres
Navidrome-id вроде '4milqBWXUiePaqTVcVeewH' вызывает invalid UUID error,
транзакция остаётся aborted, а следующий query падает InFailedSqlTransaction.
Теперь `_resolve_track` использует безопасный `track_resolve.get_track`.
"""
import uuid

from app.api.users import _resolve_track
from app.db.database import SessionLocal
from app.db.models import MediaServer, Track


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
