from datetime import datetime, timedelta

from app.db.database import SessionLocal
from app.db.models import Album, Artist, MediaServer, Track, TrackFeatures
from app.services.dedup import (
    _norm_file_path,
    find_path_duplicate_groups,
    recannonicalize,
    reconcile_navidrome_snapshot,
)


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


def test_reconcile_merges_stale_id_by_path():
    session = SessionLocal()
    server_id = "server-reconcile-path"
    session.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))

    current = _track("44444444-4444-4444-4444-444444444444", server_id, "new-id", "New title")
    current.path = "Artist/Album/song.mp3"
    current.artist_name = "New artist"
    current.album_name = "New album"
    current.duration_sec = 181

    stale = _track("55555555-5555-5555-5555-555555555555", server_id, "old-id", "Old title")
    stale.path = "/music/Artist/Album/song.mp3"
    stale.artist_name = "Old artist"
    stale.album_name = "Old album"
    stale.duration_sec = 179

    session.add_all([stale, current])
    session.add(TrackFeatures(track_id=stale.id))
    session.commit()

    preview = reconcile_navidrome_snapshot(session, server_id, {"new-id"}, dry_run=True)
    assert preview["current"] == 1
    assert preview["stale"] == 1
    assert preview["groups"] == 1
    assert preview["tracks_to_merge"] == 1

    result = reconcile_navidrome_snapshot(session, server_id, {"new-id"}, dry_run=False)
    assert result["merged"] == 1
    remaining = session.query(Track).filter_by(server_id=server_id).all()
    assert len(remaining) == 1
    assert remaining[0].external_id == "new-id"
    assert session.query(TrackFeatures).filter_by(track_id=current.id).one()


def test_reconcile_merges_stale_id_by_exact_metadata_when_path_missing():
    session = SessionLocal()
    server_id = "server-reconcile-meta"
    session.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))

    current = _track("66666666-6666-6666-6666-666666666666", server_id, "new-id", "Same title")
    current.path = None
    current.artist_name = "Same artist"
    current.album_name = "Same album"
    current.duration_sec = 200

    stale = _track("77777777-7777-7777-7777-777777777777", server_id, "old-id", "Same title")
    stale.path = None
    stale.artist_name = "Same artist"
    stale.album_name = "Same album"
    stale.duration_sec = 200

    session.add_all([stale, current])
    session.commit()

    preview = reconcile_navidrome_snapshot(session, server_id, {"new-id"}, dry_run=True)
    assert preview["groups"] == 1
    assert preview["plan"][0]["tier"] == "exact_meta"

    result = reconcile_navidrome_snapshot(session, server_id, {"new-id"}, dry_run=False)
    assert result["merged"] == 1
    assert session.query(Track).filter_by(server_id=server_id).count() == 1


def test_reconcile_prunes_unreferenced_stale_albums_and_artists():
    session = SessionLocal()
    server_id = "server-catalog-prune"
    session.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))

    current = _track("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", server_id, "track-current", "Song")
    current.album_external_id = "album-current"
    current.artist_external_id = "artist-current"

    stale_album = Album(
        id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", server_id=server_id,
        external_id="album-stale", title="Old album",
    )
    stale_artist = Artist(
        id="cccccccc-cccc-cccc-cccc-cccccccccccc", server_id=server_id,
        external_id="artist-stale", name="Old artist",
    )
    current_album = Album(
        id="dddddddd-dddd-dddd-dddd-dddddddddddd", server_id=server_id,
        external_id="album-current", title="Current album",
    )
    current_artist = Artist(
        id="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee", server_id=server_id,
        external_id="artist-current", name="Current artist",
    )
    session.add_all([current, stale_album, stale_artist, current_album, current_artist])
    session.commit()

    preview = reconcile_navidrome_snapshot(
        session, server_id, {"track-current"},
        current_album_ids={"album-current"},
        current_artist_ids={"artist-current"},
        dry_run=True,
    )
    assert preview["stale_albums"] == 1
    assert preview["stale_artists"] == 1

    result = reconcile_navidrome_snapshot(
        session, server_id, {"track-current"},
        current_album_ids={"album-current"},
        current_artist_ids={"artist-current"},
        dry_run=False,
    )
    assert result["deleted_albums"] == 1
    assert result["deleted_artists"] == 1
    assert session.query(Album).filter_by(server_id=server_id).count() == 1
    assert session.query(Artist).filter_by(server_id=server_id).count() == 1
