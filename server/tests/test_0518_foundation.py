"""0.5.18: replay с реальными каналами (CLAP/теги), ручки вкуса и негативы."""
import uuid

import pytest
import numpy as np
from sqlalchemy.orm import Session as _Session

from app.db.database import engine
from app.db.models import (
    MediaServer, MediaUser, TasteFeedback, Track, TrackEmbedding,
)
from app.services import feedback_controls as _fc
from app.services import wave as _wave
from app.services import wave_replay as _wr

_CREATED = {"servers": []}


def _real_db():
    return _Session(bind=engine, autoflush=False, expire_on_commit=False)


def _cleanup():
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
                c.query(TasteFeedback).filter(
                    TasteFeedback.user_id.in_(uids)).delete(synchronize_session=False)
            if tids:
                c.query(TrackEmbedding).filter(
                    TrackEmbedding.track_id.in_(tids)).delete(synchronize_session=False)
                c.query(Track).filter(Track.id.in_(tids)).delete(synchronize_session=False)
            if uids:
                c.query(MediaUser).filter(MediaUser.id.in_(uids)).delete(
                    synchronize_session=False)
            c.query(MediaServer).filter(MediaServer.id == sid).delete(
                synchronize_session=False)
        c.commit()
    finally:
        c.close()


@pytest.fixture(autouse=True)
def _cleanup_0518():
    _CREATED["servers"].clear()
    _fc.invalidate()
    yield
    _cleanup()
    _CREATED["servers"].clear()
    _fc.invalidate()


def _srv_u(db):
    srv = MediaServer(id=str(uuid.uuid4()), type="navidrome", name="t",
                      url="http://x", enabled=True)
    db.add(srv)
    db.flush()
    _CREATED["servers"].append(srv.id)
    u = MediaUser(id=str(uuid.uuid4()), server_id=srv.id,
                  external_id="u-" + uuid.uuid4().hex[:6],
                  username="u-" + uuid.uuid4().hex[:6])
    db.add(u)
    db.flush()
    return srv, u


def test_replay_adds_clap_and_tags_channels_and_personal_hybrid():
    ids = ["h1", "h2", "target", "other"]
    # target максимально близок к среднему истории h1/h2, other — далёк.
    M = np.asarray([[1, 0], [1, 0], [0.99, 0.05], [0, 1]], dtype=np.float32)
    M /= np.linalg.norm(M, axis=1, keepdims=True)
    row_of = {t: i for i, t in enumerate(ids)}
    index = (ids, M, row_of)
    sessions = [
        {"user_id": "u1", "ts": 1, "tracks": ["h1", "h2"]},
        {"user_id": "u1", "ts": 2, "tracks": ["target"]},
        {"user_id": "u2", "ts": 1, "tracks": ["h1", "other"]},
        {"user_id": "u2", "ts": 2, "tracks": ["other"]},
    ]
    res = _wr.replay_from_sessions(sessions, top_k=10, recent_exclude=0,
                                   clap_index=index, tag_index=index)
    ch = res["channels"]
    assert set(ch) == {"popularity", "cooccur_user", "cooccur_global",
                       "clap_knn", "tags", "hybrid"}
    assert ch["clap_knn"]["recall@10"] > 0.5
    assert ch["tags"]["recall@10"] > 0.5
    assert ch["hybrid"]["recall@10"] > 0
    # Без индексов — ровно старые 4 канала (совместимость baseline 0.5.16).
    old = _wr.replay_from_sessions(sessions, top_k=10, recent_exclude=0)
    assert set(old["channels"]) == {"popularity", "cooccur_user",
                                    "cooccur_global", "hybrid"}


def test_feedback_controls_signal_and_apply_in_score_candidates():
    db = _real_db()
    try:
        srv, u = _srv_u(db)
        t_good = Track(id=str(uuid.uuid4()), server_id=srv.id,
                       external_id="f1", title="Good Artist Track",
                       artist_name="Artist Alpha", genre="rock")
        t_bad = Track(id=str(uuid.uuid4()), server_id=srv.id,
                      external_id="f2", title="Bad Artist Track",
                      artist_name="Artist Beta", genre="rock")
        db.add_all([t_good, t_bad])
        db.commit()
        before = {r["track_id"]: r for r in _wave.score_candidates(
            db, u.id, [t_good.id, t_bad.id], [t_good.id], {})}
        # «больше такого» артисту Alpha, «меньше такого» Beta
        _fc.set_signal(db, u.id, "artist", "Artist Alpha", "more")
        _fc.set_signal(db, u.id, "artist", "Artist Beta", "less")
        mid = _fc.get_map(db, u.id)
        assert mid["artist"]["artist alpha"] == 1.0
        assert mid["artist"]["artist beta"] == -1.0
        after = {r["track_id"]: r for r in _wave.score_candidates(
            db, u.id, [t_good.id, t_bad.id], [t_good.id], {})}
        assert after[t_good.id]["score_raw"] > before[t_good.id]["score_raw"]
        assert after[t_bad.id]["score_raw"] < before[t_bad.id]["score_raw"]
        assert after[t_good.id]["comp"]["feedback"] > 0
        assert after[t_bad.id]["comp"]["feedback"] < 0
        assert after[t_good.id]["channel"] == "feedback" or _wave.score_candidates(
            db, u.id, [t_good.id], [], {})[0]["score_raw"] > 0
        # clear снимает сигнал
        _fc.set_signal(db, u.id, "artist", "Artist Alpha", "clear")
        assert _fc.get_map(db, u.id)["artist"].get("artist alpha") is None
        # неизвестный kind/action -> ValueError
        with pytest.raises(ValueError):
            _fc.set_signal(db, u.id, "bogus", "x", "more")
        with pytest.raises(ValueError):
            _fc.set_signal(db, u.id, "artist", "x", "bogus")
    finally:
        db.close()
