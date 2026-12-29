"""0.5.20: авто-эксперимент adaptive-сидов (shadow/active/force/kill-switch/алерт)
и «Почему этот трек» (человеческие причины выбора)."""
from app.db.database import SessionLocal
from app.db.models import AppSetting
from app.services import wave_experiment as wexp
from app.services.wave_why import explain_reasons


def _fresh():
    db = SessionLocal()
    row = db.get(AppSetting, wexp.KEY)
    if row is not None:
        db.delete(row)
        db.commit()
    return db


def test_choose_precedence_off_manual_override_force():
    db = _fresh()
    try:
        c = wexp.choose(db, "u1", "sess-1")
        assert c["adaptive_on"] is False and c["variant"] == 0 and c["source"] == "off"
        # ручной seed_session_adaptive=1 главнее auto
        c = wexp.choose(db, "u1", "sess-1", manual=True)
        assert c["adaptive_on"] is True and c["variant"] == 1 and c["source"] == "manual"
        # явный per-request override главнее ручного
        c = wexp.choose(db, "u1", "sess-1", override=False, manual=True)
        assert c["adaptive_on"] is False and c["source"] == "override"
        # force=0 гасит даже manual? нет: manual проверяется раньше force (ручной тумблер)
        wexp.set_config(db, {"mode": "off", "force": 0})
        c_f0 = wexp.choose(db, "u1", "s")
        assert c_f0["adaptive_on"] is False and c_f0.get("source") == "force"
        manual_c = wexp.choose(db, "u1", "s", manual=True)
        assert manual_c["adaptive_on"] is True  # ручной тумблер всегда главнее auto/force
        wexp.set_config(db, {"force": 1})
        c = wexp.choose(db, "u1", "s")
        assert c["adaptive_on"] is True and c["source"] == "force"
        # kill-switch: mode=off + force=null → снова legacy
        wexp.set_config(db, {"mode": "off", "force": None})
        assert wexp.choose(db, "u1", "s")["adaptive_on"] is False
    finally:
        db.close()


def test_shadow_records_variant_but_never_enables_adaptive():
    db = _fresh()
    try:
        wexp.set_config(db, {"mode": "shadow"})
        seen = set()
        for i in range(40):
            c = wexp.choose(db, "u1", f"sess-{i}")
            assert c["adaptive_on"] is False  # shadow: выдача всегда legacy
            assert c["mode"] == "shadow" and c["source"] == "shadow"
            seen.add(c["variant"])
            # детерминировано для той же сессии
            assert wexp.choose(db, "u1", f"sess-{i}")["variant"] == c["variant"]
        assert seen == {0, 1}  # сплит реально делит сессии
    finally:
        db.close()


def test_active_winner_and_split_and_p():
    db = _fresh()
    try:
        wexp.set_config(db, {"mode": "active"})
        vals = [wexp.choose(db, "u1", f"s{i}") for i in range(40)]
        assert all(v["adaptive_on"] == bool(v["variant"]) for v in vals)
        assert {v["variant"] for v in vals} == {0, 1}
        wexp.set_config(db, {"winner": 1})
        assert all(wexp.choose(db, "u1", f"s{i}")["adaptive_on"] for i in range(10))
        wexp.set_config(db, {"winner": 0})
        assert not any(wexp.choose(db, "u1", f"s{i}")["adaptive_on"] for i in range(10))
        wexp.set_config(db, {"winner": None, "p": 1.0})
        assert wexp.choose(db, "u1", "x")["adaptive_on"] is True
        wexp.set_config(db, {"p": 0.0})
        assert wexp.choose(db, "u1", "x")["adaptive_on"] is False
    finally:
        db.close()


def _arms_metrics(ndcg1, auc1, ndcg0, auc0, b1=20, b0=20):
    return {
        "arms": {
            "1": {"batches_with_positives": b1, "ndcg_at_10": ndcg1, "early_skip_auc": auc1},
            "0": {"batches_with_positives": b0, "ndcg_at_10": ndcg0, "early_skip_auc": auc0},
        }
    }


def test_auto_tick_shadow_to_active_on_clear_winner(monkeypatch):
    db = _fresh()
    try:
        wexp.set_config(db, {"mode": "shadow"})
        # мало данных — не переключаем
        monkeypatch.setattr(wexp, "collect_split",
                            lambda db, days=14, limit=50000: _arms_metrics(0.9, 0.9, 0.5, 0.5, b1=3, b0=3))
        res = wexp.auto_tick(db, force=True)
        assert res["action"] == "none"
        assert wexp.get_config(db)["mode"] == "shadow"
        # достаточно данных, adaptive явно лучше → auto promote
        monkeypatch.setattr(wexp, "collect_split",
                            lambda db, days=14, limit=50000: _arms_metrics(0.62, 0.72, 0.55, 0.60))
        res = wexp.auto_tick(db, force=True)
        assert res["action"] == "promote" and res["winner"] == 1
        cfg = wexp.get_config(db)
        assert cfg["mode"] == "active" and cfg["winner"] == 1
        assert cfg["last_eval"] and cfg["last_decision"]["action"] == "promote"
    finally:
        db.close()


def test_auto_tick_degrades_pauses_and_notifies(monkeypatch):
    db = _fresh()
    notes = []
    try:
        wexp.set_config(db, {"mode": "active", "winner": 1})
        cfg = wexp.get_config(db)
        cfg["winner_auc"] = 0.80
        wexp._save(db, cfg)
        monkeypatch.setattr(wexp, "collect_split",
                            lambda db, days=14, limit=50000: _arms_metrics(0.50, 0.55, 0.55, 0.62))
        import app.services.notify as notify_mod
        monkeypatch.setattr(notify_mod, "notify",
                            lambda *a, **k: notes.append((a, k)))
        res = wexp.auto_tick(db, force=True)
        assert res["action"] == "degrade_pause"
        cfg2 = wexp.get_config(db)
        assert cfg2["mode"] == "shadow" and cfg2["winner"] is None
        assert notes and "приостановлен" in str(notes[0])
    finally:
        db.close()


def test_explain_reasons_human_text():
    track = {
        "track_id": "t1", "title": "Song", "artist_name": "MrClaps", "genre": "electronic",
        "channel": "clap_knn", "top_channels": ["clap_knn", "cooccur_user"],
        "mood_code": "calm", "mood": "calm",
        "comp": {"anchor": 0.4, "clap": 0.12, "artist": 0.05, "genre": 0.08,
                 "mood_fit": 0.1, "assoc": 0.04, "novelty": 0.03},
    }
    rs = explain_reasons(track, {"mood": "calm"}, limit=3)
    assert 1 <= len(rs) <= 3
    texts = " | ".join(r["text"] for r in rs)
    assert "якорь" in texts
    assert "похоже" in texts
    assert "MrClaps" in texts
    assert all(set(r) == {"code", "text"} for r in rs)
    # пустой комп — всё равно одна понятная причина, не пусто
    rs2 = explain_reasons({"track_id": "x"}, None)
    assert len(rs2) == 1 and rs2[0]["text"]
    # лимит соблюдается
    assert len(explain_reasons(track, {"mood": "calm"}, limit=1)) == 1


def test_feedback_fields_for_snapshot():
    f = wexp.feedback_fields({"adaptive_on": True, "variant": 1, "source": "shadow"})
    assert f == {"_adaptive": 1, "_adaptive_variant": 1, "_experiment": "shadow"}
    assert wexp.feedback_fields(None)["_adaptive"] == 0
