from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.database import release_read_only_transaction
from app.db.models import Track


def test_release_read_only_transaction_releases_without_expiring_loaded_data():
    engine = create_engine("sqlite://")
    Track.__table__.create(engine)
    db = Session(engine)
    try:
        track = Track(
            id="track-1", server_id="server-1", external_id="ext-1",
            title="Title", artist_name="Artist", genre="Rock",
        )
        db.add(track)
        db.commit()
        db.query(Track).filter(Track.id == track.id).first()
        assert db.in_transaction()

        original_id = track.id
        original_title = track.title
        original_artist = track.artist_name
        original_genre = track.genre

        assert release_read_only_transaction(db) is True
        assert db.in_transaction() is False
        assert track.id == original_id
        assert track.title == original_title
        assert track.artist_name == original_artist
        assert track.genre == original_genre
        assert db.in_transaction() is False  # no lazy re-fetch
    finally:
        db.close()
        engine.dispose()


def test_release_read_only_transaction_refuses_pending_changes():
    engine = create_engine("sqlite://")
    Track.__table__.create(engine)
    db = Session(engine)
    try:
        track = Track(
            id="track-1", server_id="server-1", external_id="ext-1",
            title="Title", artist_name="Artist",
        )
        db.add(track)
        db.commit()
        db.query(Track).first()
        track.title = "Changed"
        assert release_read_only_transaction(db) is False
        assert db.in_transaction()
        db.rollback()
    finally:
        db.close()
        engine.dispose()
