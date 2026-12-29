"""0.5.19: multi-window CLAP backfill — in-place combined vector, resume, status."""
import uuid

import numpy as np
import pytest
from sqlalchemy.orm import Session as _Session

from app.db.database import SessionLocal, engine
from app.db.models import (
    ClapAudioFailure, MediaServer, Track, TrackEmbedding,
)
from app.services import clap_multi as _cm

def test_multiwin_backfill_updates_in_place_and_marks_windowed(tmp_path):
    db = SessionLocal()
    try:
        srv = MediaServer(id=str(uuid.uuid4()), type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        t1 = Track(id=str(uuid.uuid4()), server_id=srv.id, external_id="mw1",
                   title="MW Good", artist_name="A", duration_sec=180)
        t2 = Track(id=str(uuid.uuid4()), server_id=srv.id, external_id="mw2",
                   title="MW Fail", artist_name="B", duration_sec=30)
        db.add_all([t1, t2])
        db.flush()
        old = np.asarray([1.0, 0.0], dtype=np.float32).tobytes()
        db.add(TrackEmbedding(track_id=t1.id, model="clap_audio", dim=2,
                              vector=old, windowed=False))
        db.add(TrackEmbedding(track_id=t2.id, model="clap_audio", dim=2,
                              vector=old, windowed=False))
        db.commit()

        seen = {}

        def fake_resolve(j, cfg, music_dir):
            return f"/fake/{j['id']}.mp3", None

        def fake_embed(src, duration_sec=None):
            seen[src] = duration_sec
            if "MW Fail" in src or src.endswith(f"{t2.id}.mp3"):
                return None
            return [3.0, 4.0]

        st0 = _cm.status(db)
        assert st0["total"] == 2 and st0["windowed"] == 0 and st0["pending"] == 2
        res = _cm.backfill_sync(db, limit=0, batch=10, embed_fn=fake_embed,
                                resolve_fn=fake_resolve)
        assert res["ok"] is True and res["processed"] == 2
        assert res["ok_count"] == 1 and res["failed"] == 1

        db.expire_all()
        r1 = db.get(TrackEmbedding, (t1.id, "clap_audio"))
        r2 = db.get(TrackEmbedding, (t2.id, "clap_audio"))
        assert r1.windowed is True and r2.windowed is True
        v = np.frombuffer(r1.vector, dtype=np.float32)
        assert abs(v[0] - 0.6) < 1e-5 and abs(v[1] - 0.8) < 1e-5
        # упавший трек сохраняет старый single-window вектор (fallback)
        assert r2.dim == 2 and np.frombuffer(r2.vector, dtype=np.float32)[0] == 1.0
        assert db.get(ClapAudioFailure, t2.id) is not None
        st1 = _cm.status(db)
        assert st1["windowed"] == 2 and st1["pending"] == 0
        assert st1["coverage_pct"] == 100.0
        # лимит и повторный запуск: pending пуст, ничего не делает
        res2 = _cm.backfill_sync(db, limit=10, batch=10, embed_fn=fake_embed,
                                 resolve_fn=fake_resolve)
        assert res2["processed"] == 0
    finally:
        db.close()
