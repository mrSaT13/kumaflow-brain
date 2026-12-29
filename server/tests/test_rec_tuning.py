"""Контракт rec_tuning: дефолты = константы кода, per-user overlay,
валидация. Без сети, sqlite.

Главное свойство безопасности: пустая/битая БД -> поведение 1в1 как раньше
(дефолты), скоринг никогда не падает из-за настроек.
"""
import os

os.environ["REDIS_HOST"] = "localhost"

import uuid as _uuid

from app.db.database import SessionLocal, init_db
from app.db.models import AppSetting, MediaServer, MediaUser
from app.services import rec_tuning as _rt
from app.services import wave as _wave


def _seed():
    init_db()
    db = SessionLocal()
    srv = db.query(MediaServer).first()
    if srv is None:
        srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.commit()
    u = db.query(MediaUser).filter_by(username="tuning_tester").first()
    if u is None:
        u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                      external_id="tuning_tester", username="tuning_tester")
        db.add(u)
        db.commit()
    uid = u.id
    db.close()
    return uid


UID = _seed()


def _db():
    return SessionLocal()


def _wipe():
    db = _db()
    try:
        db.query(AppSetting).filter(
            AppSetting.key.in_([_rt.KEY, _rt._user_key(UID)])).delete(
            synchronize_session=False)
        db.commit()
    finally:
        db.close()
    _rt.invalidate_cache(None)


def test_defaults_match_code_constants():
    _wipe()
    db = _db()
    try:
        assert _rt.get_all(db) == _rt.DEFAULTS
        assert _rt.get_all(db, UID) == _rt.DEFAULTS
        # 0.5.16: при включённой коллаборации пресеты совпадают с DEFAULTS 1в1
        # (сумма уже 1, нормировка ничего не меняет).
        assert _wave._weights(0, collab_on=True) == _rt.DEFAULTS["character"]["weights_cold"]
        assert _wave._weights(1000, collab_on=True) == _rt.DEFAULTS["character"]["weights_warm"]
    finally:
        db.close()


def test_weights_collab_opt_in_normalization():
    """0.5.16: по умолчанию коллаборация ВЫКЛ -> её вес выкинут, остальные
    перенормированы в сумму 1. Включена -> вес зажат в коридор [min, max]."""
    cold = _rt.DEFAULTS["character"]["weights_cold"]
    warm = _rt.DEFAULTS["character"]["weights_warm"]
    off = _wave._weights(0)
    assert "collab" not in off
    assert abs(sum(off.values()) - 1.0) < 1e-6
    # пропорции сохранены: genre/audio = 0.30/0.20
    assert abs(off["genre"] / off["audio"] - cold["genre"] / cold["audio"]) < 1e-6
    off_warm = _wave._weights(1000)
    assert "collab" not in off_warm
    assert abs(sum(off_warm.values()) - 1.0) < 1e-6
    # включена -> collab есть и в коридоре 0.10..0.25, сумма 1
    on = _wave._weights(1000, collab_on=True)
    assert 0.10 - 1e-9 <= on["collab"] <= 0.25 + 1e-9
    assert abs(sum(on.values()) - 1.0) < 1e-6
    # кастомный вес вне коридора зажимается (max_weight=0.25, cold 0.25 ok)
    tun = {"collab": {"enabled": True, "min_weight": 0.10, "max_weight": 0.15},
           "character": {"weights_warm": dict(warm, collab=0.45)}}
    clamped = _wave._weights(1000, tun, collab_on=True)
    assert abs(clamped["collab"] - 0.15) < 1e-6
    assert abs(sum(clamped.values()) - 1.0) < 1e-6


def test_collab_group_defaults_and_coercion():
    """0.5.16: группа collab существует, по умолчанию выключена, bool из
    строки 'false' не превращается в True."""
    assert "collab" in _rt.GROUPS
    d = _rt.DEFAULTS["collab"]
    assert d["enabled"] is False
    assert d["min_users"] == 3
    assert d["min_weight"] <= d["max_weight"]
    _wipe()
    db = _db()
    try:
        eff = _rt.set_flags({"collab": {"enabled": "true", "min_users": 4,
                                        "min_weight": 0.12, "max_weight": 0.30}}, db, UID)
        assert eff["collab"]["enabled"] is True
        assert eff["collab"]["min_users"] == 4
        assert eff["collab"]["min_weight"] == 0.12
        assert eff["collab"]["max_weight"] == 0.30
        eff2 = _rt.set_flags({"collab": {"enabled": "false"}}, db, UID)
        assert eff2["collab"]["enabled"] is False
        # вне коридора clamp
        eff3 = _rt.set_flags({"collab": {"min_users": 1, "max_weight": 0.9}}, db, UID)
        assert eff3["collab"]["min_users"] >= 2
        assert eff3["collab"]["max_weight"] <= 0.5
    finally:
        db.close()
        _wipe()


def test_global_and_per_user_overlay():
    _wipe()
    db = _db()
    try:
        _rt.set_flags({"character": {"jitter": 0.5}}, db)
        assert _rt.get_all(db, UID)["character"]["jitter"] == 0.5
        eff = _rt.set_flags({"character": {"jitter": 0.01}}, db, UID)
        assert eff["character"]["jitter"] == 0.01
        # глобал не тронут, чужие не тронуты
        assert _rt.get_all(db)["character"]["jitter"] == 0.5
        assert _rt.get_all(db, "someone-else")["character"]["jitter"] == 0.5
        # auto из оверлея не берётся
        _rt.set_flags({"auto": {"repeats": True}}, db, UID)
        assert _rt.get_all(db, UID)["auto"]["repeats"] is False
        _rt.set_flags({"auto": {"repeats": True}}, db)
        assert _rt.get_all(db, UID)["auto"]["repeats"] is True
    finally:
        db.close()
        _wipe()


def test_garbage_is_dropped_and_clamped():
    _wipe()
    db = _db()
    try:
        eff = _rt.set_flags({"character": {"jitter": 99, "nope": 1},
                             "bogus": {}}, db, UID)
        assert eff["character"]["jitter"] == 1.0
        assert "nope" not in eff["character"] and "bogus" not in eff
    finally:
        db.close()
        _wipe()


def test_wave_diversity_caps_are_saveable():
    """Ручки капов из UI должны реально сохраняться (иначе _clean_patch их молча
    выкидывает, и поле в настройках «не запоминается»)."""
    _wipe()
    db = _db()
    try:
        eff = _rt.set_flags({"character": {
            "wave_artist_cap": 1, "wave_genre_cap": 3,
            "wave_mood_cap": 2, "wave_cross_batch_cap": 0,
        }}, db, UID)
        ch = eff["character"]
        assert ch["wave_artist_cap"] == 1
        assert ch["wave_genre_cap"] == 3
        assert ch["wave_mood_cap"] == 2
        assert ch["wave_cross_batch_cap"] == 0
        # за границей диапазона — кламп, а не мусор в БД
        eff = _rt.set_flags({"character": {"wave_artist_cap": 999}}, db, UID)
        assert eff["character"]["wave_artist_cap"] == 20
    finally:
        db.close()
        _wipe()


def test_drift_honors_per_user_counts():
    _wipe()
    evs = [{"track_id": "nope-1", "action": "skip", "position_sec": 5},
           {"track_id": "nope-2", "action": "skip", "position_sec": 5}]
    db = _db()
    try:
        assert _wave.session_drift(db, evs, UID)["severity"] is None
        _rt.set_flags({"skips": {"drift_counts": [2, 3, 4]}}, db, UID)
        d = _wave.session_drift(db, evs, UID)
        assert d["severity"] == "mild" and d["consecutive_skips"] == 2
        # у остальных — по-прежнему тихо
        assert _wave.session_drift(db, evs, "someone-else")["severity"] is None
    finally:
        db.close()
        _wipe()


def test_reads_are_cached_and_write_invalidates(monkeypatch):
    """Кэш тюнинга живёт: два чтения подряд — одно в БД.

    Тюнинг читается на каждый запрос волны; без кэша это было два чтения
    AppSetting на запрос. Запись кэш сбрасывает — правка видна сразу.
    """
    _wipe()
    db = _db()
    calls = {"n": 0}
    real_read = _rt._read_row

    def counting_read(db_, key):
        calls["n"] += 1
        return real_read(db_, key)

    monkeypatch.setattr(_rt, "_read_row", counting_read)
    try:
        _rt.get_all(db, UID)
        first = calls["n"]
        assert first >= 1
        _rt.get_all(db, UID)
        assert calls["n"] == first, "повторное чтение должно взять кэш"
        # запись сбрасывает кэш — новое значение видно сразу
        _rt.set_flags({"character": {"jitter": 0.42}}, db, UID)
        assert _rt.get_all(db, UID)["character"]["jitter"] == 0.42
    finally:
        db.close()
        _wipe()


def test_artist_cap_and_adaptive_caps():
    _wipe()
    db = _db()
    try:
        from app.services import playlist_ai as _pai

        assert _pai._tuning_cap(db, UID) == 2
        _rt.set_flags({"repeats": {"artist_cap": 1}}, db, UID)
        assert _pai._tuning_cap(db, UID) == 1
        assert _pai._tuning_cap(db, "someone-else") == 2

        tun = {"playlists": {"adaptive_strong": 2, "adaptive_moderate": 3,
                             "adaptive_mild": 4, "adaptive_morphing": 4,
                             "adaptive_floor": 2}}
        n, _ = _wave.adaptive_count(20, {"severity": "strong"}, False, tun)
        assert n == 2
        n, _ = _wave.adaptive_count(20, {"severity": None}, False, tun)
        assert n == 20
        n, _ = _wave.adaptive_count(20, {"severity": "strong"}, False, {})
        assert n == 4
    finally:
        db.close()
        _wipe()
