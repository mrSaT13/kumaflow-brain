"""Мягкая деградация mood-фильтра: при нехватке прошедших треков
фильтр НЕ откатывается целиком.

Регресс: при `count=40` и частично завершённом sonic-анализе «Спокойное»
пропускало Rammstein/Citizen Soldier уже через 3-4 трека — потому что
`cand = _mood_backup` возвращал ВСЕ отсеянные треки обратно в пул.
"""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

from app.db.database import SessionLocal, init_db
from app.db.models import MediaServer, MediaUser, Track, TrackFeatures
from app.services import wave as _wave

_CALM_LABELS = ["спокойный", "мечтательный"]
_LOUD_LABELS = ["агрессивный", "энергичный"]


class _F:
    def __init__(self, energy, arousal, valence=0.5, dance=0.4):
        self.energy = energy
        self.arousal = arousal
        self.valence = valence
        self.danceability = dance


def _pool(**kwargs):
    defaults = dict(
        fm={}, gvecs={}, genre_moods={}, genre_auto={},
        want=set(_wave.MOOD_PRESETS["calm"]["moods"]),
        target=_wave.MOOD_TARGETS["calm"], start_target=None,
    )
    defaults.update(kwargs)
    return defaults


def test_top_up_keeps_passing_tracks_first():
    fm = {
        "mid": _F(0.45, 0.40),          # рядом с пилюлей
        "loud": _F(0.95, 0.90, 0.3),   # далеко + чужой жанр
        "unknown": None,               # нет анализа — ближе, чем громкий
    }
    out = _wave.top_up_mood_pool(
        ["a", "b"], ["a", "mid", "loud", "b", "unknown"], 5,
        **_pool(fm=fm, genre_moods={"loud": "rock", "mid": "ambient"}),
    )
    assert out[:2] == ["a", "b"], "прошедшие фильтр должны идти первыми"
    assert len(out) == 5
    assert out[2] == "mid", "добираем ближайший к пилюле трек"
    assert out[-1] == "loud", "громкий — только в хвосте добора"
    assert set(out) == {"a", "b", "mid", "loud", "unknown"}


def test_top_up_does_nothing_when_enough_passed():
    out = _wave.top_up_mood_pool(["a", "b", "c"], ["x", "y"], 3, **_pool())
    assert out == ["a", "b", "c"]


def test_top_up_never_exceeds_available_backup():
    out = _wave.top_up_mood_pool(["a"], ["b"], 10, **_pool())
    assert out == ["a", "b"]


# ---------------- интеграция ----------------

_N_CALM = 4
_N_LOUD = 12


def _seed():
    init_db()
    db = SessionLocal()
    srv = db.query(MediaServer).first()
    if srv is None:
        srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.commit()
    u = db.query(MediaUser).filter_by(username="mood_graceful_tester").first()
    if u is None:
        u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                      external_id="mood_graceful_tester",
                      username="mood_graceful_tester")
        db.add(u)
        db.commit()
    for kind, n, labels, energy, tempo, genre in (
        ("calm", _N_CALM, _CALM_LABELS, 0.22, 82.0, "ambient"),
        ("loud", _N_LOUD, _LOUD_LABELS, 0.93, 140.0, "rock"),
    ):
        for i in range(n):
            ext = f"mg_{kind}_{i}"
            t = db.query(Track).filter_by(external_id=ext).first()
            if t is None:
                t = Track(id=str(_uuid.uuid4()), server_id=srv.id,
                          external_id=ext, title=f"{kind} {i}",
                          artist_name=f"{kind} artist {i}", genre=genre)
                db.add(t)
                db.commit()
            if db.query(TrackFeatures).filter_by(track_id=t.id).first() is None:
                db.add(TrackFeatures(track_id=t.id, tempo_bpm=tempo,
                                     energy=energy, valence=0.5,
                                     danceability=0.5, arousal=energy,
                                     mood_labels=labels))
    db.commit()
    uid = u.id
    db.close()
    return uid


UID = _seed()


def test_wave_does_not_flood_back_with_loud_tracks():
    db = SessionLocal()
    try:
        r = _wave.wave_continue(db, UID, queue=[], count=10,
                                settings={"mood": "calm"})
        got = [t["track_id"] for t in r["tracks"]]
        assert got
        rows = {str(t.id): t.title for t in db.query(Track).all()}
        calm = {tid for tid, title in rows.items() if title.startswith("calm")}
        loud = {tid for tid, title in rows.items() if title.startswith("loud")}
        assert set(got) & calm, "спокойные треки должны остаться в выдаче"
        # Старый код вернул бы весь backup: громких было бы до 10 штук.
        assert len(set(got) & loud) <= 10 - _N_CALM, "полный откат фильтра"
        got_loud = [i for i, tid in enumerate(got) if tid in loud]
        got_calm = [i for i, tid in enumerate(got) if tid in calm]
        if got_loud and got_calm:
            assert max(got_calm) < min(got_loud), "добор должен быть в хвосте"
    finally:
        db.close()
