"""0.5.20: missing_since для stale ID, фильтр волны/плеера, умный library_scan."""
from datetime import datetime, timedelta

from app.api import scan as scan_api
from app.db.database import SessionLocal
from app.db.models import AppSetting, MediaServer, ScanLog, ScanRun, Track
from app.services import playable as pl
from app.services.dedup import mark_missing_tracks, reconcile_navidrome_snapshot
from app.services.wave import _drop_missing_tracks
from app.workers import tasks


def _track(session, server_id, tid, ext, *, album=None, path=None, missing=None, title="Song"):
    t = Track(
        id=tid, server_id=server_id, external_id=ext, title=title,
        artist_name="Artist", album_name="Album", album_external_id=album,
        path=path, duration_sec=180, missing_since=missing,
    )
    session.add(t)
    return t


def _server(session, sid, url="http://music.invalid", typ="navidrome"):
    session.add(MediaServer(id=sid, type=typ, name="Navidrome", url=url, enabled=True))


def test_mark_missing_tracks_basic_and_guard():
    session = SessionLocal()
    sid = "srv-missing-basic"
    _server(session, sid)
    old = datetime.utcnow() - timedelta(days=3)
    cur = _track(session, sid, "tr-cur-0000000000000000000000000001", "cur", missing=old)
    stale = _track(session, sid, "tr-stale-00000000000000000000000001", "stale", album="alb-old")
    hidden = _track(session, sid, "tr-hid-000000000000000000000000001", "hidden", missing=old)
    disk = _track(session, sid, "tr-disk-00000000000000000000000001", "disk:abc")
    guard = _track(session, sid, "tr-guard-0000000000000000000000001", "guard", album="alb-current")
    session.commit()

    # Пустой снимок ничего не меняет (защита от «пометить всё»).
    empty = mark_missing_tracks(session, sid, set())
    assert empty["skipped"] == "empty_snapshot" and empty["marked"] == 0
    session.refresh(stale)
    assert stale.missing_since is None

    # dry-run: только считает, в БД не пишет.
    prev = mark_missing_tracks(session, sid, {"cur"}, album_ids={"alb-current"}, dry_run=True)
    assert prev["marked"] == 1 and prev["restored"] == 1 and prev["missing_total"] == 2
    session.refresh(stale)
    assert stale.missing_since is None

    res = mark_missing_tracks(session, sid, {"cur"}, album_ids={"alb-current"}, dry_run=False)
    assert res["marked"] == 1 and res["restored"] == 1 and res["missing_total"] == 2
    for t in (cur, stale, hidden, disk, guard):
        session.refresh(t)
    assert cur.missing_since is None          # вернулся в снимок — пометка снята
    assert stale.missing_since is not None    # вне снимка — помечен
    assert hidden.missing_since == old        # уже был помечен — дата не тронута
    assert disk.missing_since is None         # локальный disk: не трогаем
    assert guard.missing_since is None        # альбом в снимке (getAlbum мог не ответить) — не прячем

    # _drop_missing_tracks выкидывает помеченные и не трогает неизвестные meta.
    meta = {"cur": cur, "stale": stale}
    kept, dropped = _drop_missing_tracks(["stale", "cur", "unknown"], meta)
    assert kept == ["cur", "unknown"] and dropped == 1


def test_reconcile_marks_unmatched_stale_and_restores():
    session = SessionLocal()
    sid = "srv-reconcile-missing"
    _server(session, sid)
    cur = _track(session, sid, "tr-aaaa-000000000000000000000000001", "new-id",
                 path="Artist/Album/song.mp3")
    old = _track(session, sid, "tr-bbbb-000000000000000000000000001", "old-id",
                 path="/music/Artist/Album/song.mp3")
    dead = _track(session, sid, "tr-cccc-000000000000000000000000001", "dead-id",
                 path="Artist/Old/gone.mp3", title="Completely Gone")
    disk = _track(session, sid, "tr-dddd-000000000000000000000000001", "disk:z",
                 path="Artist/X/y.mp3")
    cur_id, old_id, dead_id, disk_id = cur.id, old.id, dead.id, disk.id
    session.commit()

    preview = reconcile_navidrome_snapshot(session, sid, {"new-id"}, dry_run=True)
    assert preview["stale"] == 2 and preview["groups"] == 1 and preview["tracks_to_merge"] == 1
    assert preview["missing_to_mark"] == 1  # dead-id; old-id уйдёт в merge, disk: не считается
    session.refresh(dead)
    assert dead.missing_since is None

    result = reconcile_navidrome_snapshot(session, sid, {"new-id"}, dry_run=False)
    assert result["merged"] == 1
    assert result["marked_missing"] == 1 and result["restored_present"] == 0
    assert result["missing_total"] == 1 and result["remaining_stale"] == 1
    session.expire_all()
    assert session.get(Track, cur_id) is not None
    assert session.get(Track, old_id) is None       # слит по пути
    dead2 = session.get(Track, dead_id)
    assert dead2 is not None and dead2.missing_since is not None
    assert session.get(Track, disk_id).missing_since is None

    # dead-id вернулся в снимок -> пометка снимается.
    back = reconcile_navidrome_snapshot(session, sid, {"new-id", "dead-id"}, dry_run=False)
    assert back["restored_present"] == 1 and back["missing_total"] == 0
    session.expire_all()
    assert session.get(Track, dead_id).missing_since is None


def test_playable_filter_excludes_missing():
    session = SessionLocal()
    sid = "srv-playable-missing"
    _server(session, sid)
    session.add(AppSetting(key="media_server", value={
        "type": "navidrome", "url": "http://music.invalid", "user": "u", "password": "p", "token": "",
    }))
    good = _track(session, sid, "tr-good-0000000000000000000000000001", "good-id")
    bad = _track(session, sid, "tr-bad-00000000000000000000000000001", "dead-id",
                 missing=datetime.utcnow())
    disk = _track(session, sid, "tr-dsk-0000000000000000000000000001", "disk:file")
    good_id, bad_id, disk_id = good.id, bad.id, disk.id
    session.commit()

    old_cache = dict(pl._exist_cache)
    try:
        pl._exist_cache["value"] = None
        assert pl.has_playable_tracks(session) is True
        f = pl.playable_filter(session)
        ids = {str(r[0]) for r in session.query(Track.id).filter(f).all()
               if str(r[0]).startswith("tr-")}
        assert good_id in ids and bad_id not in ids and disk_id not in ids
        kept, dropped = pl.playable_ids(session, [good_id, bad_id, disk_id])
        assert kept == [good_id] and dropped == 2
    finally:
        pl._exist_cache.clear()
        pl._exist_cache.update(old_cache)


class _FakeNavidrome:
    def __init__(self, *args, **kwargs):
        pass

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

    async def get_album_list2(self, *, type_, size, offset):
        if offset >= 1:
            return []
        return [{"id": "alb-1", "name": "Album 1"}]

    async def get_album(self, album_id):
        return {"song": [
            {"id": "song-1", "title": "One", "artistId": "a1", "artist": "A",
             "albumId": "alb-1", "album": "Album 1", "duration": 100},
            {"id": "song-2", "title": "Two", "artistId": "a1", "artist": "A",
             "albumId": "alb-1", "album": "Album 1", "duration": 120},
        ]}


def test_library_scan_skips_disk_import_by_default_and_marks_stale(monkeypatch):
    session = SessionLocal()
    sid = "srv-libscan-default"
    rid = "run-libscan-default"
    _server(session, sid)
    session.add(ScanRun(id=rid, server_id=sid, phase="library", status="running",
                        total_items=0, processed_items=0))
    stale = _track(session, sid, "tr-stale-999999999999999999999999999", "gone-song")
    stale_id = stale.id
    session.commit()

    calls = {"disk": 0, "finish": []}
    logs = []

    def _disk(*a, **k):
        calls["disk"] += 1
        return {"tracks": 0, "albums": 0, "artists": 0, "files": 0}

    def _finish(run_id, status="success", error=None):
        calls["finish"].append((run_id, status, error))

    monkeypatch.setattr(tasks, "_scan_disk_music", _disk)
    monkeypatch.setattr(tasks, "_append_log", lambda run_id, level, msg: logs.append((level, msg)))
    monkeypatch.setattr(tasks, "_finish_run", _finish)
    monkeypatch.setattr(tasks, "_is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr("app.services.media_server.get_media_server_config",
                        lambda db: {"url": "http://music.invalid"})
    monkeypatch.setattr("app.services.navidrome.client.SubsonicClient", _FakeNavidrome)

    result = tasks.library_scan(rid)

    assert result["status"] == "success"
    assert result["tracks"] == 2
    assert result["snapshot_complete"] is True
    assert calls["disk"] == 0, "при активном Navidrome локальный импорт не должен запускаться"
    assert any("Локальный импорт с диска пропущен" in m for _, m in logs)
    assert calls["finish"] and calls["finish"][0] == (rid, "success", None)
    assert not any(st == "failure" for _, st, _ in calls["finish"])
    session.expire_all()
    # Свежий снимок полный: пропавший трек помечен, импортированные — нет.
    assert session.get(Track, stale_id).missing_since is not None
    ids = {r[0] for r in session.query(Track.external_id).filter_by(server_id=sid).all()}
    assert {"song-1", "song-2", "gone-song"} <= ids

    # local_import=True — явное старое поведение (диск вызывается).
    rid2 = "run-libscan-import-on"
    session.add(ScanRun(id=rid2, server_id=sid, phase="library", status="running",
                        total_items=0, processed_items=0))
    session.commit()
    tasks.library_scan(rid2, local_import=True)
    assert calls["disk"] == 1


def test_library_phase_timeout_and_resume_policy():
    fn, timeout, base = scan_api._phase_spec("library")
    assert fn is tasks.library_scan
    assert timeout == scan_api.LIBRARY_JOB_TIMEOUT >= 21600
    assert "local_import" in base and base["local_import"] is None
    # «Продолжить» не должно запускать полный дубль-скан библиотеки/сверки.
    assert "library" not in scan_api.RESUMABLE_PHASES
    assert "navidrome_reconcile" not in scan_api.RESUMABLE_PHASES
