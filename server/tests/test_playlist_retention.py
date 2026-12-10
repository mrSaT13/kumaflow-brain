"""Generated playlist retention: only marked AI playlists are pruned."""
import uuid as _uuid
from datetime import datetime, timedelta

from app.db import models
from app.db.database import SessionLocal
from app.services.playlist_retention import prune_old_ai_generated


def _setup(db):
    srv = db.query(models.MediaServer).first()
    if srv is None:
        srv = models.MediaServer(type="navidrome", name="t", url="http://x")
        db.add(srv); db.flush()
    srv2 = models.MediaServer(type="navidrome", name="t2", url="http://x2")
    db.add(srv2); db.flush()
    u1 = models.MediaUser(server_id=srv.id, external_id="ret-u1", username="ret-u1")
    u2 = models.MediaUser(server_id=srv.id, external_id="ret-u2", username="ret-u2")
    db.add(u1); db.add(u2); db.flush()
    track = models.Track(id=str(_uuid.uuid4()), server_id=srv.id,
                         external_id="ret-track", title="Ret track", artist_name="A")
    db.add(track); db.flush()
    return srv, srv2, u1, u2, track


def _mk(srv, owner, name, *, type="ai", created_at=None, remote=None, track_id=None):
    p = models.Playlist(
        id=str(_uuid.uuid4()), server_id=srv.id, owner_user_id=owner.id if owner else None,
        name=name, generated_playlist_type=type, created_at=created_at or datetime.utcnow(),
        external_id=remote, is_auto_generated=False,
    )
    return p


def test_keep_last_30_ai_per_user_and_remote(monkeypatch):
    db = SessionLocal()
    removed_remote = []
    monkeypatch.setattr("app.services.playlist_retention.delete_remote_copy",
                        lambda _db, remote_id: removed_remote.append(remote_id) or True)
    try:
        srv, srv2, u1, u2, track = _setup(db)
        base = datetime(2026, 12, 1)
        # 35 AI-generated for u1 + other protected rows + other user + other server.
        for i in range(35):
            p = _mk(srv, u1, f"AI Mix {i}", created_at=base + timedelta(days=i),
                    remote=f"remote-ai-{i}")
            db.add(p); db.flush()
            if i == 0:  # track on oldest; tracks must be removed
                db.add(models.PlaylistTrack(playlist_id=p.id, track_id=track.id, position=0))
        db.add(_mk(srv, u1, "manual", type=None, created_at=base - timedelta(days=100), remote="remote-manual"))
        db.add(_mk(srv, u1, "daily", type="daily", created_at=base - timedelta(days=100)))
        db.add(_mk(srv, u1, "my wave", type="my_wave", created_at=base - timedelta(days=100)))
        db.add(_mk(srv, u2, "AI other user", created_at=base - timedelta(days=100), remote="remote-u2"))
        db.add(_mk(srv2, u1, "AI other server", created_at=base - timedelta(days=100), remote="remote-srv2"))
        db.commit()

        before_protected = db.query(models.Playlist).filter(
            models.Playlist.generated_playlist_type.is_(None)).count()
        res = prune_old_ai_generated(db, server_id=srv.id, owner_id=u1.id, keep=30)

        ai_u1 = (db.query(models.Playlist)
                 .filter(models.Playlist.server_id == srv.id,
                         models.Playlist.owner_user_id == u1.id,
                         models.Playlist.generated_playlist_type == "ai").all())
        assert len(ai_u1) == 30
        names = {p.name for p in ai_u1}
        assert "AI Mix 0" not in names
        assert "AI Mix 1" not in names
        assert "AI Mix 2" not in names
        assert "AI Mix 3" not in names
        assert "AI Mix 4" not in names
        assert "AI Mix 34" in names
        assert res["local_deleted"] == 5
        assert res["remote_attempted"] == 5
        assert res["remote_deleted"] == 5
        assert "remote-ai-0" in removed_remote
        assert "remote-ai-1" in removed_remote
        assert "remote-manual" not in removed_remote

        # Protected rows are untouched.
        assert db.query(models.Playlist).filter(
            models.Playlist.generated_playlist_type.is_(None)).count() == before_protected
        assert db.query(models.Playlist).filter(
            models.Playlist.generated_playlist_type == "daily").count() == 1
        assert db.query(models.Playlist).filter(
            models.Playlist.generated_playlist_type == "my_wave").count() == 1
        assert db.query(models.Playlist).filter(
            models.Playlist.owner_user_id == u2.id,
            models.Playlist.generated_playlist_type == "ai").count() == 1
        assert db.query(models.Playlist).filter(
            models.Playlist.server_id == srv2.id,
            models.Playlist.generated_playlist_type == "ai").count() == 1

        # PlaylistTrack rows for removed generated playlists are removed.
        removed_id_names = [x for x in ("AI Mix 0",)]  # noqa
        remaining_links = db.query(models.PlaylistTrack).join(
            models.Playlist, models.Playlist.id == models.PlaylistTrack.playlist_id).filter(
            models.PlaylistTrack.track_id == track.id).count()
        assert remaining_links == 0
    finally:
        db.close()


def test_local_delete_survives_remote_failure(monkeypatch):
    db = SessionLocal()
    monkeypatch.setattr("app.services.playlist_retention.delete_remote_copy", lambda _db, _rid: False)
    try:
        srv, _, u1, _, _ = _setup(db)
        base = datetime(2026, 12, 1)
        for i in range(3):
            db.add(_mk(srv, u1, f"AI {i}", created_at=base + timedelta(days=i), remote=f"r{i}"))
        db.commit()
        res = prune_old_ai_generated(db, server_id=srv.id, owner_id=u1.id, keep=1)
        assert res["local_deleted"] == 2
        assert res["remote_attempted"] == 2
        assert res["remote_failed"] == 2
        assert db.query(models.Playlist).filter(
            models.Playlist.generated_playlist_type == "ai",
            models.Playlist.server_id == srv.id,
            models.Playlist.owner_user_id == u1.id).count() == 1
    finally:
        db.close()
