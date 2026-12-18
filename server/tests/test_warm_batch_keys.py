"""Тёплые пачки: ключи спекуляции должны покрывать реальные refill-триггеры.

mobile: порог 1-5 (дефолт 2), чанк 5 -> refill при current = served[-3];
desktop: remainingAfterCurrent <= 5, пачка 20 -> current = served[-6].
Один ключ «последний трек» почти всегда промахивался — регрессия на это.
"""
from app.services import warm_batch as _wb


def test_speculate_keys_cover_client_thresholds():
    served5 = [{"track_id": f"t{i}"} for i in range(5)]
    keys = _wb._speculate_keys(served5)
    assert keys[0] == "t4"          # последний трек пачки
    assert "t2" in keys             # mobile: порог 2, чанк 5
    served20 = [{"track_id": f"t{i}"} for i in range(20)]
    keys20 = _wb._speculate_keys(served20)
    assert "t14" in keys20          # desktop: remaining <= 5, пачка 20
    assert len(keys20) == 6
    assert len(set(keys20)) == 6


def test_speculate_keys_short_batch():
    assert _wb._speculate_keys([{"track_id": "x"}]) == ["x"]
    assert _wb._speculate_keys([]) == []
    assert _wb._speculate_keys([{"track_id": ""}]) == []


def test_key_stability_and_sensitivity():
    k1 = _wb._key("u", "t", {"mood": "calm"}, 5)
    assert k1 == _wb._key("u", "t", {"mood": "calm"}, 5)
    assert k1 != _wb._key("u", "t", {"mood": "energetic"}, 5)
    assert k1 != _wb._key("u", "t2", {"mood": "calm"}, 5)
    assert k1 != _wb._key("u", "t", {"mood": "calm"}, 20)
    assert k1 != _wb._key("u2", "t", {"mood": "calm"}, 5)


def test_filter_for_request():
    warm = {"tracks": [{"track_id": x} for x in ("a", "b", "c", "d", "e")]}
    got = _wb.filter_for_request(warm, ["a"], ["b"], 5)
    assert [t["track_id"] for t in got] == ["c", "d", "e"]
    # осталось мало (2 < min(3, count)) -> промах, синхронный путь
    assert _wb.filter_for_request(warm, ["a", "b", "c"], [], 5) is None
    assert _wb.filter_for_request({"tracks": []}, [], [], 5) is None
    # count=1: достаточно одного трека
    got1 = _wb.filter_for_request(warm, ["a", "b", "c", "d"], [], 1)
    assert [t["track_id"] for t in got1] == ["e"]
