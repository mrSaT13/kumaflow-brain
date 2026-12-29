"""0.5.17: zero-shot CLAP-теги, единый anchor-движок, плавный прогрев волны.

Проверяем то, что легко сломать позже:
  * CLAP-теги считаются из готовых аудио-эмбеддингов без декодирования
    (score_vectors/backfill/tags_for) и не врут при отсутствии матрицы;
  * anchor-соседи: CLAP kNN, текстовый zero-shot и tag-фолбэк;
  * сходство с якорем — главный канал в score_candidates (weight);
  * плавный прогрев: cold→warm без ступеньки, onboarding_like_weight;
  * extra_pool/extra_scores доходят до пула волны;
  * перелив чистит осиротевшие локальные artists/albums (dartist:/dalbum:).
"""
import time
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import Session as _Session

from app.db.database import SessionLocal, engine
from app.db.models import (
    Album,
    AppSetting,
    Artist,
    Favorite,
    MediaServer,
    MediaUser,
    PlayHistory,
    Track,
    TrackEmbedding,
    TrackFeatures,
    TrackTag,
)
from app.services import clap_tags as _ct
from app.services import recall as _recall
from app.services import rec_tuning as _rt
from app.services import seed_radio as _sr
from app.services import wave as _wave
from app.services import dedup as _dd

_CREATED = {"servers": [], "app_keys": []}


def _real_db():
    return _Session(bind=engine, autoflush=False, expire_on_commit=False)


def _cleanup():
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
                for M in (Favorite, PlayHistory):
                    c.query(M).filter(M.user_id.in_(uids)).delete(
                        synchronize_session=False)
            if tids:
                for M in (Favorite, PlayHistory, TrackFeatures,
                          TrackEmbedding, TrackTag):
                    c.query(M).filter(M.track_id.in_(tids)).delete(
                        synchronize_session=False)
                c.query(Track).filter(Track.id.in_(tids)).delete(
                    synchronize_session=False)
            c.query(Album).filter(Album.server_id == sid).delete(
                synchronize_session=False)
            c.query(Artist).filter(Artist.server_id == sid).delete(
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
    finally:
        c.close()


@pytest.fixture(autouse=True)
def _cleanup_0517():
    _CREATED["servers"].clear()
    _CREATED["app_keys"].clear()
    _ct.set_prompt_matrix(None)
    _ct.invalidate()
    yield
    _cleanup()
    _CREATED["servers"].clear()
    _CREATED["app_keys"].clear()
    _ct.set_prompt_matrix(None)
    _ct.invalidate()
    _rt.invalidate_cache(None)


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
               album=None, year=None, play_count=0, ext=None,
               artist_ext=None, album_ext=None):
    t = Track(
        id=str(uuid.uuid4()), server_id=srv.id,
        external_id=ext or f"ext-{uuid.uuid4().hex[:10]}",
        title=title, artist_name=artist, genre=genre,
        artist_external_id=artist_ext, album_external_id=album_ext,
        album_name=album or title, year=year, play_count=play_count,
    )
    db.add(t)
    db.flush()
    return t


def _synthetic_prompt_matrix(dim=8):
    import numpy as np

    M = np.zeros((len(_ct.KEYS), dim), dtype=np.float32)
    M[_ct.KEY_INDEX["genre:rock"], 0] = 1.0
    M[_ct.KEY_INDEX["mood:happy"], 1] = 1.0
    M[_ct.KEY_INDEX["instrument:piano"], 2] = 1.0
    return M


def _vec_blob(vecs):
    import numpy as np

    return np.asarray(vecs, dtype=np.float32).tobytes()


# ---------------------------------------------------------------------------
# 1. CLAP-теги: скоринг, backfill, чтение
# ---------------------------------------------------------------------------

def test_clap_tags_score_vectors_ranks_and_caps():
    import numpy as np

    M = _synthetic_prompt_matrix()
    V = np.asarray([[1.0, 0.0, 0.0, 0, 0, 0, 0, 0],
                    [0.7, 0.7, 0.0, 0, 0, 0, 0, 0],
                    [0.0, 0.0, 1.0, 0, 0, 0, 0, 0]], dtype=np.float32)
    got = _ct.score_vectors(V, matrix=M, flags={"min_score": 0.1,
                                                "max_tags": 6,
                                                "max_per_cat": 2})
    assert len(got) == 3
    top = got[0][0]
    assert top[0] == "genre:rock" and top[2] == "рок"
    assert abs(top[3] - 1.0) < 1e-6
    # Во втором векторе два тега (rock и happy), оба выше порога.
    keys2 = [t[0] for t in got[1]]
    assert "genre:rock" in keys2 and "mood:happy" in keys2
    # Третий — пианино.
    assert got[2][0][0] == "instrument:piano"
    # Все теги отсортированы по убыванию score и уважают max_per_cat.
    for row in got:
        scores = [t[3] for t in row]
        assert scores == sorted(scores, reverse=True)
        by_cat = {}
        for t in row:
            by_cat[t[1]] = by_cat.get(t[1], 0) + 1
        assert all(v <= 2 for v in by_cat.values())
    # Нет матрицы -> пусто (и никаких случайных тегов).
    assert _ct.score_vectors(V, matrix=np.asarray([[1.0]], dtype=np.float32)) == []


def test_clap_tags_backfill_stores_tags_and_skips_existing():
    db = _real_db()
    created_all = []
    try:
        srv = _new_server(db)
        t1 = _new_track(db, srv, "Rock track", genre="rock")
        t2 = _new_track(db, srv, "Happy track", genre="pop")
        created_all = [t1, t2]
        M = _synthetic_prompt_matrix()
        db.add(TrackEmbedding(track_id=t1.id, model="clap_audio", dim=8,
                              vector=_vec_blob([1, 0, 0, 0, 0, 0, 0, 0])))
        db.add(TrackEmbedding(track_id=t2.id, model="clap_audio", dim=8,
                              vector=_vec_blob([0, 1, 0, 0, 0, 0, 0, 0])))
        db.commit()

        # Нет matrix -> честная ошибка, а не мусорные теги.
        bad = _ct.backfill(db, matrix=None)
        assert bad["ok"] is False and bad["created"] == 0

        res = _ct.backfill(db, matrix=M, batch=50, limit=0)
        assert res["ok"] is True and res["created"] == 2, res
        rows = {r.track_id: r for r in db.query(TrackTag).filter(
            TrackTag.model == "clap_audio",
            TrackTag.track_id.in_([t1.id, t2.id])).all()}
        assert set(rows) == {t1.id, t2.id}
        assert rows[t1.id].tags[0][0] == "genre:rock"
        assert rows[t2.id].tags[0][0] == "mood:happy"

        got = _ct.tags_for(db, [t1.id, t2.id], limit=3)
        assert got[t1.id][0]["key"] == "genre:rock"
        assert got[t1.id][0]["cat"] == "genre"
        assert got[t1.id][0]["label"] == "рок"
        assert got[t1.id][0]["score"] > 0.9

        # Повторный запуск без force не пересчитывает существующие.
        again = _ct.backfill(db, matrix=M, batch=50, limit=0)
        assert again["ok"] is True and again["created"] == 0
        # force пересчитывает.
        forced = _ct.backfill(db, matrix=M, batch=50, limit=2, force=True)
        assert forced["ok"] is True and forced["created"] >= 2
    finally:
        db.close()


def test_clap_tags_tag_similar_and_anchor_neighbors_fallbacks(monkeypatch):
    import numpy as np

    # tag_similar по подменённому индексу: косинус по 109-мерным векторам тегов.
    K = len(_ct.KEYS)
    ids = ["t_rock", "t_happy", "t_piano"]
    M = np.zeros((3, K), dtype=np.float32)
    M[0, _ct.KEY_INDEX["genre:rock"]] = 1.0
    M[1, _ct.KEY_INDEX["mood:happy"]] = 1.0
    M[2, _ct.KEY_INDEX["instrument:piano"]] = 1.0
    monkeypatch.setattr(_ct, "get_index",
                        lambda db=None: (ids, M, {t: i for i, t in enumerate(ids)}))
    pairs = _ct.tag_similar(None, {"genre:rock": 1.0}, k=2)
    assert pairs and pairs[0][0] == "t_rock"
    assert pairs[0][1] > 0.99 and len(pairs) <= 2

    # anchor_neighbors: kNN пуст -> текст пуст -> tag-фолбэк по seed-тегам.
    monkeypatch.setattr(_recall, "anchor_knn",
                        lambda *a, **kw: ([], ""))
    monkeypatch.setattr(_ct, "tag_similar",
                        lambda db, tags, k=120, exclude=None: [("t_rock", 0.8)])
    monkeypatch.setattr(_ct, "tags_for",
                        lambda db, track_ids, limit=6: {"s1": [{"key": "genre:rock", "cat": "genre", "label": "рок", "score": 0.7}]})
    got, src = _ct.anchor_neighbors(None, seed_ids=["s1"])
    assert src == "tags" and got == [("t_rock", 0.8)]
    # query_tags: настроение/занятие/эпоха мапятся в ключи таксономии.
    calm_tags = _ct.query_tags("mood", "calm")
    assert "mood:calm" in calm_tags
    assert "instrument:acoustic" in calm_tags
    assert "acoustic" in _ct.semantic_prompt("mood", "calm")
    assert "era:1980s" in _ct.query_tags("decade", "1985")
    assert "energy:high" in _ct.query_tags("activity", "workout")
    # Каждая пилюля настроения из /api/wave/options имеет и промпт, и теги
    # (никаких «дыр» в семантическом пуле для не-спокойных режимов).
    for code in _wave.MOOD_LABELS:
        assert _ct.query_tags("mood", code), code
        prompt = _ct.semantic_prompt("mood", code)
        assert prompt and prompt != f"{code} music", code
    for code in _ct.ACTIVITY_PROMPTS:
        assert _ct.query_tags("activity", code), code
    # русские названия нормализуются
    assert "mood:dance" not in _ct.query_tags("mood", "Танцевальное")
    assert "energy:danceable" in _ct.query_tags("mood", "Танцевальное")


def test_heavy_status_and_tags_backfill_api(monkeypatch):
    from app.api import settings as _api_settings

    db = _real_db()
    try:
        srv = _new_server(db)
        t = _new_track(db, srv, "API tag track")
        db.add(TrackEmbedding(track_id=t.id, model="clap_audio", dim=8,
                              vector=_vec_blob([1, 0, 0, 0, 0, 0, 0, 0])))
        db.commit()
        M = _synthetic_prompt_matrix()
        _ct.set_prompt_matrix(M)
        monkeypatch.setattr(_ct, "get_prompt_matrix",
                            lambda build=False: M)
        _CREATED["app_keys"].append("clap_tags")
        _ct.set_flags(db, {"enabled": True})
        st = _api_settings._heavy_status(db)
        assert st["tags"]["available"] is True
        assert st["tags"]["prompt_count"] == len(_ct.TAGS)
        out = _api_settings.heavy_tags_backfill({"sync": True, "limit": 0}, db)
        assert out["ok"] is True
        assert out["result"]["created"] >= 1
        assert out["status"]["tagged"] >= 1
        # verify тоже отдаёт секцию тегов
        ver = _api_settings.heavy_verify(db)
        assert ver["tags"]["prompt_count"] == len(_ct.TAGS)
        assert ver["tags"]["tagged"] >= 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. Anchor-движок: CLAP kNN и вес сходства
# ---------------------------------------------------------------------------

def test_recall_anchor_knn_ranks_and_excludes(monkeypatch):
    import numpy as np

    ids = ["q", "a", "b", "c"]
    M = np.asarray([[1.0, 0.0], [0.99, 0.1], [0.7, 0.7], [0.0, 1.0]],
                   dtype=np.float32)
    M /= np.linalg.norm(M, axis=1, keepdims=True)
    row_of = {t: i for i, t in enumerate(ids)}
    monkeypatch.setattr(_recall, "_matrix_for_model",
                        lambda model, wait=0: (ids, M, row_of))
    pairs, model = _recall.anchor_knn(["q"], k=3, exclude={"a"})
    assert model == "clap_audio"
    assert [p[0] for p in pairs] == ["b", "c"]
    assert pairs[0][1] > pairs[1][1]
    # Нет матрицы -> пусто, без исключений.
    monkeypatch.setattr(_recall, "_matrix_for_model",
                        lambda model, wait=0: None)
    assert _recall.anchor_knn(["q"]) == ([], "")


def test_score_candidates_anchor_similarity_is_primary_channel():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "anchor_score_u")
        a = _new_track(db, srv, "Anchor close", artist="A1", genre="rock")
        b = _new_track(db, srv, "Anchor far", artist="A2", genre="rock")
        c = _new_track(db, srv, "Anchor mid", artist="A3", genre="rock")
        db.commit()
        ids = [a.id, b.id, c.id]
        ranked = _wave.score_candidates(
            db, u.id, ids, [a.id], {},
            anchor_scores={a.id: 0.95, b.id: 0.05, c.id: 0.5},
            anchor_weight=0.8,
        )
        by = {r["track_id"]: r for r in ranked}
        assert ranked[0]["track_id"] == a.id
        assert by[b.id]["score_raw"] < by[c.id]["score_raw"] < by[a.id]["score_raw"]
        assert by[a.id]["comp"]["anchor_sim"] > 0.5
        assert "anchor_sim" in by[a.id]["channels"]
        assert by[a.id]["channel"] == "anchor_sim"
        # Без anchor_scores канал не появляется и поведение прежнее.
        plain = _wave.score_candidates(db, u.id, ids, [a.id], {})
        assert all(not (r.get("comp") or {}).get("anchor_sim") for r in plain)
        assert all("anchor_sim" not in (r.get("channels") or {}) for r in plain)
    finally:
        db.close()


def test_wave_continue_extra_pool_and_anchor_scores():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "extra_pool_u")
        t1 = _new_track(db, srv, "Semantic pool track", artist="E1")
        db.commit()
        res = _wave.wave_continue(
            db, u.id, queue=[], count=20, settings={}, dry_run=True,
            extra_pool=[t1.id], extra_scores={t1.id: 0.9})
        assert res["tracks"]
        assert res["pool"]["extra_pool"] >= 1
        assert res["pool"]["anchor_scores"] >= 1
        assert "warm" in res and "ramp" in res["warm"]
        hit = [r for r in res["tracks"] if r.get("track_id") == t1.id]
        assert hit, res["tracks"]
        assert (hit[0].get("comp") or {}).get("anchor_sim", 0) > 0
        # теги в ответе (пустые без backfill, но поле есть)
        assert "tags" in hit[0]
    finally:
        db.close()


def test_anchor_rank_uses_anchor_scores(monkeypatch):
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "anchor_rank_u")
        a = _new_track(db, srv, "One", artist="R1")
        b = _new_track(db, srv, "Two", artist="R2")
        db.commit()
        seen = {}

        def fake_score(*args, **kwargs):
            seen.update(kwargs)
            return [{"track_id": b.id, "score": 1.0},
                    {"track_id": a.id, "score": 0.5}]

        import app.services.wave as _w
        monkeypatch.setattr(_w, "score_candidates", fake_score)
        out = _sr._anchor_rank(db, u.id, [a.id, b.id], [a.id], "test", 2,
                               anchor_scores={a.id: 0.9, b.id: 0.1})
        assert out == [b.id, a.id]
        assert seen.get("anchor_scores") == {a.id: 0.9, b.id: 0.1}
    finally:
        db.close()


def test_anchor_clap_wrapper_and_tag_fallback(monkeypatch):
    monkeypatch.setattr(_ct, "anchor_neighbors",
                        lambda *a, **kw: ([("t1", 0.75), ("t2", 1.4)], "clap:knn"))
    ids, scores, src = _sr._anchor_clap(None, None, ["s"], limit=10)
    assert ids == ["t1", "t2"] and src == "clap:knn"
    assert scores["t1"] == 0.75 and scores["t2"] == 1.0


def test_calm_semantic_pool_accepts_acoustic_with_discordant_labels(monkeypatch):
    """«Спокойное»: акустика с ярлыком анализатора sad проходит по CLAP-пулу."""
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "calm_acoustic_u")
        t = _new_track(db, srv, "Acoustic Ballad", artist="Acoustic A",
                       genre="folk")
        # Анализатор ошибся/увидел грусть, темп выше грубого порога calm.
        db.add(TrackFeatures(track_id=t.id, mood_labels=["sad"],
                             mood_vector={"valence": 0.25, "energy": 0.3,
                                          "arousal": 0.2, "dance": 0.2},
                             energy=0.55, tempo_bpm=112, valence=0.25,
                             arousal=0.2, danceability=0.2))
        db.commit()
        # Прямой фильтр без семантики трек бы отсёк, с semantic_ok — пропускает.
        assert not _wave.mood_filter_passes(
            db.get(TrackFeatures, t.id), "folk", {"calm", "relaxed"},
            _wave.MOOD_TARGETS.get("calm"), _wave.MOOD_RADIUS,
            limits=(_wave.MOOD_PRESETS["calm"], None))
        assert _wave.mood_filter_passes(
            db.get(TrackFeatures, t.id), "folk", {"calm", "relaxed"},
            _wave.MOOD_TARGETS.get("calm"), _wave.MOOD_RADIUS,
            limits=({}, None), semantic_ok=True)

        # Волна с настройкой mood=calm сама зовёт CLAP-семантику и берёт пул.
        monkeypatch.setattr(_ct, "enabled", lambda db=None: True)
        monkeypatch.setattr(_ct, "anchor_neighbors",
                            lambda *a, **kw: ([(t.id, 0.86), ("missing", 0.5)],
                                              "text:clap_audio"))
        res = _wave.wave_continue(db, u.id, queue=[], count=10,
                                  settings={"mood": "calm"}, dry_run=True)
        assert res["pool"]["extra_pool"] >= 1
        assert res["pool"]["anchor_scores"] >= 1
        hit = [r for r in res["tracks"] if r.get("track_id") == t.id]
        assert hit, [(r.get("track_id"), r.get("reason")) for r in res["tracks"]]
        assert (hit[0].get("comp") or {}).get("anchor_sim", 0) > 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Плавный прогрев cold -> warm
# ---------------------------------------------------------------------------

def test_weights_smooth_ramp_endpoints_and_onboarding():
    cold = _rt.DEFAULTS["character"]["weights_cold"]
    warm = _rt.DEFAULTS["character"]["weights_warm"]
    th = _rt.DEFAULTS["character"]["likes_threshold"]
    # Концы точные (тесты 0.5.16 и обратная совместимость).
    assert _wave._weights(0, collab_on=True) == cold
    assert _wave._weights(th, collab_on=True) == warm
    assert _wave._weights(10 ** 6, collab_on=True) == warm
    mid = _wave._weights(th // 2, collab_on=True)
    assert cold["audio"] < mid["audio"] < warm["audio"]
    assert cold["genre"] > mid["genre"] > warm["genre"]
    assert abs(sum(mid.values()) - 1.0) < 1e-9
    lo = _wave._weights(1, collab_on=True)
    hi = _wave._weights(th - 1, collab_on=True)
    assert lo["audio"] < mid["audio"] < hi["audio"]
    # onboarding_like_weight: 20 стартовых при 0.25 = 5 реальных.
    via_onb = _wave._weights(0, onboarding_likes=20, collab_on=True)
    via_real = _wave._weights(5, collab_on=True)
    for k in warm:
        assert abs(via_onb[k] - via_real[k]) < 1e-9
    # Без коллаборации веса нормированы в 1 и без collab.
    off = _wave._weights(th // 2)
    assert "collab" not in off and abs(sum(off.values()) - 1.0) < 1e-9

    p = _rt.warm_progress(0, 20, character={"likes_threshold": 50,
                                            "onboarding_like_weight": 0.25})
    assert p["effective_likes"] == 5.0 and abs(p["ramp"] - 0.1) < 1e-9
    assert p["stage"] == "warming"
    assert _rt.warm_progress(0, 0, character={"likes_threshold": 50})["stage"] == "cold"
    assert _rt.warm_progress(50, 0, character={"likes_threshold": 50})["stage"] == "warm"


# ---------------------------------------------------------------------------
# 3b. Replay-бенчмарк из веба: last / baseline / Δ
# ---------------------------------------------------------------------------

def test_replay_job_saves_last_baseline_and_delta(monkeypatch):
    from app.api import settings as _api_settings
    from app.services import replay_job as _rj
    from app.services import wave_replay as _wr

    db = _real_db()
    try:
        _CREATED["app_keys"].extend([_rj.KEY_LAST, _rj.KEY_BASE, _rj.KEY_RUN])
        calls = []

        def fake_run(db_, *, user_id=None, max_events=120000, top_k=50):
            calls.append((user_id, max_events, top_k))
            shift = 0.1 if len(calls) == 1 else 0.2
            return {
                "version": "test", "generated_at": "2026-12-29T10:00:00Z",
                "sessions_evaluated": 10, "users_evaluated": 2,
                "best_channel": "hybrid",
                "channels": {
                    "popularity": {"recall@10": 0.1, "recall@20": 0.2,
                                   "ndcg@10": 0.1},
                    "hybrid": {"recall@10": shift, "recall@20": 0.4,
                               "ndcg@10": shift},
                },
                "params": {"max_events": max_events, "top_k": top_k},
            }

        monkeypatch.setattr(_wr, "run_replay", fake_run)
        r1 = _rj.run_sync(db, max_events=500, top_k=20, save_baseline=True)
        assert calls[-1] == (None, 500, 20)
        assert "delta_vs_baseline" not in r1
        st = _rj.status(db)
        assert st["has_baseline"] is True
        assert st["last"]["channels"]["hybrid"]["recall@10"] == 0.1
        assert st["baseline"]["channels"]["hybrid"]["recall@10"] == 0.1

        r2 = _rj.run_sync(db, max_events=500, top_k=20)
        assert abs(r2["delta_vs_baseline"]["hybrid"]["recall@10"] - 0.1) < 1e-9
        st2 = _api_settings.heavy_replay_status(db)
        assert st2["ok"] is True and st2["running"] is False
        assert abs(st2["delta"]["hybrid"]["recall@10"] - 0.1) < 1e-9

        # API: синхронный запуск + baseline из последнего + сброс baseline.
        out = _api_settings.heavy_replay_run(
            {"sync": True, "max_events": 50, "top_k": 5,
             "save_baseline": True}, db)
        assert out["ok"] is True and out["result"]["channels"]["hybrid"]["recall@10"] == 0.2
        # max_events клампится снизу до 100, top_k — до 5
        assert calls[-1] == (None, 100, 5)
        _CREATED["app_keys"].append(_rj.KEY_BASE)
        b = _api_settings.heavy_replay_baseline({"clear": True}, db)
        assert b["ok"] is True and b["status"]["has_baseline"] is False
        # baseline из последнего прогона
        b2 = _api_settings.heavy_replay_baseline({}, db)
        assert b2["ok"] is True and b2["status"]["has_baseline"] is True
        # нет последнего прогона -> 400
        _rj._save(db, _rj.KEY_LAST, None)
        try:
            _api_settings.heavy_replay_baseline({}, db)
            raise AssertionError("expected 400 without last")
        except Exception as e:  # HTTPException
            assert getattr(e, "status_code", None) == 400
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Перелив: чистка осиротевших локальных artists/albums
# ---------------------------------------------------------------------------

def test_prune_orphan_local_catalog_after_merge():
    db = _real_db()
    try:
        srv = _new_server(db)
        u = _new_user(db, srv, "cat_u")
        # Локальный каталог: dartist:/dalbum: + локальный трек.
        db.add(Artist(server_id=srv.id, external_id="dartist:foo",
                      name="Local Foo"))
        db.add(Artist(server_id=srv.id, external_id="dartist:keep",
                      name="Local Starred"))
        db.add(Artist(server_id=srv.id, external_id="artist-nav",
                      name="Navidrome Artist"))
        db.add(Artist(server_id=srv.id, external_id="dartist:used",
                      name="Local Used"))
        db.add(Album(server_id=srv.id, external_id="dalbum:orphan",
                     title="Orphan", artist_external_id="dartist:foo"))
        db.add(Album(server_id=srv.id, external_id="dalbum:keep",
                     title="Starred Album", artist_external_id="dartist:keep"))
        db.add(Album(server_id=srv.id, external_id="album-nav",
                     title="Nav Album", artist_external_id="artist-nav"))
        db.flush()
        # Звёздочка защищает артиста.
        db.query(Artist).filter_by(external_id="dartist:keep").update(
            {"starred_at": datetime.utcnow()})
        # Используемый локальный артист и альбом (на него есть ссылка трека).
        t = _new_track(db, srv, "still here", artist="Used",
                       artist_ext="dartist:used", album_ext="dalbum:keep")
        db.commit()
        out = _dd.prune_orphan_local_catalog(db, server_id=srv.id)
        assert out["albums"] == 1
        # dartist:foo (его альбом удалён, ссылок нет) удалён; keep starred;
        # used держится треком; artist-nav не трогаем.
        left_a = {r.external_id for r in db.query(Artist).filter_by(
            server_id=srv.id).all()}
        left_al = {r.external_id for r in db.query(Album).filter_by(
            server_id=srv.id).all()}
        assert "dartist:foo" not in left_a
        assert "dartist:keep" in left_a
        assert "dartist:used" in left_a
        assert "artist-nav" in left_a
        assert "dalbum:orphan" not in left_al
        assert "dalbum:keep" in left_al and "album-nav" in left_al
    finally:
        db.close()
