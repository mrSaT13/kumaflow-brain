from datetime import datetime, timedelta

from app.db.database import SessionLocal
from app.db.models import MediaServer, Track, TrackFeatures
from app.services.dedup import _norm_file_path, find_path_duplicate_groups, recannonicalize


def _track(member_id: str, server_id: str, external_id: str, source_title: str, *, updated_at=None):
    return Track(
        id=member_id,
        server_id=server_id,
        external_id=external_id,
        title=source_title,
        artist_name=f"Artist {source_title}",
        album_name=f"Album {source_title}",
        duration_sec=180,
        path="/music/Artist/Album/song.mp3",
        play_count=0,
        starred=False,
        created_at=datetime.utcnow() - timedelta(days=2),
        updated_at=updated_at or datetime.utcnow() - timedelta(days=1),
    )


def test_recannonicalize_merges_same_file_when_ids_and_tags_changed():
    session = SessionLocal()
    server_id = "server-same-file"
    session.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))

    current = _track("11111111-1111-1111-1111-111111111111", server_id, "new-id", "New title", updated_at=datetime.utcnow())
    current.artist_name = "New artist"
    current.album_name = "New album"
    old = _track("22222222-2222-2222-2222-222222222222", server_id, "old-id", "Old title")
    old.artist_name = "Old artist"
    old.album_name = "Old album"
    disk = _track("33333333-3333-3333-3333-333333333333", server_id, "disk:song", "Disk title")
    disk.artist_name = "Disk artist"
    disk.album_name = "Disk album"
    disk.external_id = "disk:song"
    disk.path = current.path.replace("/", "\\")
    session.add_all([old, disk, current])
    session.add(TrackFeatures(track_id=old.id))
    session.commit()

    preferred = find_path_duplicate_groups(session, preferred_ids={current.id})
    assert len(preferred) == 1
    assert preferred[0]["keep_id"] == current.id
    assert set(preferred[0]["drop_ids"]) == {old.id, disk.id}

    preview = recannonicalize(session, dry_run=True)
    same_file = [p for p in preview["plan"] if p.get("tier") == "same_file"]
    assert len(same_file) == 1
    assert same_file[0]["keep_id"] == current.id
    assert session.query(Track).filter_by(server_id=server_id).count() == 3

    result = recannonicalize(session, dry_run=False)
    assert result["tracks_merged"] == 2
    remaining = session.query(Track).filter_by(server_id=server_id).all()
    assert len(remaining) == 1
    assert remaining[0].id == current.id
    assert remaining[0].external_id == "new-id"
    feature = session.query(TrackFeatures).filter_by(track_id=current.id).one()
    assert feature.track_id == current.id


def test_navidrome_relative_and_disk_absolute_paths_share_key():
    relative = "Guns N' Roses/Appetite For Destruction/01-05 - Mr. Brownstone.mp3"
    absolute = f"/music/{relative}"

    assert _norm_file_path(relative) == _norm_file_path(absolute)
    assert _norm_file_path(absolute.replace("/", "\\")) == _norm_file_path(relative)
