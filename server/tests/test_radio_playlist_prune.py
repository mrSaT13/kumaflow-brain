"""Ретеншн автоплейлистов «Волна по …»: база не растёт бесконечно.

Проверяем чистую логику `_prune_old_radio_playlists` без HTTP/сети:
  * сверх лимита старые плейлисты удаляются вместе со строками треков;
  * свежие остаются;
  * external_id удалённых возвращаются — по ним фоновая задача убирает копии
    в Navidrome (сам сетевой вызов здесь не делаем).
"""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid
from datetime import datetime, timedelta

from app.api.wave import _prune_old_radio_playlists
from app.db.database import SessionLocal, init_db
from app.db.models import MediaServer, MediaUser, Playlist, PlaylistTrack, Track


def _setup(n_tracks: int = 3):
    init_db()
    db = SessionLocal()
    srv = db.query(MediaServer).first()
    if srv is None:
        srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.commit()
    u = db.query(MediaUser).filter_by(username="prune_tester").first()
    if u is None:
        u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                      external_id="prune_tester", username="prune_tester")
        db.add(u)
        db.commit()
    tids = []
    for i in range(n_tracks):
        ext = f"pr_{i}"
        t = db.query(Track).filter_by(external_id=ext).first()
        if t is None:
            t = Track(id=str(_uuid.uuid4()), server_id=srv.id, external_id=ext,
                      title=f"p {i}", artist_name=f"a {i}", genre="rock")
            db.add(t)
            db.commit()
        tids.append(str(t.id))
    db.close()
    return str(srv.id), str(u.id), tids


SRV, UID, TIDS = _setup()


def _cleanup():
    db = SessionLocal()
    try:
        rows = db.query(Playlist).filter(
            Playlist.server_id == SRV, Playlist.owner_user_id == UID).all()
        for p in rows:
            db.query(PlaylistTrack).filter(
                PlaylistTrack.playlist_id == p.id).delete()
            db.delete(p)
        db.commit()
    finally:
        db.close()


def _make(db, label: str, when: datetime, ext: str | None = None):
    p = Playlist(
        id=str(_uuid.uuid4()), server_id=SRV, owner_user_id=UID,
        name=f"Волна по {label}", is_auto_generated=True,
        generated_for_date=when, external_id=ext,
    )
    db.add(p)
    db.flush()
    for pos, tid in enumerate(TIDS):
        db.add(PlaylistTrack(playlist_id=p.id, track_id=tid, position=pos))
    return p


def test_prune_keeps_latest_and_returns_remote_ids():
    _cleanup()
    db = SessionLocal()
    try:
        base = datetime(2026, 1, 1)
        # 3 старых (с external_id) + 12 свежих = 15 «Волна по …»
        for i in range(3):
            _make(db, f"old {i}", base + timedelta(days=i), ext=f"nav-old-{i}")
        for i in range(12):
            _make(db, f"new {i}", base + timedelta(days=10 + i))
        db.commit()

        remote = _prune_old_radio_playlists(db, SRV, UID, keep=10)
        db.commit()

        left = db.query(Playlist).filter(
            Playlist.server_id == SRV, Playlist.owner_user_id == UID,
            Playlist.name.like("Волна по%")).all()
        assert len(left) == 10, f"осталось {len(left)}"
        # Самые свежие уцелели, самые старые ушли.
        names = {p.name for p in left}
        assert "Волна по new 11" in names
        assert "Волна по old 0" not in names
        # Копии в Navidrome: вернулись id только реально удалённых.
        assert set(remote) == {"nav-old-0", "nav-old-1", "nav-old-2"}, remote
        # Строки треков удалённых плейлистов не осиротели.
        orphans = (db.query(PlaylistTrack)
                   .filter(~PlaylistTrack.playlist_id.in_(
                       db.query(Playlist.id).filter(
                           Playlist.server_id == SRV)))
                   .count())
        assert orphans == 0, orphans
    finally:
        db.close()
        _cleanup()


def test_prune_is_noop_below_limit():
    _cleanup()
    db = SessionLocal()
    try:
        base = datetime(2026, 2, 1)
        for i in range(4):
            _make(db, f"few {i}", base + timedelta(days=i), ext=f"nav-few-{i}")
        db.commit()

        remote = _prune_old_radio_playlists(db, SRV, UID, keep=10)
        db.commit()
        assert remote == []
        assert db.query(Playlist).filter(
            Playlist.server_id == SRV, Playlist.owner_user_id == UID).count() == 4
    finally:
        db.close()
        _cleanup()


def test_prune_ignores_other_users_playlists():
    _cleanup()
    db = SessionLocal()
    try:
        base = datetime(2026, 3, 1)
        for i in range(12):
            _make(db, f"mine {i}", base + timedelta(days=i))
        # Чужой пользователь с тем же сервером — его плейлисты не трогаем.
        other = _make(db, "someone else", base)
        other.owner_user_id = str(_uuid.uuid4())
        db.commit()

        _prune_old_radio_playlists(db, SRV, UID, keep=10)
        db.commit()
        assert db.query(Playlist).filter(Playlist.id == other.id).count() == 1
    finally:
        db.close()
        _cleanup()
