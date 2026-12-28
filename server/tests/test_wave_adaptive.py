"""0.5.12: адаптивные session-сиды/скользящий якорь (за флагом) + eval_wave."""
import uuid as _uuid

from app.services import rec_tuning as _rt
from app.services import wave as _wave
from app.verify_wave_eval import compute_metrics


def test_session_positive_ids_only_positive_and_skip_excluded():
    from app.db.database import SessionLocal
    from app.db.models import MediaServer, MediaUser, Track

    db = SessionLocal()
    try:
        srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="adapt-t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.flush()
        u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                      external_id="adapt_tester", username="adapt_tester")
        db.add(u)
        db.flush()
        t_ok = Track(id=str(_uuid.uuid4()), server_id=srv.id, external_id="adapt-ok",
                     title="OK", artist_name="A")
        t_sk = Track(id=str(_uuid.uuid4()), server_id=srv.id, external_id="adapt-skip",
                     title="SK", artist_name="B")
        t_ok2 = Track(id=str(_uuid.uuid4()), server_id=srv.id, external_id="adapt-ok2",
                      title="OK2", artist_name="C")
        db.add_all([t_ok, t_sk, t_ok2])
        db.flush()
        events = [
            {"track_id": t_ok.id, "action": "complete"},
            {"track_id": "adapt-skip", "action": "skip"},      # внешний id, скипнут
            {"track_id": "adapt-ok2", "action": "like"},
            {"track_id": t_ok.id, "action": "skip"},           # позже скипнут -> исключаем
        ]
        got = _wave._session_positive_ids(db, events, limit=5)
        assert str(t_ok2.id) in got
        assert str(t_ok.id) not in got
        assert str(t_sk.id) not in got
    finally:
        db.close()


def test_session_positive_ids_ignores_empty_and_noise():
    assert _wave._session_positive_ids(None, None) == []
    assert _wave._session_positive_ids(None, [], limit=3) == []


def test_adaptive_tuning_keys_are_valid():
    clean = _rt._clean_patch({"playlists": {
        "seed_session_adaptive": 1,
        "seed_session_max": 2,
        "seed_anchor_decay_min": 30,
        "seed_anchor_decay_tracks": 6,
    }}, for_user=False)
    pl = clean.get("playlists") or {}
    assert pl.get("seed_session_adaptive") == 1.0
    assert pl.get("seed_session_max") == 2.0
    assert pl.get("seed_anchor_decay_min") == 30.0
    assert pl.get("seed_anchor_decay_tracks") == 6.0
    # старые дефолтные ключи не сломались
    assert _rt.DEFAULTS["playlists"]["seed_top_default"] == 0.5
    assert _rt.DEFAULTS["playlists"]["seed_session_adaptive"] == 0


def test_eval_metrics_simple():
    rows = [
        {"batch": "b1", "pos": 0, "outcome": "completed"},
        {"batch": "b1", "pos": 1, "outcome": "early_skip"},
        {"batch": "b1", "pos": 2, "outcome": "liked"},
        {"batch": "b1", "pos": 3, "outcome": "completed"},
        {"batch": "b2", "pos": 0, "outcome": "early_skip"},
    ]
    m = compute_metrics(rows)
    assert m["batches"] == 2
    assert m["batches_with_positives"] == 1
    assert m["tracks"] == 5
    assert m["recall_at_10"] == 1.0
    assert m["recall_at_20"] == 1.0
    assert m["early_skip_auc"] is not None
    # пустой вход не падает
    empty = compute_metrics([])
    assert empty["batches"] == 0 and empty["recall_at_10"] is None
