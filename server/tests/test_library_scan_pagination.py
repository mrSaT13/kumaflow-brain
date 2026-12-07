from app.db.database import SessionLocal
from app.db.models import MediaServer, ScanRun, Track
from app.workers import tasks


class _ShortPageNavidrome:
    """Navidrome-compatible server that caps pages below the requested size."""

    def __init__(self, *args, **kwargs):
        self.album_requests: list[int] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def ping(self):
        return True

    async def get_music_folders(self):
        return []

    async def get_scan_status(self):
        return {"scanning": False}

    async def get_album_list2(self, *, type_: str, size: int, offset: int):
        self.album_requests.append(offset)
        if offset >= 3:
            return []
        # Simulate a server-side cap smaller than the requested page size.
        return [{"id": f"album-{offset}", "name": f"Album {offset}"}]

    async def get_album(self, album_id: str):
        return {
            "song": [{
                "id": f"song-{album_id}",
                "title": f"Song {album_id}",
                "artistId": "artist-1",
                "artist": "Artist",
                "albumId": album_id,
                "album": album_id,
                "duration": 180,
            }],
        }


def test_library_scan_does_not_stop_after_short_pages(monkeypatch):
    client = _ShortPageNavidrome()
    server_id = "server-short-pages"
    run_id = "run-short-pages"

    with SessionLocal() as db:
        db.add(MediaServer(id=server_id, type="navidrome", name="Navidrome", url="http://music.invalid", enabled=True))
        db.add(ScanRun(id=run_id, server_id=server_id, phase="library", status="running", total_items=0, processed_items=0))
        db.commit()

    monkeypatch.setattr(tasks, "_scan_disk_music", lambda *args, **kwargs: {"tracks": 0, "albums": 0, "artists": 0, "files": 0})
    monkeypatch.setattr(tasks, "_append_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "_finish_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "_is_cancelled", lambda *args, **kwargs: False)
    monkeypatch.setattr("app.services.media_server.get_media_server_config", lambda db: {"url": "http://music.invalid"})
    monkeypatch.setattr("app.services.navidrome.client.SubsonicClient", lambda *args, **kwargs: client)

    result = tasks.library_scan(run_id)

    assert result["status"] == "success"
    with SessionLocal() as db:
        tracks = db.query(Track).filter(Track.server_id == server_id).all()
    assert {track.external_id for track in tracks} == {"song-album-0", "song-album-1", "song-album-2"}
