"""A: Rotor-подобный контракт сессии волны.

Проверяем три вещи:
  1. radio_session_id liveёт как сессия: version/revision и завершение прошлой;
  2. settings_change — отдельный rebuild_reason и имеет приоритет над morph;
  3. смена любой пилюли (не только mood/activity) включает morph.
"""
import uuid

from app.db.database import SessionLocal
from app.db.models import (
    MediaServer,
    MediaUser,
    RecommendationFeedback,
    Track,
    WaveSession,
)
from app.services import wave as _wave
from app.services import wave_session as _wavesess


def _seed(prefix="sesscontract"):
    db = SessionLocal()
    srv = MediaServer(
        id=str(uuid.uuid4()), type="navidrome", name=prefix,
        url=f"http://{prefix}.invalid", enabled=True,
    )
    u = MediaUser(
        id=str(uuid.uuid4()), server_id=srv.id, external_id=prefix, username=prefix,
    )
    t = Track(
        id=str(uuid.uuid4()), server_id=srv.id, external_id=f"{prefix}-t",
        title=f"{prefix} track", artist_name="KumaFlow", duration_sec=180,
    )
    db.add_all([srv, u, t])
    db.commit()
    return db, str(u.id), str(t.id)


def test_session_versions_and_recreation():
    db, uid, _ = _seed("sessversions")
    try:
        a = _wavesess.upsert_session(
            db, user_id=uid, radio_session_id="s1", device_id="pc",
            settings={"mood": "calm"},
        )
        assert a["wave_version"] == 1 and a["wave_revision"] == 0
        b = _wavesess.upsert_session(
            db, user_id=uid, radio_session_id="s1", device_id="pc",
            settings={"mood": "calm"},
        )
        assert b["wave_version"] == 1 and b["wave_revision"] == 1
        c = _wavesess.upsert_session(
            db, user_id=uid, radio_session_id="s1", device_id="pc",
            settings={"mood": "calm", "language": "foreign"},
            changed_keys=["language"], rebuild_reason="settings_change",
        )
        assert c["wave_version"] == 2 and c["settings_changed"] is True
        row = db.get(WaveSession, "s1")
        assert row.setting_language == "foreign"
        assert row.setting_mood_energy == "calm"
        assert row.rebuild_reason == "settings_change"

        _wavesess.upsert_session(
            db, user_id=uid, radio_session_id="s2", device_id="pc",
            settings={"mood": "calm"},
        )
        assert db.get(WaveSession, "s1").ended_at is not None
        assert db.get(WaveSession, "s2").ended_at is None
    finally:
        db.close()


def test_settings_change_wins_over_morph_and_is_recorded():
    db, uid, _ = _seed("sesschange")
    try:
        r = _wave.wave_continue(
            db, uid, queue=[], count=5,
            settings={"mood": "calm", "language": "foreign"},
            rebuild_reason="morph", settings_changed=True,
            changed_keys=["language"], settings_version=42,
        )
        assert r["rebuild_reason"] == "settings_change"
        assert r["settings_version"] == 42
        assert r["settings_changed"] is True
        assert "language" in r["morph_settings"]
        row = db.query(RecommendationFeedback).filter_by(user_id=uid).first()
        assert row is not None
        assert row.rebuild_reason == "settings_change"
        # 0.5.20: в snapshot добавлены служебные ключи эксперимента (_adaptive…)
        snap = row.settings_snapshot or {}
        assert snap.get("mood") == "calm" and snap.get("language") == "foreign"
        assert snap.get("_adaptive") in (0, 1)
    finally:
        db.close()


def test_repeated_recent_events_do_not_break_wave_continue():
    """Регресс прода: повторная отправка 3 скипов → skip3-дизлайк,
    который уже есть в БД, больше не роняет волну UniqueViolation."""
    db, uid, tid = _seed("dupdislike")
    try:
        events = [
            {"track_id": tid, "action": "skip", "position_sec": 2}
            for _ in range(3)
        ]
        for _ in range(3):
            r = _wave.wave_continue(
                db, uid, queue=[], count=3,
                settings={"mood": "calm"}, recent_events=events,
            )
            assert r["tracks"] is not None
    finally:
        db.close()


def test_wave_continue_http_with_session():
    from fastapi.testclient import TestClient

    from app.main import app

    db, uid, _ = _seed("sesshttp")
    try:
        c = TestClient(app)
        r = c.post("/api/wave/continue", json={
            "user_id": uid, "queue": [], "count": 5,
            "settings": {"mood": "calm", "language": "foreign"},
            "radio_session_id": "sess-http-1", "batch_id": "sess-http-1:b1",
            "sequence": 1, "rebuild_reason": "radio_start",
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["wave_session"]["wave_version"] == 1
        assert body["wave_session"]["wave_revision"] == 0
        assert body["settings_version"] >= 1
    finally:
        db.close()


def test_only_settings_change_survives_feedback_override():
    db, uid, tid = _seed("sesspriority")
    try:
        events = [
            {"track_id": tid, "action": "skip", "position_sec": 2}
            for _ in range(4)
        ]
        r = _wave.wave_continue(
            db, uid, queue=[], count=5, settings={"mood": "calm"},
            recent_events=events, settings_changed=True,
            changed_keys=["mood"],
        )
        assert r["rebuild_reason"] == "settings_change"
    finally:
        db.close()
