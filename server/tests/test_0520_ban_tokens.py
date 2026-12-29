"""0.5.20.1: симметричный матч банов — составной бан ловит своих артистов.

Регресс: в Brain у пользователя был бан «Elvis Presley/Johnny Cash/Jerry Lee
Lewis/Carl Perkins» (пришёл с mobile), а в волну/подборки попадали и
«Elvis Presley», и «Elvis Presley/Frank Sinatra» — потому что баны не
разбивались на токены, только имя трека.
"""
from app.services.artist_names import ban_token_set, is_banned, is_banned_either


def test_composite_ban_matches_solo_and_combo_artists():
    bans = {"Elvis Presley/Johnny Cash/Jerry Lee Lewis/Carl Perkins"}
    assert is_banned("Elvis Presley", bans) is True
    assert is_banned("Elvis Presley/Frank Sinatra", bans) is True
    assert is_banned("Elvis Presley and Frank Sinatra/Elvis Presley/Frank Sinatra", bans) is True
    assert is_banned("Johnny Cash", bans) is True
    assert is_banned("Frank Sinatra", bans) is False
    assert is_banned("BTS", bans) is False


def test_simple_ban_matches_composite_track_and_case():
    bans = {"bts", "  elvis presley "}
    assert is_banned("BTS", bans) is True
    assert is_banned("BTS feat. Halsey", bans) is True
    assert is_banned("Elvis Presley", bans) is True
    assert is_banned("Elvis Presley/Frank Sinatra", bans) is True
    assert is_banned("Elton John", bans) is False


def test_short_slash_tokens_do_not_overban():
    # «AC/DC» не должен банить абстрактного «DC» (токены короче 3 букв не берём)
    bans = {"AC/DC"}
    assert is_banned("AC/DC", bans) is True
    assert is_banned("DC", bans) is False
    assert "ac" not in ban_token_set(bans)


def test_is_banned_either_by_id_or_name():
    bans = {"BTS"}
    ids = {"artist-id-1"}
    assert is_banned_either("Some Artist", "artist-id-1", bans, ids) is True
    assert is_banned_either("BTS", None, bans, ids) is True
    assert is_banned_either("Other", "artist-id-2", bans, ids) is False
