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


def test_group_stats_noise_fallback_no_signal_and_new_pairs():
    """Малые выборки, fallback и no_signal подсвечиваются, а пары аддитивны."""
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(outcome=None, score_breakdown=None) for _ in range(6)
    ] + [
        SimpleNamespace(outcome="completed", score_breakdown={"fallback": 1.0})
        for _ in range(3)
    ] + [
        SimpleNamespace(outcome="early_skip", score_breakdown={})
        for _ in range(3)
    ]
    b = _rfb._group_stats(rows, lambda _r: "x")["x"]
    assert b["served"] == 12
    assert b["no_signal"] == 6
    assert b["decided"] == 6
    assert b["fallback_share"] == 50.0
    assert "low_decided" in b["noise_warnings"]
    assert "high_no_signal" in b["noise_warnings"]
    assert "fallback_topup" in b["noise_warnings"]
    assert b["reliable"] is False

    activity_pairs = _rfb.COMPARE_PAIRS["activity"]
    assert ("work", "commute") in activity_pairs
    assert ("work", "study") in activity_pairs
    assert ("work", "rest") in activity_pairs
    mood_pairs = _rfb.COMPARE_PAIRS["mood"]
    assert ("calm", "relaxed") in mood_pairs
    assert ("calm", "dreamy") in mood_pairs


def test_mark_outcome_preserves_serve_time_settings_snapshot():
    """event-time pills не затирают снимок пилюль при выдаче; пустой можно заполнить."""
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        original = {"mood": "calm", "characteristic": "favorite", "language": "ru"}
        assert _rfb.mark_served(
            db, uid, [{"track_id": tids[0], "score": 0.9}],
            source="wave", settings_snapshot=original,
        ) == 1
        assert _rfb.mark_outcome(
            db, uid, tids[0], "skip", listened_seconds=1,
            settings_snapshot={"mood": "energetic", "characteristic": "unfamiliar"},
        ) is True
        row = db.query(models.RecommendationFeedback).filter_by(
            user_id=uid, track_id=tids[0]).one()
        assert row.settings_snapshot == original

        assert _rfb.mark_served(
            db, uid, [{"track_id": tids[1], "score": 0.8}],
            source="wave", settings_snapshot={},
        ) == 1
        # Нужно создать отдельную открытую строку без перезаписи первой.
        assert _rfb.mark_outcome(
            db, uid, tids[1], "skip", listened_seconds=1,
            settings_snapshot={"mood": "calm"},
        ) is True
        row2 = db.query(models.RecommendationFeedback).filter_by(
            user_id=uid, track_id=tids[1]).one()
        assert row2.settings_snapshot == {"mood": "calm"}
    finally:
        db.close()


def test_compare_settings_reports_cohorts_and_pair_deltas():
    """Измеритель для A/B: когорты, парные дельты и порог минимальных показов."""
    from types import SimpleNamespace

    def _row(outcome, value, *, listened, fallback=False):
        return SimpleNamespace(
            outcome=outcome,
            listened_seconds=listened,
            position_sec=None,
            settings_snapshot={"characteristic": value},
            score_breakdown={"fallback": 1.0, "novelty": 0.6} if fallback else {"novelty": 0.2},
        )

    rows: list = []
    # favorite: 2 early skip / 8 completed / 2 liked из 12 решённых
    rows += [_row("early_skip", "favorite", listened=3)] * 2
    rows += [_row("completed", "favorite", listened=180)] * 8
    rows += [_row("like", "favorite", listened=200)] * 2
    # unfamiliar: 6 early skip / 4 completed / 2 liked, часть — добор
    rows += [_row("early_skip", "unfamiliar", listened=4, fallback=True)] * 6
    rows += [_row("completed", "unfamiliar", listened=150)] * 4
    rows += [_row("like", "unfamiliar", listened=160)] * 2
    # тройка показов в другой когорте — в сравнение не попадает
    rows += [_row("completed", "popular", listened=120)] * 3

    c = _rfb._compare_settings(rows)
    vals = {v["value"]: v for v in c["by_value"]["characteristic"]}
    assert set(vals) == {"favorite", "unfamiliar"}
    assert vals["favorite"]["early_skip_rate"] == 16.7
    assert vals["favorite"]["completion_rate"] == 66.7
    assert vals["unfamiliar"]["early_skip_rate"] == 50.0
    assert vals["unfamiliar"]["fallback_share"] == 50.0
    assert vals["favorite"]["avg_listened_sec"] > 100
    # 12 исходов достаточно для показа, но мало для «надёжного» вывода (< 30).
    assert all(v["reliable"] is False for v in vals.values())

    pair = next(p for p in c["pairs"] if p["a"] == "favorite" and p["b"] == "unfamiliar")
    assert pair["early_skip_delta"] == 33.3   # unfamiliar скипается чаще
    assert pair["completion_delta"] == -33.4
    assert pair["decided_a"] == 12 and pair["decided_b"] == 12
    assert "popular" not in c["by_value"] or all(
        p["b"] != "popular" for p in c["pairs"])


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
