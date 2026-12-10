"""Read-only generated playlist baseline."""
import uuid as _uuid
from datetime import datetime, timedelta

from app.db import models
from app.db.database import SessionLocal
from app.services.playlist_eval import classify_kind, summarize_snapshots


def _snap(uid: str, kind: str, day: str, tracks: list[dict], *,
          name: str | None = None, comment: str = "") -> dict:
    return {"user_id": uid, "kind": kind, "day": day,
            "at": datetime.fromisoformat(day + "T12:00:00"),
            "name": name or f"{kind} · {day}", "comment": comment,
            "tracks": tracks, "track_id": None}


def _tracks(prefix: str, n: int = 30, artist_prefix: str | None = None,
            genre: str = "rock") -> list[dict]:
    return [
        {"track_id": f"{prefix}-{i}", "artist_name": f"{artist_prefix or prefix}-artist-{i}",
         "genre": genre, "title": f"T{i}"}
        for i in range(n)
    ]


def test_five_users_shared_library_different_tastes_cross_user_overlap():
    kinds = ["daily", "night", "sport", "forgotten", "discoveries"]
    snaps = []
    profiles = {}
    played = {}
    for u, kind in enumerate(kinds):
        uid = f"u{u}"
        user_kinds = kinds
    # Five users, shared library, but disjoint liked/played tastes.
    shared_library = _tracks("shared", 60)
    for i in range(5):
        uid = f"user-{i}"
        profiles[uid] = {"favorite_ids": [f"shared-{j}" for j in range(i * 5, i * 5 + 5)]}
        played[uid] = []
        snaps.append(_snap(uid, "daily", "2026-12-10", shared_library[i * 5:(i + 1) * 5]))
    # Force same shared-library scope but disjoint per-user outputs.
    report = summarize_snapshots(snaps, profiles=profiles, played=played)
    daily = report["kinds"]["daily"]
    assert report["n_users"] == 5
    assert daily["n_users"] == 5
    assert daily["avg_cross_user_jaccard_track"] == 0
    assert daily["avg_cross_user_jaccard_artist"] == 0


def test_identical_outputs_show_full_overlap():
    tracks = _tracks("same", 30, artist_prefix="same")
    snaps = [_snap(f"user-{i}", "daily", "2026-12-10", tracks, name="KumaFlow Daily · 2026-12-10") for i in range(5)]
    report = summarize_snapshots(snaps)
    daily = report["kinds"]["daily"]
    assert daily["avg_cross_user_jaccard_track"] == 1
    assert daily["avg_cross_user_jaccard_artist"] == 1
    assert daily["avg_cross_user_overlap_at_30"] == 1
    assert daily["name_template_rate"] == 1
    assert daily["comment_rate"] == 0


def test_within_user_repeat_across_days_and_comment_name():
    tracks = _tracks("x", 30, artist_prefix="x")
    snaps = [
        _snap("u", "night", "2026-12-01", tracks[:10], name="Ночь · 2026-12-01", comment="тихо"),
        _snap("u", "night", "2026-12-02", tracks[5:15], name="Ночь · мягкое", comment="почему"),
    ]
    report = summarize_snapshots(snaps)
    night = report["kinds"]["night"]
    assert night["within_user_repeat_vs_previous_track_rate"] == 1
    assert night["within_user_repeat_vs_any_prior_track_rate"] == 1
    assert night["comment_rate"] == 1
    assert night["name_template_rate"] == 1
    assert night["within_user_repeat_vs_previous_artist_rate"] == 1


def test_personalization_filters_and_liked():
    tracks = [
        {"track_id": "a", "artist_name": "A", "genre": "rock"},
        {"track_id": "b", "artist_name": "B", "genre": "jazz"},
    ]
    profiles = {"u": {"favorite_ids": ["a"], "disliked_ids": ["b"], "banned_artists": ["B"]}}
    played = {"u": [{"track_id": "a", "played_at": "2026-12-05T10:00:00"}]}
    snaps = [_snap("u", "daily", "2026-12-10", tracks)]
    report = summarize_snapshots(snaps, profiles=profiles, played=played)
    daily = report["kinds"]["daily"]
    assert daily["liked_track_rate"] == 0.5
    assert daily["disliked_or_banned_track_rate"] == 0.5
    assert daily["tracks_already_played_before_snapshot_7d_rate"] == 0.5
    assert daily["tracks_already_played_before_snapshot_30d_rate"] == 0.5


def test_classify_known_template_names():
    assert classify_kind("KumaFlow Daily · 2026-12-10") == "daily"
    assert classify_kind("Открытия недели · 2026-12-10") == "discoveries"
    assert classify_kind("Забытые любимые · 2026-12-10") == "forgotten"
    assert classify_kind("Ночь · 2026-12-10") == "night"
    assert classify_kind("Спорт · 2026-12-10") == "sport"
    assert classify_kind("Моя волна · 2026-12-10") == "my_wave"
    assert classify_kind("KumaFlow Mix") == "ai"
    assert classify_kind("Микс: русский рок") == "ai"


def test_db_evaluation_is_read_only():
    from app.services.playlist_eval import evaluate_generated_playlists

    db = SessionLocal()
    try:
        srv = db.query(models.MediaServer).first()
        if srv is None:
            srv = models.MediaServer(type="navidrome", name="t", url="http://x")
            db.add(srv); db.flush()
        user = models.MediaUser(server_id=srv.id, external_id="ple-u", username="ple-u")
        db.add(user); db.flush()
        created = datetime.utcnow() - timedelta(days=1)
        for i in range(3):
            t = models.Track(id=str(_uuid.uuid4()), server_id=srv.id,
                             external_id=f"ple-t{i}", title=f"PLE {i}", artist_name="A", genre="rock")
            db.add(t); db.flush()
            p = models.Playlist(id=str(_uuid.uuid4()), server_id=srv.id,
                                owner_user_id=user.id, name="KumaFlow Daily · 2026-12-10",
                                comment="", is_auto_generated=True,
                                generated_for_date=created, created_at=created)
            db.add(p); db.flush()
            db.add(models.PlaylistTrack(playlist_id=p.id, track_id=t.id, position=0))
        db.commit()

        before = {m.__name__: db.query(m).count() for m in
                  (models.Playlist, models.PlaylistTrack, models.RecommendationFeedback,
                   models.PlayEvent, models.PlayHistory, models.Favorite)}
        report = evaluate_generated_playlists(db, days=30, user_id=str(user.id))
        after = {m.__name__: db.query(m).count() for m in
                 (models.Playlist, models.PlaylistTrack, models.RecommendationFeedback,
                  models.PlayEvent, models.PlayHistory, models.Favorite)}
        assert report["ok"] is True
        assert report["read_only"] is True
        assert before == after
        assert report["kinds"].get("daily")
    finally:
        db.close()
