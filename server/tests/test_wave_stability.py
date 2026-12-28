"""0.5.11: single-flight лок на пользователя и кэш профиля вкуса."""
from app.api import wave as _api_wave
from app.services import taste as _taste


def test_user_wave_lock_single_flight_inprocess():
    uid = "lock-test-user-0-5-11"
    with _api_wave._USER_WAVE_LOCKS_GUARD:
        _api_wave._USER_WAVE_LOCKS.discard(uid)
        _api_wave._USER_WAVE_LOCKS.discard(uid + "-other")
    l1 = _api_wave._acquire_user_wave_lock(uid)
    assert l1 and l1.startswith("mem:")  # в тестах Redis не поднят -> in-process set
    # параллельный дубль того же пользователя получает отказ (HTTP 429 в endpoint)
    assert _api_wave._acquire_user_wave_lock(uid) is None
    # другой пользователь не блокируется
    l_other = _api_wave._acquire_user_wave_lock(uid + "-other")
    assert l_other
    _api_wave._release_user_wave_lock(uid + "-other", l_other)
    # после завершения первого запроса лок снимается и следующий проходит
    _api_wave._release_user_wave_lock(uid, l1)
    l2 = _api_wave._acquire_user_wave_lock(uid)
    assert l2
    # повторное снятие не ломает состояние
    _api_wave._release_user_wave_lock(uid, l2)
    _api_wave._release_user_wave_lock(uid, l2)
    l3 = _api_wave._acquire_user_wave_lock(uid)
    assert l3
    _api_wave._release_user_wave_lock(uid, l3)


def test_profile_cache_roundtrip_and_invalidate():
    uid = "profile-cache-test-user"
    _taste.invalidate_profile_cache(uid)
    assert _taste._profile_cache_get(uid) is None
    full = {"ok": True, "user_id": uid,
            "top_tracks": [{"track_id": "t1", "score": 1.0}],
            "preferredGenres": {"rock": 2.0}}
    _taste._profile_cache_put(uid, full)
    got = _taste._profile_cache_get(uid)
    assert got and got["top_tracks"][0]["track_id"] == "t1"
    # мутация возвращённого объекта не портит кэш (каждый раз новый dict из JSON)
    got["top_tracks"][0]["track_id"] = "HACK"
    assert _taste._profile_cache_get(uid)["top_tracks"][0]["track_id"] == "t1"
    _taste.invalidate_profile_cache(uid)
    assert _taste._profile_cache_get(uid) is None


def test_profile_cache_skips_not_ok():
    uid = "profile-cache-test-bad"
    _taste.invalidate_profile_cache(uid)
    _taste._profile_cache_put(uid, {"ok": False, "error": "not found"})
    assert _taste._profile_cache_get(uid) is None
