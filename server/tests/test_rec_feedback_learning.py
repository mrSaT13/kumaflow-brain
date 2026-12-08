"""Обучение на фидбеке: настройки, причины и компоненты скора → исходы."""
import uuid as _uuid

from app.db import models
from app.db.database import SessionLocal
from app.services import rec_feedback as _rfb


def _setup(db):
    srv = db.query(models.MediaServer).first()
    if srv is None:
        srv = models.MediaServer(type="navidrome", name="t", url="http://x")
        db.add(srv)
        db.flush()
    u = models.MediaUser(server_id=srv.id, external_id="learn-u",
                         username="learn-u")
    db.add(u)
    db.flush()
    tracks = []
    for i in range(6):
        t = models.Track(id=str(_uuid.uuid4()), server_id=srv.id,
                         external_id=f"learn-t{i}", title=f"T{i}")
        db.add(t)
        tracks.append(t)
    db.flush()
    return str(u.id), [str(t.id) for t in tracks]


def test_summary_learns_from_settings_reasons_and_components():
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        rows = [
            # хорошие: дослушаны/лайкнуты, высокий audio, низкий skip
            {"track_id": tids[0], "score_raw": 0.9, "reason": "Под настроение: Спокойное",
             "reason_code": "mood_match", "comp": {"audio": 0.9, "skip": 0.0},
             "settings_snapshot": {"mood": "calm", "language": "ru"}},
            {"track_id": tids[1], "score_raw": 0.8, "reason": "Под настроение: Спокойное",
             "reason_code": "mood_match", "comp": {"audio": 0.8, "skip": 0.1},
             "settings_snapshot": {"mood": "calm", "language": "ru"}},
            {"track_id": tids[2], "score_raw": 0.7, "reason": "Под настроение: Спокойное",
             "reason_code": "mood_match", "comp": {"audio": 0.85, "skip": 0.0},
             "settings_snapshot": {"mood": "calm", "language": "ru"}},
            # плохие: ранние скипы, низкий audio, высокий skip + добор
            {"track_id": tids[3], "score_raw": 0.2, "reason": "New discovery",
             "reason_code": "novelty", "comp": {"audio": 0.1, "skip": 0.9, "fallback": 1.0},
             "settings_snapshot": {"mood": "energetic", "language": "foreign"}},
            {"track_id": tids[4], "score_raw": 0.1, "reason": "New discovery",
             "reason_code": "novelty", "comp": {"audio": 0.2, "skip": 0.8, "fallback": 1.0},
             "settings_snapshot": {"mood": "energetic", "language": "foreign"}},
            {"track_id": tids[5], "score_raw": 0.0, "reason": "New discovery",
             "reason_code": "novelty", "comp": {"audio": 0.15, "skip": 0.7, "fallback": 1.0},
             "settings_snapshot": {"mood": "energetic", "language": "foreign"}},
        ]
        assert _rfb.mark_served(db, uid, rows, source="wave") == 6
        assert _rfb.mark_outcome(db, uid, tids[0], "complete")
        assert _rfb.mark_outcome(db, uid, tids[1], "like")
        assert _rfb.mark_outcome(db, uid, tids[2], "complete")
        assert _rfb.mark_outcome(db, uid, tids[3], "skip", position_sec=3)
        assert _rfb.mark_outcome(db, uid, tids[4], "skip", position_sec=5)
        assert _rfb.mark_outcome(db, uid, tids[5], "skip", position_sec=8)

        s = _rfb.summary(db, user_id=uid, days=1, source="wave")
        assert s["served"] == 6
        assert s["decided"] == 6

        # Настройки: спокойная волна дослушивалась, энергичная скипалась.
        moods = {g["key"]: g for g in s["by_setting"]["mood"]}
        assert moods["calm"]["served"] == 3
        assert moods["calm"]["early_skip_rate"] == 0.0
        assert moods["calm"]["completion_rate"] == 66.7
        assert moods["calm"]["like_rate"] == 33.3
        assert moods["energetic"]["early_skip_rate"] == 100.0
        langs = {g["key"]: g for g in s["by_setting"]["language"]}
        assert langs["ru"]["served"] == 3
        assert langs["foreign"]["early_skip_rate"] == 100.0

        # Причины в машинном виде.
        codes = {g["key"]: g for g in s["by_reason_code"]}
        assert codes["mood_match"]["served"] == 3
        assert codes["novelty"]["served"] == 3

        # Компоненты: audio выше у хороших, skip выше у плохих.
        comps = {c["component"]: c for c in s["by_component"]}
        assert comps["audio"]["lift"] > 0
        assert comps["skip"]["lift"] < 0

        # Добор из отсеянного отделён от обычной выдачи.
        fb = {g["key"]: g for g in s["by_fallback"]}
        assert fb["fallback_topup"]["served"] == 3
        assert fb["regular"]["served"] == 3
        assert fb["fallback_topup"]["early_skip_rate"] == 100.0
    finally:
        db.close()


def test_reason_code_for_maps_human_reasons():
    from app.services.wave import reason_code_for

    assert reason_code_for("Под настроение: Спокойное") == "mood_match"
    assert reason_code_for("Loved by friends") == "collab"
    assert reason_code_for("Similar to what you love") == "audio_similar"
    assert reason_code_for("Похоже на ваш лайк: Eminem") == "liked_anchor"
    assert reason_code_for("New discovery") == "novelty"
    assert reason_code_for("By Eminem") == "artist"
    assert reason_code_for("Rock you enjoy") == "genre"
    assert reason_code_for(None) == "explore"
