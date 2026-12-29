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


# --- 30.12: починка банов, сохранённых под сырыми Navidrome-ID ---

class _P:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _seed_ban_fixture():
    import uuid as _uuid

    from app.db.database import SessionLocal
    from app.db.models import MediaServer, MediaUser, Track

    db = SessionLocal()
    tag = _uuid.uuid4().hex[:8]
    srv = MediaServer(id=str(_uuid.uuid4()), type="navidrome",
                      name=f"banid-tok-{tag}", url="http://x", enabled=True)
    db.add(srv)
    db.flush()
    u = MediaUser(id=str(_uuid.uuid4()), server_id=srv.id,
                  external_id=f"banid_tester_{tag}",
                  username=f"banid_tester_{tag}")
    db.add(u)
    db.flush()
    return db, srv, u


def _add_track(db, srv, ext, title, artist, artist_ext):
    import uuid as _uuid

    from app.db.models import Track

    t = Track(id=str(_uuid.uuid4()), server_id=srv.id, external_id=ext,
              title=title, artist_name=artist, artist_external_id=artist_ext)
    db.add(t)
    db.flush()
    return t


def test_backfill_renames_id_named_ban_to_real_artist_name():
    from app.db.models import ArtistBan
    from app.services.artist_names import backfill_ban_ids, load_bans, looks_like_artist_id

    db, srv, u = _seed_ban_fixture()
    try:
        aid = "4akeOgAWAeP71D6zC1WaQm"
        uid = str(u.id)
        _add_track(db, srv, f"t1-{uid}", "Love Me Tender", "Elvis Presley", aid)
        _add_track(db, srv, f"t2-{uid}", "Hound Dog", "Elvis Presley", aid)
        _add_track(db, srv, f"t3-{uid}", "Witchcraft", "Elvis Presley/Frank Sinatra", aid)
        db.add(ArtistBan(user_id=uid, artist_name=aid, artist_external_id=aid,
                         reason="mobile"))
        db.flush()
        assert looks_like_artist_id(aid) is True
        assert looks_like_artist_id("Elvis Presley") is False

        n = backfill_ban_ids(db, uid)
        assert n >= 1
        names, ids = load_bans(db, uid)
        assert "Elvis Presley" in names
        assert aid not in names
        assert aid in ids
        # бан ловит и сольный, и составной трек
        assert is_banned_either("Elvis Presley/Frank Sinatra", aid, names, ids)
        assert is_banned("Frank Sinatra", names) is False
    finally:
        db.rollback()
        db.close()


def test_backfill_drops_id_duplicate_when_named_ban_exists():
    from app.db.models import ArtistBan
    from app.services.artist_names import backfill_ban_ids, load_bans

    db, srv, u = _seed_ban_fixture()
    try:
        aid = "2IUiHjcm16wKjW2eOrf4y7"
        uid = str(u.id)
        _add_track(db, srv, f"b1-{uid}", "Help!", "The Beatles", aid)
        db.add(ArtistBan(user_id=uid, artist_name="The Beatles", reason="manual"))
        db.add(ArtistBan(user_id=uid, artist_name=aid,
                         artist_external_id=aid, reason="mobile"))
        db.flush()
        backfill_ban_ids(db, uid)
        rows = db.query(ArtistBan).filter_by(user_id=uid).all()
        row_names = sorted(r.artist_name for r in rows)
        assert row_names == ["The Beatles"]
        names, ids = load_bans(db, uid)
        assert names == {"The Beatles"}
        # именной строке ID тоже подтянулся
        assert aid in ids
    finally:
        db.rollback()
        db.close()


def test_backfill_drops_id_duplicate_by_external_id_without_track_map():
    """ID-дубль без карты треков: именной бан уже есть с тем же external_id."""
    from app.db.models import ArtistBan
    from app.services.artist_names import backfill_ban_ids, load_bans

    db, srv, u = _seed_ban_fixture()
    try:
        aid = "2xFJooLgqy2aDMjHrsm0Gw"
        uid = str(u.id)
        # Трека с таким artist_external_id нет — карта треков пустая.
        db.add(ArtistBan(user_id=uid, artist_name="Tony Bennett", reason="manual",
                         artist_external_id=aid))
        db.add(ArtistBan(user_id=uid, artist_name=aid,
                         artist_external_id=aid, reason="mobile"))
        db.flush()
        n = backfill_ban_ids(db, uid)
        assert n >= 1
        rows = db.query(ArtistBan).filter_by(user_id=uid).all()
        assert sorted(r.artist_name for r in rows) == ["Tony Bennett"]
        names, ids = load_bans(db, uid)
        assert names == {"Tony Bennett"} and ids == {aid}
    finally:
        db.rollback()
        db.close()


def test_ban_endpoint_resolves_raw_id_name_to_artist_name():
    from app.api.users import ban_artist
    from app.db.models import ArtistBan

    db, srv, u = _seed_ban_fixture()
    try:
        aid = "5MmGtYaAOtF6Jquuby3nzU"
        uid = str(u.id)
        _add_track(db, srv, f"e1-{uid}", "Jailhouse Rock", "Elvis Presley", aid)
        res = ban_artist(uid, _P(artist_name=aid, artist_id=aid), db=db)
        assert res["ok"] is True
        assert res["artist_name"] == "Elvis Presley"
        row = db.query(ArtistBan).filter_by(
            user_id=uid, artist_name="Elvis Presley").first()
        assert row is not None and str(row.artist_external_id) == aid
    finally:
        db.rollback()
        db.close()
