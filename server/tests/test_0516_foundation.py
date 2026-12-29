"""0.5.16: фундамент «умной волны» — тесты новых механик.

Покрываем ровно то, что отличает 0.5.16 от 0.5.15 и легко сломать позже:

  * коллаборация в волне — только явный opt-in и порог пользователей;
  * co-occurrence по умолчанию пер-юзерный, общий — только cross_user;
  * холодный профиль (mobile/desktop онбординг) даёт стартовый пул волне;
  * seed_taste помечает Favorite/PlayHistory как onboarding (не «реальные»);
  * радио по якорям album/genre/mood/activity/decade + WaveSeed-якорь;
  * replay-бенчмарк: сессии, пер-юзерный/глобальный/популярность/hybrid;
  * wave_continue отдаёт collab/pool/channel_mix и происхождение трека.
"""
import time
import uuid
from datetime import datetime, timedelta

import pytest

from sqlalchemy.orm import Session as _Session

from app.db.database import SessionLocal, engine
from app.db.models import (
    AppSetting,
    Favorite,
    MediaServer,
    MediaUser,
    PlayEvent,
    PlayHistory,
    RecommendationFeedback,
    TasteProfile,
    Track,
    TrackCluster,
    TrackDislike,
    TrackEmbedding,
    TrackFeatures,
    WaveSeed,
    WaveSettings,
)
from app.services import collab as _collab
from app.services import recall as _recall
from app.services import rec_tuning as _rt
from app.services import seed_radio as _sr
from app.services import taste as _taste
from app.services import wave as _wave
from app.services import wave_replay as _wr

# Волна/радио по пути откатывают сессию на read-only чекпоинте
# (database.release_read_only_transaction). Сессия conftest живёт внутри
# внешней транзакции, и такой откат стирает несохранённую затравку. Поэтому
# тесты, дергающие волну/радио, пишут через настоящее соединение с engine
# (реальный commit в общий sqlite-файл), а за собой убирают фикстурой —
# иначе строки утекают в соседние тесты.
_CREATED = {"servers": [], "app_keys": []}


def _real_db():
    return _Session(bind=engine, autoflush=False, expire_on_commit=False)


def _cleanup_created():
    if not _CREATED["servers"] and not _CREATED["app_keys"]:
        return
    c = _real_db()
    try:
        for sid in list(_CREATED["servers"]):
            uids = [str(r[0]) for r in c.query(MediaUser.id).filter(
                MediaUser.server_id == sid).all()]
            tids = [str(r[0]) for r in c.query(Track.id).filter(
                Track.server_id == sid).all()]
            if uids:
                for M in (Favorite, PlayHistory, PlayEvent, TrackDislike,
                          WaveSeed, TasteProfile, WaveSettings,
                          RecommendationFeedback):
                    c.query(M).filter(M.user_id.in_(uids)).delete(
                        synchronize_session=False)
            if tids:
                for M in (Favorite, PlayHistory, PlayEvent, TrackDislike,
                          TrackCluster, TrackFeatures, TrackEmbedding):
                    c.query(M).filter(M.track_id.in_(tids)).delete(
                        synchronize_session=False)
                c.query(Track).filter(Track.id.in_(tids)).delete(
                    synchronize_session=False)
            if uids:
                c.query(MediaUser).filter(MediaUser.id.in_(uids)).delete(
                    synchronize_session=False)
            c.query(MediaServer).filter(MediaServer.id == sid).delete(
                synchronize_session=False)
        for key in list(_CREATED["app_keys"]):
            c.query(AppSetting).filter(AppSetting.key == key).delete(
                synchronize_session=False)
        c.commit()
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
    finally:
        c.close()


@pytest.fixture(autouse=True)
def _cleanup_0516():
    _CREATED["servers"].clear()
    _CREATED["app_keys"].clear()
    yield
    _cleanup_created()
    _CREATED["servers"].clear()
    _CREATED["app_keys"].clear()
    _collab.invalidate_cache()
    _rt.invalidate_cache(None)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _new_server(db):
    srv = MediaServer(id=str(uuid.uuid4()), type="navidrome", name="t",
                      url="http://x", enabled=True)
    db.add(srv)
    db.flush()
    _CREATED["servers"].append(srv.id)
    return srv


def _new_user(db, srv, name):
    u = MediaUser(id=str(uuid.uuid4()), server_id=srv.id,
                  external_id=name, username=name)
    db.add(u)
    db.flush()
    return u


def _new_track(db, srv, title, *, artist="Artist", genre="rock",
               album=None, year=None, play_count=0, disc_no=None,
               track_no=None, ext=None):
    t = Track(
        id=str(uuid.uuid4()), server_id=srv.id,
        external_id=ext or f"ext-{uuid.uuid4().hex[:10]}",
        title=title, artist_name=artist, genre=genre,
        album_name=album or title, year=year, play_count=play_count,
        disc_no=disc_no, track_no=track_no,
    )
    db.add(t)
    db.flush()
    return t


def _events(db, uid, tracks, seq, t0, sid=None):
    for i, t in enumerate(seq):
        db.add(PlayEvent(user_id=uid, track_id=t.id, action="play",
                         session_id=sid,
                         created_at=t0 + timedelta(minutes=4 * i)))
    db.flush()


# ---------------------------------------------------------------------------
# 1. Коллаборация: opt-in + порог пользователей
# ---------------------------------------------------------------------------

def test_collab_state_opt_in_and_threshold():
    db = SessionLocal()
    _collab.invalidate_cache()
    _rt.invalidate_cache(None)
    try:
        srv = _new_server(db)
        u1 = _new_user(db, srv, "cb_u1")
        u2 = _new_user(db, srv, "cb_u2")
        u3 = _new_user(db, srv, "cb_u3")
        t1 = _new_track(db, srv, "t1")
        t2 = _new_track(db, srv, "t2")
        db.add(Favorite(user_id=u1.id, track_id=t1.id))
        db.add(Favorite(user_id=u1.id, track_id=t2.id))
        db.add(Favorite(user_id=u2.id, track_id=t1.id))
        db.add(Favorite(user_id=u3.id, track_id=t2.id))
        db.flush()
        _collab.invalidate_cache()

        # По умолчанию выключено — даже если пользователи с сигналами есть.
        st = _collab.collab_state(db, u1.id)
        assert st["enabled"] is False
        assert st["applied"] is False
        assert st["reason"] == "opt_in_off"
        assert st["users"] >= 3

        # Включили, но порог выше числа сигналящих -> не применяется.
        on_strict = {"collab": {"enabled": True, "min_users": 10}}
        st = _collab.collab_state(db, u1.id, on_strict)
        assert st["enabled"] is True and st["applied"] is False
        assert st["reason"] == "not_enough_users"
        assert st["min_users"] == 10

        # Включили и порог пройден -> применяется (порог 2: u1 и u2 на сервере).
        on_ok = {"collab": {"enabled": True, "min_users": 2}}
        st = _collab.collab_state(db, u1.id, on_ok)
        assert st["enabled"] is True and st["applied"] is True
        assert st["reason"] == "on"
        assert st["min_weight"] <= st["max_weight"]

        # Вес collab в волне: off -> канала нет; on -> доля в коридоре.
        off = _wave._weights(0)
        assert "collab" not in off
        assert abs(sum(off.values()) - 1.0) < 1e-9
        on = _wave._weights(0, on_ok, collab_on=True)
        assert "collab" in on
        assert 0.10 - 1e-9 <= on["collab"] <= 0.25 + 1e-9
        assert abs(sum(on.values()) - 1.0) < 1e-9
    finally:
        _collab.invalidate_cache()
        _rt.invalidate_cache(None)
        db.close()


# ---------------------------------------------------------------------------
# 2. Per-user co-occurrence и scope в recall_pool
# ---------------------------------------------------------------------------

def test_per_user_cooccurrence_map_is_personal():
    db = SessionLocal()
    try:
        srv = _new_server(db)
        u1 = _new_user(db, srv, "co_u1")
        u2 = _new_user(db, srv, "co_u2")
        a = _new_track(db, srv, "a")
        b = _new_track(db, srv, "b")
        c = _new_track(db, srv, "c")
        d = _new_track(db, srv, "d")
        t0 = datetime(2026, 12, 10, 10, 0, 0)
        _events(db, u1.id, None, [a, b, a, b], t0)
        _events(db, u2.id, None, [c, d, c, d], t0, sid="other-session")

        m1, pairs1, items1 = _recall._build_cooccur_sync(u1.id, with_meta=True)
        m2, _, items2 = _recall._build_cooccur_sync(u2.id, with_meta=True)
        mg = _recall._build_cooccur_sync()

        # Личная карта u1: только пары a-b, чужих c-d нет.
        assert any(t == b.id for t, _ in m1.get(a.id, []))
        assert c.id not in m1 and d.id not in m1
        assert items1 == 2 and pairs1 >= 2
        # Личная карта u2: только c-d.
        assert any(t == d.id for t, _ in m2.get(c.id, []))
        assert a.id not in m2 and b.id not in m2
        assert items2 == 2
        # Общая карта (cross-user, opt-in) видит оба мира.
        for tid in (a.id, b.id, c.id, d.id):
            assert tid in mg
        assert any(t == b.id for t, _ in mg.get(a.id, []))
        assert any(t == d.id for t, _ in mg.get(c.id, []))
    finally:
        db.close()


def test_recall_pool_cooccur_scope_switches_with_user_id(monkeypatch):
    monkeypatch.setattr(_recall, "get_matrix", lambda db=None: None)
    monkeypatch.setattr(_recall, "playable_ids", lambda db=None: [])
    uid = "u-scope"
    old_c = dict(_recall._C)
    old_ent = _recall._CU.get(uid)
    try:
        with _recall._C_LOCK:
            _recall._C["map"] = {"seed": [("global_n", 0.9)]}
            _recall._C["at"] = time.monotonic()
        with _recall._CU_LOCK:
            _recall._CU[uid] = {"map": {"seed": [("user_n", 0.9)]},
                                "at": time.monotonic(), "loading": False,
                                "pairs": 1, "items": 1}

        cand, stats = _recall.recall_pool(
            None, seed_ids=["seed"], session_ids=[], played=set(),
            dis=set(), limit=20, user_id=uid)
        assert stats["cooccur_scope"] == "user"
        assert "user_n" in cand and "global_n" not in cand

        cand_g, stats_g = _recall.recall_pool(
            None, seed_ids=["seed"], session_ids=[], played=set(),
            dis=set(), limit=20, user_id=uid, cross_user=True)
        assert stats_g["cooccur_scope"] == "global"
        assert "global_n" in cand_g and "user_n" not in cand_g

        cand_n, stats_n = _recall.recall_pool(
            None, seed_ids=["seed"], session_ids=[], played=set(),
            dis=set(), limit=20)
        assert stats_n["cooccur_scope"] == "global"
        assert "global_n" in cand_n

        st = _recall.status()
        assert "cooccur_users" in st and "cooccur_user_items" in st
    finally:
        with _recall._C_LOCK:
            _recall._C.update(old_c)
        with _recall._CU_LOCK:
            if old_ent is None:
                _recall._CU.pop(uid, None)
            else:
                _recall._CU[uid] = old_ent


# ---------------------------------------------------------------------------
# 3. Холодный профиль -> стартовый пул волны
# ---------------------------------------------------------------------------

def test_cold_profile_pool_prefers_genres_and_artists():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "cold_u")
        # Уникальные жанры/артист: в общем sqlite-файле уже есть треки других
        # тестовых модулей (их seed коммитится на этапе сбора тестов).
        tag = uuid.uuid4().hex[:6]
        g_rock, g_jazz = f"coldrock-{tag}", f"coldjazz-{tag}"
        ar_x = f"Cold Artist X {tag}"
        rock = [_new_track(db, srv, f"rock {i}", artist=f"R{i}", genre=g_rock)
                for i in range(5)]
        fav_artist = [_new_track(db, srv, f"ax {i}", artist=ar_x,
                                 genre=f"coldpop-{tag}") for i in range(3)]
        jazz = [_new_track(db, srv, f"jazz {i}", artist=f"J{i}", genre=g_jazz)
                for i in range(5)]
        db.add(TasteProfile(user_id=u.id,
                            mobile_genres={g_rock: 1.0},
                            mobile_artists={ar_x: 0.8}))
        db.commit()

        pool = _wave._cold_profile_pool(db, u.id, limit=40)
        pset = set(pool)
        assert pset.issuperset({t.id for t in rock})
        assert pset.issuperset({t.id for t in fav_artist})
        assert not (pset & {t.id for t in jazz})

        res = _wave.wave_continue(db, u.id, queue=[], count=5,
                                  settings={}, dry_run=True)
        assert res["pool"]["cold_profile"] is True
        tids = [str(r.get("track_id") or r.get("id"))
                for r in (res.get("tracks") or [])]
        assert tids
        # Первые треки холодной волны — из профильного пула, не случайный джаз.
        assert any(t in pset for t in tids)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. seed_taste: происхождение onboarding
# ---------------------------------------------------------------------------

def test_seed_taste_marks_onboarding_provenance():
    from app.api.users import SeedTasteIn, seed_taste

    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "seed_u")
        tracks = [_new_track(db, srv, f"seed {i}", artist="Seed Artist",
                             genre="rock", play_count=10 - i)
                  for i in range(4)]
        res = seed_taste(
            u.id,
            SeedTasteIn(genres=["rock"], artists=["Seed Artist"],
                        track_ids=[tracks[0].id]),
            db)
        assert res["ok"] is True
        assert res["favorites_added"] >= 1 and res["history_added"] >= 1

        favs = db.query(Favorite).filter_by(user_id=u.id).all()
        assert favs and all(f.source == "onboarding" for f in favs)
        plays = db.query(PlayHistory).filter_by(user_id=u.id).all()
        assert plays and all(p.source == "onboarding" for p in plays)

        prof = _taste.user_profile(db, u.id, top_n=10)
        cnt = prof["counts"]
        assert cnt["onboarding_likes"] == len(favs)
        assert cnt["real_likes"] == 0
        assert cnt["onboarding_plays"] == len(plays)

        # Реальный лайк (source не onboarding) — уже не онбординг.
        # Новый Session: user_profile кэшируется в db.info на запрос.
        real = Favorite(user_id=u.id, track_id=tracks[1].id, source="app")
        db.merge(real)
        db.flush()
        _taste.invalidate_profile_cache(u.id)
        db2 = _real_db()
        try:
            prof2 = _taste.user_profile(db2, u.id, top_n=10)
            assert prof2["counts"]["real_likes"] >= 1
            assert prof2["counts"]["onboarding_likes"] == len(favs) - 1
        finally:
            db2.close()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. Радио по якорям: album / genre / decade
# ---------------------------------------------------------------------------

def test_anchor_radio_album_keeps_release_order():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "rad_album")
        album_tracks = [
            _new_track(db, srv, f"al {i}", artist="Album Artist",
                       genre="rock", album="My Album", year=2015,
                       play_count=i, disc_no=1, track_no=i + 1)
            for i in range(10)
        ]
        # Похожий по артисту трек вне альбома — пойдёт в хвост.
        _new_track(db, srv, "single", artist="Album Artist", genre="rock",
                   album="Single", year=2016, play_count=50)
        db.commit()

        res = _sr.anchor_radio(db, u.id, "album", "My Album",
                               artist_name="Album Artist", n=10)
        assert res.get("error") is None
        assert res["tracks"][:10] == [t.id for t in album_tracks]
        assert res["seed_track_id"] == album_tracks[0].id
        assert "My Album" in res["label"]
        assert res["pool_size"] >= 10

        bad = _sr.anchor_radio(db, u.id, "album", "No Such Album")
        assert bad["tracks"] == [] and bad.get("error")
    finally:
        db.close()


def test_anchor_radio_genre_and_errors():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "rad_genre")
        # Уникальный жанр: «rock» может быть в затравке других тестовых модулей.
        tag = uuid.uuid4().hex[:6]
        genre = f"radrock-{tag}"
        rock = [_new_track(db, srv, f"rock {i}", artist=f"G{i}",
                           genre=genre.capitalize(), play_count=20 - i)
                for i in range(6)]
        _new_track(db, srv, "other 1", artist="J", genre=f"radjazz-{tag}")
        db.commit()

        res = _sr.anchor_radio(db, u.id, "genre", genre, n=5)
        assert res.get("error") is None
        assert res["tracks"] and set(res["tracks"]).issubset({t.id for t in rock})
        assert res["label"] == genre
        assert res["seed_track_id"] in res["tracks"]

        assert _sr.anchor_radio(db, u.id, "genre", "")["error"] == "genre required"
        assert _sr.anchor_radio(db, u.id, "genre", f"polka-{tag}")["tracks"] == []
        assert _sr.anchor_radio(db, u.id, "genre", f"polka-{tag}").get("error")
        unk = _sr.anchor_radio(db, u.id, "nope", "x")
        assert unk["tracks"] == [] and "error" in unk
    finally:
        db.close()


def test_anchor_radio_decade_uses_wave_decade_filter():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "rad_decade")
        # 1905-й: других треков этого десятилетия в общей тестовой БД нет.
        old = [_new_track(db, srv, f"old {i}", artist=f"O{i}", genre="rock",
                          year=1975, play_count=10) for i in range(4)]
        new = [_new_track(db, srv, f"new {i}", artist=f"N{i}", genre="rock",
                          year=1905, play_count=10) for i in range(4)]
        db.commit()

        res = _sr.anchor_radio(db, u.id, "decade", "1908", n=5)
        assert res.get("error") is None, res
        assert res["tracks"]
        assert set(res["tracks"]).issubset({t.id for t in new})
        assert not (set(res["tracks"]) & {t.id for t in old})
        assert res["label"] == "1900-е"
        assert res["seed_kind"] == "decade"

        assert _sr.anchor_radio(db, u.id, "decade", "abc")["error"]
        assert _sr.anchor_radio(db, u.id, "decade", "1800")["tracks"] == []
        assert _sr.anchor_radio(db, u.id, "mood", "")["error"] == "mood required"
        assert _sr.anchor_radio(db, u.id, "activity", "  ")["error"]
    finally:
        db.close()


def test_radio_seed_anchor_supports_new_kinds():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "anchor_u")
        t = _new_track(db, srv, "anchor track", ext="ext-anchor-1")

        def _set(kind, ref):
            ws = db.get(WaveSeed, u.id)
            if ws is None:
                ws = WaveSeed(user_id=u.id, kind=kind, ref=ref, label=kind)
                db.add(ws)
            else:
                ws.kind = kind
                ws.ref = ref
            db.commit()

        for kind in ("album", "genre", "mood", "activity", "decade"):
            _set(kind, t.id)
            assert _wave._radio_seed_anchor(db, u.id) == t.id, kind

        # ref может быть и external_id (как у track-якоря).
        _set("album", "ext-anchor-1")
        assert _wave._radio_seed_anchor(db, u.id) == t.id

        # Несуществующий якорь -> None (волна не падает).
        _set("mood", "missing-track")
        assert _wave._radio_seed_anchor(db, u.id) is None

        # ignore_radio_anchor пропускает сохранённый якорь при сборке волны.
        _set("mood", t.id)
        res = _wave.wave_continue(db, u.id, queue=[], count=5, settings={},
                                  dry_run=True, ignore_radio_anchor=True)
        assert res["seeds"] != [t.id]
        assert res["pool"]["radio_anchor"] is False
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. Replay-бенчмарк
# ---------------------------------------------------------------------------

def test_replay_sessionize_gap_sid_and_dedupe():
    t0 = datetime(2026, 12, 1, 10, 0, 0)
    rows = [
        ("u1", None, "a", t0),
        ("u1", None, "b", t0 + timedelta(minutes=4)),
        ("u1", None, "a", t0 + timedelta(minutes=8)),
        # разрыв 40 минут -> новая derived-сессия
        ("u1", None, "c", t0 + timedelta(minutes=48)),
        # явный session_id склеивает, даже если время рядом с другой
        ("u2", "s1", "x", t0),
        ("u2", "s1", "y", t0 + timedelta(hours=2)),
        ("u1", None, None, t0),  # без трека — игнор
    ]
    sessions = _wr.sessionize(rows)
    u1 = [s for s in sessions if s["user_id"] == "u1"]
    u2 = [s for s in sessions if s["user_id"] == "u2"]
    assert len(u1) == 2
    assert u1[0]["tracks"] == ["a", "b"]  # повтор внутри сессии дедуплицирован
    assert u1[1]["tracks"] == ["c"]
    assert len(u2) == 1 and u2[0]["tracks"] == ["x", "y"]
    # хронологический порядок
    assert sessions[0]["ts"] <= sessions[-1]["ts"]


def test_replay_from_sessions_metrics_and_no_future_leak():
    sessions = [
        # u1: первая сессия — история, вторая — тест
        {"user_id": "u1", "ts": datetime(2026, 12, 1, 10, 0, 0),
         "tracks": ["x", "a", "b", "a", "b"]},
        {"user_id": "u1", "ts": datetime(2026, 12, 1, 11, 0, 0),
         "tracks": ["c", "a", "b"]},
        # u2 — только «чужие» данные для глобального канала
        {"user_id": "u2", "ts": datetime(2026, 12, 1, 10, 0, 0),
         "tracks": ["a", "c", "a", "c", "z", "c"]},
    ]
    res = _wr.replay_from_sessions(sessions, top_k=10, recent_exclude=1)
    assert res["sessions_evaluated"] == 1
    assert res["users_evaluated"] == 1
    ch = res["channels"]
    assert set(ch) == {"popularity", "cooccur_user", "cooccur_global", "hybrid"}
    for vals in ch.values():
        assert set(vals) >= {"recall@10", "recall@20", "ndcg@10"}
        assert all(0.0 <= v <= 1.0 for v in vals.values())
    # Пер-юзерный канал реально что-то находит в собственной истории (a).
    assert ch["cooccur_user"]["recall@10"] > 0
    # Глобальный канал находит c (по сессиям другого пользователя).
    assert ch["cooccur_global"]["recall@10"] > 0
    # Hybrid объединяет оба -> не хуже каждого по Recall@10.
    assert ch["hybrid"]["recall@10"] >= ch["cooccur_user"]["recall@10"]
    assert ch["hybrid"]["recall@10"] >= ch["cooccur_global"]["recall@10"]
    assert res["best_channel"] in ch

    # Свежий трек (recent_exclude=1 -> последний уникальный 'b') не
    # рекомендуется ни одним каналом; старые треки истории ('a', 'x') — можно.
    hist = ["x", "a", "b"]
    excl = {"b"}
    u_pairs: dict = {}
    u_pop: dict = {}
    for i in range(len(hist)):
        for j in range(i + 1, len(hist)):
            a, b = hist[i], hist[j]
            u_pairs[(a, b)] = u_pairs.get((a, b), 0) + 2
            u_pairs[(b, a)] = u_pairs.get((b, a), 0) + 2
        u_pop[hist[i]] = 1
    rec_u = _wr._pair_neighbors(u_pairs, u_pop, hist, exclude=excl, k=10)
    assert "b" not in rec_u
    assert "a" in rec_u and "x" in rec_u  # старые треки истории разрешены
    g_pairs, g_pop = _wr._pairs_from_sessions(sessions, skip_user="u1")
    assert "b" not in _wr._top_popular(g_pop, excl, k=10)
    assert "b" not in _wr._pair_neighbors(g_pairs, g_pop, hist, exclude=excl, k=10)
    assert "c" in _wr._pair_neighbors(g_pairs, g_pop, hist, exclude=excl, k=10)

    # compare_results: разница метрик current - baseline.
    base = {"channels": {"hybrid": {"recall@10": 0.1, "recall@20": 0.2,
                                    "ndcg@10": 0.1}}}
    diff = _wr.compare_results(res, base)
    assert abs(diff["hybrid"]["recall@10"]
               - round(ch["hybrid"]["recall@10"] - 0.1, 4)) < 1e-9
    # метрики пустой цели не падают
    assert _wr.metrics_for(["a"], set())["recall@10"] == 0.0


# ---------------------------------------------------------------------------
# 7. wave_continue: collab/pool/channel_mix + происхождение трека
# ---------------------------------------------------------------------------

def test_wave_continue_exposes_meta_and_channel_provenance():
    db = _real_db()
    _collab.invalidate_cache()
    _rt.invalidate_cache(None)
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "meta_u")
        u2 = _new_user(db, srv, "meta_u2")
        tracks = [_new_track(db, srv, f"m {i}", artist=f"M{i % 3}",
                             genre="rock", play_count=30 - i)
                  for i in range(12)]
        for t in tracks[:6]:
            db.add(Favorite(user_id=u.id, track_id=t.id))
            db.add(PlayHistory(user_id=u.id, track_id=t.id,
                               played_at=datetime(2026, 12, 1, 10, 0, 0)))
            db.flush()
        db.add(Favorite(user_id=u2.id, track_id=tracks[0].id))
        db.commit()
        _collab.invalidate_cache()

        res = _wave.wave_continue(db, u.id, queue=[], count=5,
                                  settings={}, dry_run=True)
        assert res["tracks"]
        # collab выключен по умолчанию
        cb = res["collab"]
        assert cb["enabled"] is False and cb["applied"] is False
        assert cb["reason"] == "opt_in_off"
        assert cb["min_users"] >= 2 and cb["users"] >= 2
        # pool / channel_mix
        pool = res["pool"]
        assert set(pool) >= {"cold_profile", "recall", "radio_anchor",
                             "collab_tracks"}
        assert pool["cold_profile"] is False
        assert isinstance(res["channel_mix"], dict)
        # происхождение трека записано
        sbs = [r.get("score_breakdown") for r in res["tracks"]
               if r.get("score_breakdown")]
        assert sbs
        assert any(str(sb.get("channel") or "") for sb in sbs)
        # Включаем collab opt-in с порогом 2 (u + u2) -> канал применяется.
        _CREATED["app_keys"].append(_rt._user_key(u.id))
        _rt.set_flags({"collab": {"enabled": True, "min_users": 2}},
                      db, u.id)
        _collab.invalidate_cache()
        res2 = _wave.wave_continue(db, u.id, queue=[], count=5,
                                   settings={}, dry_run=True)
        cb2 = res2["collab"]
        assert cb2["enabled"] is True and cb2["applied"] is True
        assert cb2["reason"] == "on"
        assert res2["pool"]["collab_tracks"] >= 0
    finally:
        try:
            _rt.set_flags({"collab": {"enabled": False}}, db, None)
        except Exception:
            pass
        _collab.invalidate_cache()
        _rt.invalidate_cache(None)
        db.close()
