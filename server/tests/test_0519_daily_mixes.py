"""0.5.19: Daily Mix по CLAP-кластерам — 2 микса, без повторов, замена старых."""
import uuid

import numpy as np
import pytest
from sqlalchemy.orm import Session as _Session

from app.db.database import engine
from app.db.models import (
    Favorite, MediaServer, MediaUser, Playlist, PlaylistTrack, Track,
)
from app.services import daily_mixes as _dm

_CREATED = {"servers": []}


def _real_db():
    return _Session(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def _cleanup_0519_dm():
    _CREATED["servers"].clear()
    yield
    if not _CREATED["servers"]:
        return
    c = _real_db()
    try:
        for sid in list(_CREATED["servers"]):
            uids = [str(r[0]) for r in c.query(MediaUser.id).filter(
                MediaUser.server_id == sid).all()]
            tids = [str(r[0]) for r in c.query(Track.id).filter(
                Track.server_id == sid).all()]
            if uids:
                pids = [str(r[0]) for r in c.query(Playlist.id).filter(
                    Playlist.owner_user_id.in_(uids)).all()]
                if pids:
                    c.query(PlaylistTrack).filter(
                        PlaylistTrack.playlist_id.in_(pids)).delete(
                        synchronize_session=False)
                    c.query(Playlist).filter(Playlist.id.in_(pids)).delete(
                        synchronize_session=False)
                c.query(Favorite).filter(Favorite.user_id.in_(uids)).delete(
                    synchronize_session=False)
            if tids:
                c.query(Track).filter(Track.id.in_(tids)).delete(
                    synchronize_session=False)
            if uids:
                c.query(MediaUser).filter(MediaUser.id.in_(uids)).delete(
                    synchronize_session=False)
            c.query(MediaServer).filter(MediaServer.id == sid).delete(
                synchronize_session=False)
        c.commit()
    finally:
        c.close()


def test_daily_mixes_clusters_and_replaces_old():
    db = _real_db()
    try:
        srv = MediaServer(id=str(uuid.uuid4()), type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.flush()
        _CREATED["servers"].append(srv.id)
        u = MediaUser(id=str(uuid.uuid4()), server_id=srv.id,
                      external_id="dm_u", username="dm_u")
        db.add(u)
        db.flush()
        # 5 «электронных» и 5 «акустических» треков с разными CLAP-векторами
        tracks = []
        vecs = []
        for i in range(5):
            t = Track(id=str(uuid.uuid4()), server_id=srv.id,
                      external_id=f"dm-e{i}", title=f"Electro {i}",
                      artist_name=f"E{i}", genre="electronic")
            tracks.append(t)
            vecs.append([1.0, 0.05 * i, 0.0, 0.0])
        for i in range(5):
            t = Track(id=str(uuid.uuid4()), server_id=srv.id,
                      external_id=f"dm-a{i}", title=f"Acoustic {i}",
                      artist_name=f"A{i}", genre="folk")
            tracks.append(t)
            vecs.append([0.0, 0.0, 1.0, 0.05 * i])
        db.add_all(tracks)
        db.flush()
        # любимые: по одному из каждого кластера
        for idx in (0, 5):
            db.add(Favorite(user_id=u.id, track_id=tracks[idx].id))
        db.commit()

        ids = [t.id for t in tracks]
        M = np.asarray(vecs, dtype=np.float32)
        M /= np.linalg.norm(M, axis=1, keepdims=True)
        idx = (ids, M, {t: i for i, t in enumerate(ids)})

        res = _dm.build_daily_mixes(
            db, u.id, n=5, mixes=2, library_index=idx,
            seed_ids=[tracks[0].id, tracks[5].id])
        assert res["ok"] is True and res["mixes"] == 2, res
        assert res["mode"] == "clap_clusters"
        pls = res["playlists"]
        assert len(pls) == 2
        assert all(p["tracks"] == 5 for p in pls)
        assert {p["name"] for p in pls} == {"Daily Mix 1", "Daily Mix 2"}
        sets = [set(p["track_ids"]) for p in pls]
        assert len(sets[0] & sets[1]) == 0  # треки не повторяются между миксами
        # первый кластер — электроника (все id из первой четвёрки)
        assert sets[0].issubset(set(ids[:5]))
        assert sets[1].issubset(set(ids[5:]))

        rows = db.query(Playlist).filter(
            Playlist.owner_user_id == u.id,
            Playlist.generated_playlist_type == _dm.KIND).all()
        assert len(rows) == 2
        cnt = db.query(PlaylistTrack).filter(
            PlaylistTrack.playlist_id.in_([r.id for r in rows])).count()
        assert cnt == 10

        # повторный запуск заменяет старые миксы, а не плодит дубли
        res2 = _dm.build_daily_mixes(
            db, u.id, n=5, mixes=2, library_index=idx,
            seed_ids=[tracks[0].id, tracks[5].id])
        assert res2["ok"] is True and res2["mixes"] == 2
        rows2 = db.query(Playlist).filter(
            Playlist.owner_user_id == u.id,
            Playlist.generated_playlist_type == _dm.KIND).all()
        assert len(rows2) == 2
        old_ids = {r.id for r in rows}
        assert {r.id for r in rows2}.isdisjoint(old_ids)
    finally:
        db.close()
