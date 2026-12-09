"""Занятия волны: коды, алиасы, каталог для плеера."""
import uuid as _uuid

from app.db.database import SessionLocal
from app.db.models import ArtistMetadata, MediaServer, Track
from app.services.bridge import language_hint_map
from app.services.wave import (
    ACTIVITY_ALIASES,
    ACTIVITY_CATALOG,
    ACTIVITY_PRESETS,
    CHARACTERISTIC_CATALOG,
    LANGUAGE_CATALOG,
    _norm_activity,
    _norm_characteristic,
    build_setting_seeds,
    norm_mood,
)


def test_canonical_codes_resolve():
    for code in ("wakeup", "commute", "work", "workout", "sleep",
                 "study", "party", "walk", "rest"):
        assert code in ACTIVITY_PRESETS, code
        assert _norm_activity(code) == code


def test_russian_aliases():
    assert _norm_activity("просыпаюсь") == "wakeup"
    assert _norm_activity("в дороге") == "commute"
    assert _norm_activity("работаю") == "work"
    assert _norm_activity("тренируюсь") == "workout"
    assert _norm_activity("засыпаю") == "sleep"
    assert _norm_activity("wake-up") == "wakeup"
    assert _norm_activity("fall-asleep") == "sleep"
    assert _norm_activity("") is None
    assert _norm_activity(None) is None
    # неизвестное — как есть (без бонусов, очередь не пустеет)
    assert _norm_activity("медитация") == "медитация"


def test_yandex_setting_aliases_and_seeds():
    assert norm_mood("active") == "energetic"
    assert norm_mood("fun") == "happy"
    assert _norm_characteristic("discover") == "unfamiliar"

    accepted, id_for_from, serialized = build_setting_seeds({
        "characteristic": "unfamiliar",
        "mood": "happy",
        "language": "ru",
    })
    assert accepted == [
        {"type": "settingDiversity", "tag": "unfamiliar", "value": "unfamiliar"},
        {"type": "settingMoodEnergy", "tag": "happy", "value": "happy"},
        {"type": "settingLanguage", "tag": "ru", "value": "ru"},
    ]
    assert id_for_from == (
        "user-onyourwave_settingDiversity:unfamiliar"
        "_settingMoodEnergy:happy_settingLanguage:ru"
    )
    assert serialized == [
        "settingDiversity:unfamiliar",
        "settingMoodEnergy:happy",
        "settingLanguage:ru",
    ]


def test_catalog_covers_presets():
    codes = {a["code"] for a in ACTIVITY_CATALOG}
    assert set(ACTIVITY_PRESETS) <= codes
    for a in ACTIVITY_CATALOG:
        assert a["label"].strip()
    assert {c["code"] for c in CHARACTERISTIC_CATALOG} == {"favorite", "unfamiliar", "popular"}
    assert {c["code"] for c in LANGUAGE_CATALOG} == {"ru", "foreign", "instrumental"}


def test_bridge_language_hints_tags_then_country():
    db = SessionLocal()
    try:
        srv = db.query(MediaServer).first()
        if srv is None:
            srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                              url="http://x", enabled=True)
            db.add(srv)
            db.commit()
        artists = {
            " artist-ru ": ArtistMetadata(
                name_key="artist-ru", name="artist-ru", source="bridge",
                country="RU", tags=["russian", "pop"],
            ),
            "artist-kr": ArtistMetadata(
                name_key="artist-kr", name="artist-kr", source="bridge",
                country="KR", tags=["Korean", "k-pop"],
            ),
            "artist-conflict": ArtistMetadata(
                name_key="artist-conflict", name="artist-conflict", source="bridge",
                country="US", tags=["russian", "english"],
            ),
        }
        for key, row in artists.items():
            if db.get(ArtistMetadata, key) is None:
                db.add(row)
        tracks = {}
        for ext, aname in (("lhru", "artist-ru"), ("lhkr", "artist-kr"),
                           ("lhconf", "artist-conflict"), ("lhnone", "unknown")):
            row = db.query(Track).filter_by(external_id=ext).first()
            if row is None:
                row = Track(id=str(_uuid.uuid4()), server_id=srv.id,
                            external_id=ext, title=ext, artist_name=aname)
                db.add(row)
            tracks[ext] = row.id
        db.commit()

        hints = language_hint_map(db, list(tracks.values()))
        assert hints.get(str(tracks["lhru"])) == "ru"
        assert hints.get(str(tracks["lhkr"])) == "foreign"
        assert str(tracks["lhconf"]) not in hints
        assert str(tracks["lhnone"]) not in hints
    finally:
        db.close()


def test_options_endpoint_shape():
    from app.api.wave import wave_options
    from app.db.database import SessionLocal, init_db

    init_db()
    db = SessionLocal()
    try:
        r = wave_options(db=db)
        assert r["ok"] is True
        assert len(r["activities"]) == len(ACTIVITY_CATALOG)
        assert isinstance(r["moods"], list)
        # Аддитивные Rotor-поля не ломают старый контракт
        assert r["activities"][0]["value"] == r["activities"][0]["code"]
        assert r["activities"][0]["serializedSeed"].startswith("activity:")
        assert r["version"] is None
    finally:
        db.close()


def test_options_rotor_fields_and_current_value():
    from app.api.wave import wave_options
    from app.db.database import SessionLocal, init_db
    from app.db.models import MediaUser
    from app.services import wave_settings as _wset

    init_db()
    db = SessionLocal()
    try:
        srv = db.query(MediaServer).first()
        if srv is None:
            srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                              url="http://x", enabled=True)
            db.add(srv)
            db.commit()
        u = db.query(MediaUser).filter_by(username="waveopts_tester").first()
        if u is None:
            u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                          external_id="waveopts_tester", username="waveopts_tester")
            db.add(u)
            db.commit()
        uid = str(u.id)
        _wset.save_settings(db, uid, {"characteristic": "favorite", "mood": "calm"})

        r = wave_options(db=db, user_id=uid)
        assert r["ok"] is True
        assert r["version"] >= 2
        fav = next(x for x in r["characteristics"] if x["code"] == "favorite")
        assert fav["value"] == "favorite"
        assert fav["name"] == "Любимое"
        assert fav["serializedSeed"] == "settingDiversity:favorite"
        assert fav["currentValue"] is True
        assert fav["unspecified"] is False
        assert fav["restrictions2"] == {}
        ru = next(x for x in r["languages"] if x["code"] == "ru")
        assert ru["serializedSeed"] == "settingLanguage:ru"
        assert ru["currentValue"] is False
        _wset.reset_settings(db, uid)
    finally:
        db.close()
