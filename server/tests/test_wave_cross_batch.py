"""Кап артиста должен действовать между дозаправками волны."""
from app.db.database import SessionLocal
from app.db.models import MediaServer, Track
from app.services.wave import recent_artist_counts, select_diverse


def _ranked() -> list[dict]:
    rows = []
    i = 0
    for artist in ("Artist A", "Artist B", "Artist C", "Artist D"):
        for _ in range(4):
            rows.append({"track_id": f"t{i}", "artist_name": artist,
                         "genre": "rock", "score": 1.0 - i * 0.01})
            i += 1
    return rows


def test_artist_cap_inside_one_batch():
    # genre_cap выключен: проверяем только кап артиста.
    top = select_diverse(_ranked(), 4, artist_cap=2, genre_cap=100)
    assert len(top) == 4
    assert sum(r["artist_name"] == "Artist A" for r in top) == 2


def test_recent_artist_history_caps_next_batch():
    ranked = _ranked()
    # Предыдущая пачка уже дала два трека Artist A: в следующей его быть не должно.
    top = select_diverse(ranked, 4, artist_cap=2, genre_cap=100,
                         used_artists={"Artist A": 2})
    assert len(top) == 4
    assert sum(r["artist_name"] == "Artist A" for r in top) == 0
    assert len({r["artist_name"] for r in top}) >= 2


def test_recent_events_add_artists_and_ignore_skips():
    with SessionLocal() as db:
        srv = MediaServer(id="srv-cap", type="navidrome", name="t",
                          url="http://x", enabled=True)
        db.add(srv)
        db.flush()
        db.add(Track(id="cap-t1", server_id=srv.id, external_id="cap1",
                     title="T1", artist_name="Artist A", genre="rock"))
        db.add(Track(id="cap-t2", server_id=srv.id, external_id="cap2",
                     title="T2", artist_name="Artist B", genre="pop"))
        db.commit()
        counts = recent_artist_counts(
            db,
            queue=[],
            current_track_id=None,
            recent_events=[
                # артист резолвится по track_id
                {"track_id": "cap1", "action": "complete"},
                # id нет в базе — берём подсказку клиента
                {"track_id": "missing", "action": "play",
                 "artist_name": "Artist C"},
                # скип не должен попасть в счётчик «недавно звучало»
                {"track_id": "cap2", "action": "skip",
                 "artist_name": "Artist B"},
            ],
        )
        assert counts["Artist A"] == 1
        assert counts["Artist C"] == 1
        assert counts["Artist B"] == 0


def _dominated_ranked(n_dom=80, n_alt=10):
    """Топ скоринга забит одним артистом (как MrClaps ×4 из 5 в очереди)."""
    rows = []
    for i in range(n_dom):
        rows.append({"track_id": f"mc{i}", "artist_name": "MrClaps",
                     "genre": "electronic", "score": 1.0})
    for i in range(n_alt):
        rows.append({"track_id": f"alt{i}", "artist_name": f"Other {i}",
                     "genre": "rock", "score": 0.5})
    return rows


def test_artist_cap_holds_when_top_window_dominated_by_one_artist():
    # Раньше «страховка от тупика» смотрела только внутрь узкого pool и
    # отдавала 5 из 5 одним артистом. Теперь альтернативы ищутся по ranked.
    top = select_diverse(_dominated_ranked(), 5, artist_cap=2, genre_cap=100)
    assert len(top) == 5
    assert sum(r["artist_name"] == "MrClaps" for r in top) == 2
    assert len({r["artist_name"] for r in top}) == 4


def test_artist_cap_normalizes_case_and_spaces():
    rows = [
        {"track_id": "a1", "artist_name": "MrClaps", "genre": "rock", "score": 1.0},
        {"track_id": "a2", "artist_name": " mrclaps ", "genre": "rock", "score": 0.99},
        {"track_id": "a3", "artist_name": "MRCLAPS", "genre": "rock", "score": 0.98},
        {"track_id": "b1", "artist_name": "Other 1", "genre": "rock", "score": 0.9},
        {"track_id": "b2", "artist_name": "Other 2", "genre": "rock", "score": 0.9},
        {"track_id": "b3", "artist_name": "Other 3", "genre": "rock", "score": 0.9},
    ]
    top = select_diverse(rows, 4, artist_cap=2, genre_cap=100)
    assert len(top) == 4
    assert sum(str(r["artist_name"]).strip().lower() == "mrclaps" for r in top) <= 2


def test_artist_cap_with_cross_batch_history_beats_top_score():
    rows = [
        {"track_id": "m1", "artist_name": "MrClaps", "genre": "rock", "score": 1.0},
        {"track_id": "m2", "artist_name": "MrClaps", "genre": "rock", "score": 0.99},
        {"track_id": "o1", "artist_name": "Other 1", "genre": "rock", "score": 0.8},
        {"track_id": "o2", "artist_name": "Other 2", "genre": "rock", "score": 0.8},
    ]
    top = select_diverse(rows, 2, artist_cap=2, genre_cap=100,
                         used_artists={"mrclaps": 2})
    assert [r["artist_name"] for r in top] == ["Other 1", "Other 2"]


def test_single_artist_library_still_fills_batch():
    # Если альтернатив нет вообще — волна не должна остаться пустой/короткой.
    rows = [{"track_id": f"x{i}", "artist_name": "Only One",
             "genre": "rock", "score": 1.0 - i * 0.01} for i in range(6)]
    top = select_diverse(rows, 4, artist_cap=2, genre_cap=100)
    assert len(top) == 4
    assert all(r["artist_name"] == "Only One" for r in top)
