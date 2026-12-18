"""Co-occurrence сессии: разрыв >30 мин без session_id = новая сессия.

Регрессия: раньше derived-ключ сбрасывался на '_derived' после разрыва,
и треки до/после разрыва склеивались в одну «сессию» — рождались ложные
пары «что звучало рядом». Ключ должен храниться на юзера до нового разрыва.
"""
import uuid
from datetime import datetime, timedelta

from app.db.database import SessionLocal
from app.db.models import MediaServer, MediaUser, Track, PlayEvent
from app.services import recall as _recall


def _seed(db):
    srv = MediaServer(id=str(uuid.uuid4()), type="navidrome", name="t",
                      url="http://x", enabled=True)
    db.add(srv)
    db.flush()
    usr = MediaUser(id=str(uuid.uuid4()), server_id=srv.id,
                    external_id="u1", username="u1")
    db.add(usr)
    db.flush()
    tids = {}
    for name in ("a", "b", "c", "d"):
        t = Track(id=str(uuid.uuid4()), server_id=srv.id,
                  external_id=name, title=name, artist_name="X")
        db.add(t)
        tids[name] = t.id
    db.flush()
    return usr.id, tids


def _events(db, uid, tids, seq, t0, sid=None):
    for i, name in enumerate(seq):
        db.add(PlayEvent(user_id=uid, track_id=tids[name], action="play",
                         session_id=sid,
                         created_at=t0 + timedelta(minutes=4 * i)))
    db.flush()


def test_gap_splits_derived_sessions():
    db = SessionLocal()
    try:
        uid, tids = _seed(db)
        t0 = datetime(2026, 12, 9, 10, 0, 0)
        # сессия 1: a b a b (пара a-b встречается >= 2 раз)
        _events(db, uid, tids, ["a", "b", "a", "b"], t0)
        # разрыв 2 часа -> сессия 2: c d c d
        _events(db, uid, tids, ["c", "d", "c", "d"], t0 + timedelta(hours=2))
        m = _recall._build_cooccur_sync()
        ka, kb, kc, kd = tids["a"], tids["b"], tids["c"], tids["d"]
        assert ka in m and any(t == kb for t, _ in m[ka])
        assert kc in m and any(t == kd for t, _ in m[kc])
        # ложных пар через разрыв быть не должно
        assert all(t not in (kc, kd) for t, _ in m.get(ka, []))
        assert all(t not in (ka, kb) for t, _ in m.get(kc, []))
    finally:
        db.close()


def test_explicit_sessions_do_not_merge():
    db = SessionLocal()
    try:
        uid, tids = _seed(db)
        t0 = datetime(2026, 12, 9, 10, 0, 0)
        _events(db, uid, tids, ["a", "b", "a", "b"], t0, sid="s1")
        _events(db, uid, tids, ["c", "d", "c", "d"], t0, sid="s2")
        m = _recall._build_cooccur_sync()
        assert any(t == tids["b"] for t, _ in m.get(tids["a"], []))
        assert all(t not in (tids["c"], tids["d"]) for t, _ in m.get(tids["a"], []))
    finally:
        db.close()
