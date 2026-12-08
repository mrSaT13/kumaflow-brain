"""Ограничитель одновременных волн: лишний запрос получает 429, а не висит."""
import os
import threading

os.environ["REDIS_HOST"] = "localhost"

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import wave as wave_api
from app.db import models
from app.db.database import SessionLocal
from app.main import app

client = TestClient(app)


def test_limiter_rejects_when_all_slots_busy(monkeypatch):
    limiter = threading.BoundedSemaphore(1)
    monkeypatch.setattr(wave_api, "_WAVE_LIMITER", limiter)
    limiter.acquire()
    try:
        with pytest.raises(HTTPException) as exc:
            wave_api._acquire_wave_slot()
        assert exc.value.status_code == 429
    finally:
        limiter.release()

    slot = wave_api._acquire_wave_slot()
    assert slot is limiter
    wave_api._release_wave_slot(slot)


def test_limiter_disabled_when_zero(monkeypatch):
    monkeypatch.setenv(wave_api._WAVE_MAX_CONCURRENCY_ENV, "0")
    assert wave_api._make_wave_limiter() is None


def test_wave_continue_returns_429_when_busy(monkeypatch):
    db = SessionLocal()
    try:
        srv = db.query(models.MediaServer).first()
        if srv is None:
            srv = models.MediaServer(type="navidrome", name="t", url="http://x")
            db.add(srv)
            db.flush()
        u = models.MediaUser(server_id=srv.id, external_id="wave-busy-u",
                             username="wave-busy-u")
        db.add(u)
        db.flush()
        uid = str(u.id)
    finally:
        db.close()

    limiter = threading.BoundedSemaphore(1)
    monkeypatch.setattr(wave_api, "_WAVE_LIMITER", limiter)
    limiter.acquire()
    try:
        r = client.post("/api/wave/continue", json={"user_id": uid})
        assert r.status_code == 429, r.text
    finally:
        limiter.release()


def test_phase_timer_reports_marks_over_threshold(monkeypatch):
    import app.core.logging as core_logging
    from app.services import wave_timing

    lines = []

    class FakeLog:
        def warning(self, message, *args):
            lines.append(message.format(*args))

    monkeypatch.setattr(wave_timing, "LOG_THRESHOLD_SEC", 0.0)
    monkeypatch.setattr(core_logging, "get_logger", lambda name=None: FakeLog())
    timer = wave_timing.PhaseTimer(user_id="u1", count=5)
    timer.mark("db")
    timer.mark("score")
    timer.log()
    assert len(lines) == 1
    assert "WAVE_TIMING" in lines[0]
    assert "db=" in lines[0] and "score=" in lines[0]


def test_phase_timer_stays_quiet_under_threshold(monkeypatch):
    from app.services import wave_timing

    monkeypatch.setattr(wave_timing, "LOG_THRESHOLD_SEC", 999.0)
    timer = wave_timing.PhaseTimer(user_id="u1", count=5)
    timer.mark("db")
    timer.log()  # не должен ни падать, ни требовать get_logger
