from __future__ import annotations

import uuid

from sqlalchemy import event

from app.db.database import SessionLocal
from app.db.models import Album, MediaServer, Track
from app.services.covers import resolve_track_cover_id, resolve_track_covers


def _id() -> str:
    return str(uuid.uuid4())


def _server(db, name: str) -> MediaServer:
    server = MediaServer(
        id=_id(),
        type="navidrome",
        name=name,
        url="http://navidrome.test",
        enabled=True,
    )
    db.add(server)
    db.flush()
    return server


def _album(
    db,
    server_id: str,
    external_id: str,
    cover_art_id: str | None,
) -> Album:
    album = Album(
        id=_id(),
        server_id=server_id,
        external_id=external_id,
        title=external_id,
        cover_art_id=cover_art_id,
    )
    db.add(album)
    db.flush()
    return album


def _track(
    db,
    server_id: str,
    *,
    external_id: str | None = None,
    album_external_id: str | None = None,
    cover_art_id: str | None = None,
) -> Track:
    track = Track(
        id=_id(),
        server_id=server_id,
        external_id=external_id or _id(),
        title="Track",
        artist_name="Artist",
        album_external_id=album_external_id,
        cover_art_id=cover_art_id,
    )
    db.add(track)
    db.flush()
    return track


def test_resolve_track_covers_matches_single_helper() -> None:
    db = SessionLocal()
    try:
        server1 = _server(db, "server-1")
        server2 = _server(db, "server-2")
        s1 = str(server1.id)
        s2 = str(server2.id)

        _album(db, s1, "album", "album-cover")
        _album(db, s1, "sibling-album", None)
        _album(db, s1, "own-album", "other-cover")
        _album(db, s1, "empty-album", "")
        _album(db, s2, "album", "other-server-cover")
        _album(db, s2, "sibling-album", None)

        own = _track(
            db,
            s1,
            album_external_id="own-album",
            cover_art_id=" own-cover ",
        )
        album = _track(db, s1, album_external_id="album")
        sibling = _track(db, s1, album_external_id="sibling-album")
        _track(db, s1, album_external_id="sibling-album", cover_art_id="sibling-cover")
        sibling_other_server = _track(db, s2, album_external_id="sibling-album")
        _track(db, s2, album_external_id="sibling-album", cover_art_id="s2-cover")
        none = _track(db, s1, album_external_id="missing-album")
        empty = _track(db, s1, album_external_id="empty-album")
        no_album = _track(db, s1)
        empty_album_ext = _track(db, s1, album_external_id=" ")
        other_server = _track(db, s2, album_external_id="album")

        tracks = [
            own,
            album,
            sibling,
            sibling_other_server,
            none,
            empty,
            no_album,
            empty_album_ext,
            other_server,
            album,  # duplicate input does not change result
            Track(
                id="",
                server_id=s1,
                external_id="no-id",
                title="No id",
                album_external_id="album",
            ),
        ]
        # The unsaved extra Track is not part of single-helper comparison.
        comparable = tracks[:-1]

        expected = {
            str(track.id): resolve_track_cover_id(db, track)
            for track in comparable
        }
        actual = resolve_track_covers(db, tracks)

        assert actual == expected
        assert actual[str(own.id)] == "own-cover"
        assert actual[str(album.id)] == "album-cover"
        assert actual[str(sibling.id)] == "sibling-cover"
        assert actual[str(sibling_other_server.id)] == "s2-cover"
        assert actual[str(none.id)] is None
        assert actual[str(empty.id)] is None
        assert actual[str(no_album.id)] is None
        assert actual[str(empty_album_ext.id)] is None
        assert actual[str(other_server.id)] == "other-server-cover"
    finally:
        db.close()


def test_resolve_track_covers_queries_album_and_sibling_once_per_batch() -> None:
    db = SessionLocal()
    try:
        server = _server(db, "server")
        server_id = str(server.id)
        tracks = [
            _track(db, server_id, album_external_id=f"album-{idx}")
            for idx in range(20)
        ]
        db.flush()

        statements: list[str] = []
        bind = db.get_bind()

        def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(bind, "before_cursor_execute", _record)
        try:
            result = resolve_track_covers(db, tracks)
        finally:
            event.remove(bind, "before_cursor_execute", _record)

        assert len(result) == len(tracks)
        assert all(value is None for value in result.values())
        assert len(statements) == 2, statements
    finally:
        db.close()


def test_resolve_track_covers_own_cover_needs_no_sql() -> None:
    db = SessionLocal()
    try:
        server = _server(db, "server")
        tracks = [
            _track(
                db,
                str(server.id),
                album_external_id="album",
                cover_art_id=f"cover-{idx}",
            )
            for idx in range(20)
        ]
        db.flush()

        statements: list[str] = []
        bind = db.get_bind()

        def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(bind, "before_cursor_execute", _record)
        try:
            result = resolve_track_covers(db, tracks)
        finally:
            event.remove(bind, "before_cursor_execute", _record)

        assert len(statements) == 0, statements
        assert [result[str(track.id)] for track in tracks] == [
            f"cover-{idx}" for idx in range(20)
        ]
    finally:
        db.close()
