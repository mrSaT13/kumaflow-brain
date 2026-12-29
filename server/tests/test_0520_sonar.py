"""0.5.20: Сонар — Shazam-подобные отпечатки: плотные пики, допуск по частоте/dt,
гистограмма дельт в кадрах, распознавание среди множества мелодий."""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

import numpy as _np

from app.db.database import SessionLocal, init_db
from app.db.models import MediaServer, Track
from app.services import sonar as _sonar

SR = 11025


def _melody(seed: int, seconds: float = 18.0) -> _np.ndarray:
    """Синтетическая «песня»: пары тонов, меняющиеся каждые 0.45 с."""
    rnd = _np.random.RandomState(seed)
    n = int(SR * seconds)
    y = _np.zeros(n, dtype=float)
    t0 = 0.0
    while t0 < seconds:
        dur = 0.45
        seg_n = min(int(SR * dur), n - int(SR * t0))
        if seg_n <= 0:
            break
        f1, f2 = rnd.uniform(180, 1100), rnd.uniform(1100, 3200)
        t = _np.arange(seg_n) / SR
        env = _np.hanning(seg_n) ** 0.25
        y[int(SR * t0):int(SR * t0) + seg_n] += env * (
            _np.sin(2 * _np.pi * f1 * t) + 0.7 * _np.sin(2 * _np.pi * f2 * t))
        t0 += dur
    return y / max(1e-6, float(_np.abs(y).max())) * 0.8


def test_sonar_status_endpoint_works_and_flags_rebuild(monkeypatch):
    """GET /api/sonar не должен падать 500 (был NameError _sonar) и обязан
    показывать needs_rebuild при старой версии отпечатков."""
    from app.api import sonar as api_sonar
    from app.db.models import AppSetting
    from app.services import library_snapshot as _ls

    db = SessionLocal()
    try:
        init_db()
        monkeypatch.setattr(_ls, "snapshot_get", lambda *a, **k: {
            "tracks_total": 10, "fingerprinted": 4,
            "hashes_total": 100, "coverage_pct": 40.0,
        })
        row = db.get(AppSetting, "sonar_fingerprint_version")
        if row is None:
            db.add(AppSetting(key="sonar_fingerprint_version", value={"v": "old"}))
        else:
            row.value = {"v": "old"}
        db.commit()
        res = api_sonar.sonar_status(db=db)
        assert res["ok"] is True
        assert res["coverage"]["fingerprinted"] == 4
        assert res["fingerprint_version"] == _sonar.FINGERPRINT_VERSION
        assert res["needs_rebuild"] is True
        assert res["coverage_error"] is False
    finally:
        db.close()


def test_expand_query_hash_tolerates_freq_and_dt():
    h = _sonar._pack_hash(20, 35, 10)
    keys = set(_sonar._expand_query_hash(h))
    assert len(keys) == 45  # 3 freq1 × 3 freq2 × 5 dt
    assert h in keys
    assert _sonar._pack_hash(21, 35, 10) in keys  # ±1 бин по f1
    assert _sonar._pack_hash(20, 34, 9) in keys  # ±1 бин f2 и -1 шаг dt


def test_recognize_melody_among_distractors_with_noise():
    db = SessionLocal()
    try:
        init_db()
        srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome",
                          name="sonar-520", url="http://x", enabled=True)
        db.add(srv)
        db.commit()
        # 7 разных «песен», у каждой свой отпечаток
        tracks = {}
        for seed in range(7):
            tid = str(_uuid.uuid4())
            ext = f"s520-{seed}"
            db.add(Track(id=tid, server_id=srv.id, external_id=ext,
                         title=f"Melody {seed}", artist_name="Sonar520"))
            db.commit()
            hh = _sonar.fingerprint_samples(_melody(seed), SR)
            assert len(hh) > 40, (seed, len(hh))
            assert _sonar.store(db, tid, hh) == len(hh)
            tracks[seed] = (tid, ext)

        # запрос: кусок трека №3 с нецелочисленного смещения + шум «микрофона»
        full = _melody(3)
        off = int(3.37 * SR)
        q = full[off:off + int(10 * SR)].copy()
        rnd = _np.random.RandomState(42)
        q = q * 0.7 + rnd.randn(q.size) * 0.06
        qh = _sonar.fingerprint_samples(q, SR, max_seconds=10.0)
        assert len(qh) > 15, len(qh)
        m = _sonar.recognize_track(db, qh)
        assert m is not None, "мелодия не распознана"
        assert m["track_id"] == tracks[3][0]
        assert m["external_id"] == "s520-3"
        # чужой сигнал (не из библиотеки) не должен матчиться
        foreign = _melody(999, seconds=12.0) + rnd.randn(int(SR * 12.0)) * 0.05
        fh = _sonar.fingerprint_samples(foreign, SR, max_seconds=10.0)
        assert _sonar.recognize(db, fh) is None
    finally:
        db.close()
