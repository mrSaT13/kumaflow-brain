"""Каталог волн и жёсткая волна по десятилетию (пилот «2010-е»).

Регрессия на главное опасение: без `decade` путь обычной волны не меняется.
"""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

from app.db.database import SessionLocal, init_db
from app.db.models import MediaServer, MediaUser, Track
from app.services import rec_feedback as _rfb
from app.services import wave as _wave
from app.services import wave_catalog as _catalog


def _seed():
    init_db()
    db = SessionLocal()
    try:
        srv = db.query(MediaServer).filter_by(name="t", url="http://x").first()
        if srv is None:
            srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                              url="http://x", enabled=True)
            db.add(srv)
            db.commit()
        u = db.query(MediaUser).filter_by(username="catalog_tester").first()
        if u is None:
            u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                          external_id="catalog_tester", username="catalog_tester")
            db.add(u)
            db.commit()
        # По 3 трека в трёх эпохах: жёсткий фильтр обязан вернуть только 2010-е.
        for prefix, year in (("d00", 2005), ("d10", 2014), ("d20", 2024)):
            for i in range(3):
                ext = f"{prefix}-{i}"
                if not db.query(Track).filter_by(server_id=srv.id, external_id=ext).first():
                    db.add(Track(id=str(_uuid.uuid4()), server_id=srv.id,
                                 external_id=ext, title=f"{prefix} song {i}",
                                 artist_name=f"{prefix} artist {i}", year=year))
        db.commit()
        return str(u.id)
    finally:
        db.close()


UID = _seed()


def test_decade_wave_is_strict_and_tagged():
    db = SessionLocal()
    try:
        res = _wave.wave_continue(db, UID, queue=[], count=6,
                                  decade=2015, card_id="decade:2010")
        assert res["decade"]["requested"] == 2010
        assert res["decade"]["strict"] is True
        assert res["card_id"] == "decade:2010"
        tracks = res["tracks"]
        assert tracks, "в 2010-х должны быть треки"
        assert all(str(t.get("external_id") or "").startswith("d10-")
                   for t in tracks), [t.get("external_id") for t in tracks]
    finally:
        db.close()


def test_ordinary_wave_keeps_old_behaviour():
    db = SessionLocal()
    try:
        res = _wave.wave_continue(db, UID, queue=[], count=6)
        assert res["decade"] is None
        assert res["card_id"] is None
        assert res["tracks"], "обычная волна должна что-то вернуть"
    finally:
        db.close()


def test_catalog_has_decade_card_without_tagging_main_wave():
    db = SessionLocal()
    try:
        cat = _catalog.build_catalog(db, UID)
        sections = {s["id"]: s for s in cat["sections"]}
        assert set(sections) >= {"for_you", "mood", "activity", "trends",
                                "discovery", "decades"}
        main = sections["for_you"]["cards"][0]
        assert main["id"] == "wave:main"
        assert "card_id" not in main["play"]["body"]
        dec = next(c for c in sections["decades"]["cards"]
                   if c["id"] == "decade:2010")
        assert dec["ready"] is True
        assert dec["available"] >= 3
        assert dec["play"]["body"]["decade"] == 2010
        assert dec["play"]["body"]["card_id"] == "decade:2010"
        assert dec["playlist"]["body"]["kind"] == "decade"
    finally:
        db.close()


def test_catalog_endpoint_and_live_badge_fields():
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app)
    r = c.get("/api/wave/catalog", params={"user_id": UID})
    assert r.status_code == 200
    sections = {s["id"] for s in r.json()["sections"]}
    assert {"for_you", "mood", "activity", "trends", "discovery", "decades"} <= sections

    r = c.post("/api/wave/publish", json={
        "user_id": UID, "queue": ["d10-0", "d10-1"],
        "current_track_id": "d10-0", "device": "catalog-test",
        "card_id": "decade:2010", "playlist_name": "Волна 2010-е",
    })
    assert r.status_code == 200
    live = c.get("/api/wave/live", params={
        "user_id": UID, "device": "catalog-test"}).json()
    assert live["card_id"] == "decade:2010"
    assert live["playlist_name"] == "Волна 2010-е"
    assert live["updated_at"]
    devs = {d["device_id"]: d for d in live["devices"]}
    assert devs["catalog-test"]["card_id"] == "decade:2010"


def test_card_id_reaches_feedback_summary():
    db = SessionLocal()
    try:
        _, tids = _feedback_setup(db)
        card_key = "test:" + _uuid.uuid4().hex[:8]
        _rfb.mark_served(db, UID, [
            {"track_id": tids[0], "score_raw": 0.8},
            {"track_id": tids[1], "score_raw": 0.7},
        ], source="wave", card_id=card_key)
        _rfb.mark_outcome(db, UID, tids[0], "like")
        _rfb.mark_outcome(db, UID, tids[1], "skip", position_sec=4)
        s = _rfb.summary(db, user_id=UID, days=1, source="wave")
        cards = {g["key"]: g for g in s["by_card"]}
        card = cards[card_key]
        assert card["served"] == 2
        assert card["liked"] == 1
        assert card["early_skip"] == 1
    finally:
        db.query(_rf_model()).filter_by(user_id=UID).delete()
        db.commit()
        db.close()


def _rf_model():
    from app.db.models import RecommendationFeedback
    return RecommendationFeedback


def _feedback_setup(db):
    srv = db.query(MediaServer).first()
    tracks = []
    for i in range(2):
        ext = f"fb-card-{i}"
        t = db.query(Track).filter_by(server_id=srv.id, external_id=ext).first()
        if t is None:
            t = Track(id=str(_uuid.uuid4()), server_id=srv.id,
                      external_id=ext, title=f"fb {i}")
            db.add(t)
            db.commit()
        tracks.append(str(t.id))
    return UID, tracks
