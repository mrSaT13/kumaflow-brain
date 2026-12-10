"""Read-only baseline evaluation for generated playlists.

No DB mutations, no `rec_feedback`, no `rerank_pool`, no generated playlist
replacement, no LLM, no Navidrome, no player-client changes.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import combinations
from typing import Any, Iterable

KIND_ALIASES = {
    "kumaflow daily": "daily", "kuma daily": "daily", "daily": "daily",
    "плейлист дня": "daily",
    "открытия недели": "discoveries", "открытия": "discoveries",
    "discoveries": "discoveries", "weekly discovery": "discoveries",
    "weekly": "weekly",
    "забытые любимые": "forgotten", "forgotten": "forgotten",
    "missedlikes": "missed_likes", "missed likes": "missed_likes",
    "missed_likes": "missed_likes", "тайник": "missed_likes",
    "ночь": "night", "night": "night",
    "спорт": "sport", "sport": "sport",
    "моя волна": "my_wave", "my wave": "my_wave", "my_wave": "my_wave",
    "kumaflow mix": "ai", "ai mix": "ai", "ai-generate": "ai",
    "ai": "ai", "mix": "ai", "микс": "ai",
    "origin": "origin", "capsule": "origin", "капсула": "origin",
    "neverheard": "never_heard", "never heard": "never_heard",
    "never_heard": "never_heard", "дежавю": "never_heard",
    "recenttracks": "recent_tracks", "recent tracks": "recent_tracks",
    "recent_tracks": "recent_tracks", "премьера": "recent_tracks",
}

TEMPLATE_NAME_MARKERS = (
    "kumaflow daily ·", "kumaflow daily", "kuma daily ·", "kuma daily",
    "открытия недели ·", "открытия ·", "забытые любимые ·",
    "ночь ·", "спорт ·", "моя волна ·", "kumaflow mix", "ai mix",
    "микс",
)

OUTCOMES = (
    "played", "early_skip", "skipped", "completed", "abandoned",
    "liked", "disliked", "recovered", "rejected", "replayed",
)


def _slug(text: str | None, fallback: str = "unknown") -> str:
    s = str(text or "").strip().lower().replace("ё", "е")
    return s or fallback


def classify_kind(playlist_name: str | None, source: str | None = None) -> str:
    """Best effort; `Playlist.generated_playlist_type` is absent."""
    if source:
        src = _slug(source)
        if src in KIND_ALIASES:
            return KIND_ALIASES[src]
    name = _slug(playlist_name)
    for marker in sorted(KIND_ALIASES, key=len, reverse=True):
        if marker and marker in name:
            return KIND_ALIASES[marker]
    if name.startswith("микс:"):
        return "ai"
    return "other"


def _name_style(name: str | None) -> str:
    s = _slug(name)
    if s.startswith("микс:"):
        return "query_template"
    if any(m in s for m in TEMPLATE_NAME_MARKERS):
        return "template"
    return "personalized_or_custom"


def _rate(values: Iterable[bool]) -> float | None:
    vals = list(values)
    return round(sum(1 for v in vals if v) / len(vals), 4) if vals else None


def _mean(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _ids(values: Iterable[Any]) -> set[str]:
    return {str(v) for v in values if v is not None and str(v)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return round(len(a & b) / len(a | b), 4)


def _overlap_at(a: list[str], b: list[str], k: int) -> float:
    if k <= 0:
        return 0.0
    left = [x for x in a[:k] if x]
    if not left:
        return 0.0
    right = _ids(b)
    return round(sum(1 for x in left if x in right) / len(left), 4)


def _unique_repeat_rate(values: list[str]) -> float:
    vals = [v for v in values if v]
    return round(1.0 - len(set(vals)) / len(vals), 4) if vals else 0.0


def _track_ids(s: dict[str, Any]) -> list[str]:
    return [str(t.get("track_id") or "") for t in s.get("tracks") or [] if t.get("track_id")]


def _artist_ids(s: dict[str, Any]) -> list[str]:
    return [str(t.get("artist_name") or "unknown") for t in s.get("tracks") or []]


def _genre_ids(s: dict[str, Any]) -> list[str]:
    return [str(t.get("genre") or "unknown") for t in s.get("tracks") or []]


def _snapshot_at(snapshot: dict[str, Any]) -> datetime:
    raw = snapshot.get("at") or snapshot.get("created_at") or snapshot.get("generated_for_date")
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            pass
    return datetime.min


def _snapshot_day(s: dict[str, Any]) -> str:
    if s.get("day"):
        return str(s["day"])[:10]
    at = _snapshot_at(s)
    return at.date().isoformat() if at != datetime.min else "unknown"


def _snapshot_dt(value: Any) -> datetime:
    return _snapshot_at({"created_at": value})


def _cross_user(snapshots: list[dict[str, Any]], kind: str, n: int = 30) -> dict[str, Any]:
    by_day: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for s in snapshots:
        if s.get("kind") == kind:
            by_day[_snapshot_day(s)][str(s.get("user_id") or "unknown")].append(s)

    per_day, jt_all, ja_all, a5, a10, a30 = [], [], [], [], [], []
    for day, users_map in sorted(by_day.items()):
        tracks: dict[str, list[str]] = {}
        artists: dict[str, list[str]] = {}
        for uid, ss in users_map.items():
            ids, arts = [], []
            for s in ss:
                ids.extend(_track_ids(s))
                arts.extend(_artist_ids(s))
            tracks[uid] = ids[:n]
            artists[uid] = arts[:n]
        pairs = list(combinations(sorted(tracks), 2))
        if not pairs:
            continue
        jt = [_jaccard(set(tracks[a]), set(tracks[b])) for a, b in pairs]
        ja = [_jaccard(set(artists[a]), set(artists[b])) for a, b in pairs]
        o5 = [_overlap_at(tracks[a], tracks[b], 5) for a, b in pairs]
        o10 = [_overlap_at(tracks[a], tracks[b], 10) for a, b in pairs]
        o30 = [_overlap_at(tracks[a], tracks[b], 30) for a, b in pairs]
        per_day.append({
            "day": day, "n_users": len(tracks), "n_pairs": len(pairs),
            "avg_jaccard_track": _mean(jt), "avg_jaccard_artist": _mean(ja),
            "avg_overlap_at_5": _mean(o5), "avg_overlap_at_10": _mean(o10),
            "avg_overlap_at_30": _mean(o30),
        })
        jt_all.extend(jt); ja_all.extend(ja); a5.extend(o5); a10.extend(o10); a30.extend(o30)
    return {
        "avg_cross_user_jaccard_track": _mean(jt_all),
        "avg_cross_user_jaccard_artist": _mean(ja_all),
        "avg_cross_user_overlap_at_5": _mean(a5),
        "avg_cross_user_overlap_at_10": _mean(a10),
        "avg_cross_user_overlap_at_30": _mean(a30),
        "cross_user_days": per_day,
    }


def _within_user(snapshots: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in snapshots:
        if s.get("kind") == kind:
            by_user[str(s.get("user_id") or "unknown")].append(s)

    repeat_prev_track, repeat_prev_artist, repeat_any_track = [], [], []
    track_rates, artist_rates, genre_rates, cap_violations = [], [], [], []
    for _, ss in by_user.items():
        ss.sort(key=_snapshot_at)
        seen: set[str] = set()
        prev_tracks: set[str] = set()
        prev_artists: set[str] = set()
        for s in ss:
            tracks = _track_ids(s)
            artists = _artist_ids(s)
            genres = _genre_ids(s)
            cur_tracks = set(tracks)
            cur_artists = set(artists)
            if prev_tracks:
                repeat_prev_track.append(bool(cur_tracks & prev_tracks))
                repeat_prev_artist.append(bool(cur_artists & prev_artists))
                repeat_any_track.append(bool(cur_tracks & seen))
            track_rates.append(_unique_repeat_rate(tracks))
            artist_rates.append(_unique_repeat_rate(artists))
            genre_rates.append(_unique_repeat_rate(genres))
            counts = Counter(a for a in artists if a != "unknown")
            cap_violations.append(any(v > 2 for v in counts.values()))
            seen |= cur_tracks
            prev_tracks = cur_tracks
            prev_artists = cur_artists
    return {
        "within_user_repeat_vs_previous_track_rate": _rate(repeat_prev_track),
        "within_user_repeat_vs_previous_artist_rate": _rate(repeat_prev_artist),
        "within_user_repeat_vs_any_prior_track_rate": _rate(repeat_any_track),
        "within_user_cross_day_repeat_rate": _rate(repeat_prev_track),
        "track_repeat_rate_per_playlist": _mean(track_rates),
        "artist_repeat_rate_per_playlist": _mean(artist_rates),
        "genre_repeat_rate_per_playlist": _mean(genre_rates),
        "artist_cap_violation_rate_per_playlist": _rate(cap_violations),
    }


def _personalization(ks: list[dict[str, Any]], profiles: dict[str, dict[str, Any]],
                     played: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    recently7, recently30, ever_played, liked, disliked_or_banned = [], [], [], [], []
    for s in ks:
        uid = str(s.get("user_id") or "")
        at = _snapshot_at(s)
        prof = profiles.get(uid) or {}
        favorite_ids = _ids(prof.get("favorite_ids") or [])
        disliked_ids = _ids(prof.get("disliked_ids") or [])
        banned_artists = {_slug(a) for a in prof.get("banned_artists") or []}
        plays = played.get(uid) or []
        plays_before: list[dict[str, Any]] = []
        for p in plays:
            when = _snapshot_dt(p.get("played_at") or p.get("created_at"))
            if when == datetime.min or at == datetime.min or when <= at:
                plays_before.append(p)
        for t in s.get("tracks") or []:
            tid = str(t.get("track_id") or "")
            artist = _slug(t.get("artist_name"))
            matching_plays = [p for p in plays_before if str(p.get("track_id") or "") == tid]
            played_at = [_snapshot_dt(p.get("played_at") or p.get("created_at")) for p in matching_plays]
            played_at = [x for x in played_at if x != datetime.min]
            ever_played.append(bool(played_at))
            recently7.append(any(0 <= (at - x).total_seconds() <= 7 * 86400 for x in played_at))
            recently30.append(any(0 <= (at - x).total_seconds() <= 30 * 86400 for x in played_at))
            liked.append(tid in favorite_ids)
            disliked_or_banned.append(tid in disliked_ids or artist in banned_artists)
    return {
        "tracks_already_played_before_snapshot_7d_rate": _rate(recently7),
        "tracks_already_played_before_snapshot_30d_rate": _rate(recently30),
        "tracks_already_played_before_snapshot_ever_rate": _rate(ever_played),
        "liked_track_rate": _rate(liked),
        "disliked_or_banned_track_rate": _rate(disliked_or_banned),
    }


def summarize_snapshots(snapshots: list[dict[str, Any]], *,
                        profiles: dict[str, dict[str, Any]] | None = None,
                        played: dict[str, list[dict[str, Any]]] | None = None,
                        outcomes: list[dict[str, Any]] | None = None,
                        n: int = 30) -> dict[str, Any]:
    """Pure evaluation; no DB or external calls."""
    profiles = profiles or {}
    played = played or {}
    outcomes = outcomes or []
    snapshots = [dict(s, kind=s.get("kind") or classify_kind(s.get("name"))) for s in snapshots]
    users = {str(s.get("user_id") or "unknown") for s in snapshots}
    kinds_seen = sorted({str(s.get("kind") or "unknown") for s in snapshots})
    kinds_out: dict[str, Any] = {}

    for kind in kinds_seen:
        ks = [s for s in snapshots if s.get("kind") == kind]
        kind_users = {str(s.get("user_id") or "unknown") for s in ks}
        kind_tracks = [t for s in ks for t in (s.get("tracks") or [])]
        kinds_out[kind] = {
            "n_users": len(kind_users),
            "n_snapshots": len(ks),
            "n_tracks": len(kind_tracks),
            "comment_rate": _rate(bool(str(s.get("comment") or "").strip()) for s in ks),
            "name_template_rate": _rate(_name_style(s.get("name")) == "template" for s in ks),
            "name_personalized_or_custom_rate": _rate(_name_style(s.get("name")) == "personalized_or_custom" for s in ks),
            **_cross_user(snapshots, kind, n=n),
            **_within_user(snapshots, kind),
            **_personalization(ks, profiles, played),
        }

    per_user_outcomes: dict[str, Counter] = defaultdict(Counter)
    per_source_outcomes: dict[str, Counter] = defaultdict(Counter)
    per_source_served = Counter()
    per_source_confirmed = Counter()
    evidence = Counter()
    for row in outcomes:
        source = str(row.get("source") or "unknown")
        outcome = str(row.get("outcome") or "no_signal")
        uid = str(row.get("user_id") or "unknown")
        per_user_outcomes[uid][outcome] += 1
        per_source_outcomes[source][outcome] += 1
        per_source_served[source] += 1
        if outcome != "no_signal":
            per_source_confirmed[source] += 1
        if row.get("score_breakdown"):
            evidence["score_breakdown"] += 1
        if row.get("score_raw") is not None or row.get("score") is not None:
            evidence["score_raw_or_score"] += 1
        if row.get("reason"):
            evidence["reason"] += 1
        if row.get("reason_code"):
            evidence["reason_code"] += 1
        if row.get("settings_snapshot"):
            evidence["settings_snapshot"] += 1
        if row.get("id_for_from"):
            evidence["id_for_from"] += 1

    return {
        "ok": True, "read_only": True,
        "n_users": len(users), "n_snapshots": len(snapshots),
        "n_tracks": sum(len(s.get("tracks") or []) for s in snapshots),
        "kinds": kinds_out,
        "outcomes": {
            "n_rows": len(outcomes),
            "by_outcome": dict(Counter(str(o.get("outcome") or "no_signal") for o in outcomes)),
            "by_source": {k: dict(v) for k, v in per_source_outcomes.items()},
            "confirmed_rate_by_source": {
                k: round(per_source_confirmed.get(k, 0) / v, 4)
                for k, v in per_source_served.items() if v
            },
            "per_user": {k: dict(v) for k, v in per_user_outcomes.items()},
            "evidence": dict(evidence),
            "known_outcomes": list(OUTCOMES),
        },
        "notes": [
            "kind inference is approximate because Playlist.generated_playlist_type is absent",
            "name_style heuristics are not proof of LLM vs template origin",
            "cold_start/fallback share cannot be inferred reliably from persisted playlists",
            "rec_feedback has no per-kind `kind` column; outcomes are grouped by source/reason",
        ],
    }


def _snapshot(db, p) -> dict[str, Any]:
    from app.db.models import PlaylistTrack, Track

    pid = str(p.id)
    pos = (db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pid)
           .order_by(PlaylistTrack.position.asc()).all())
    ids = [str(x.track_id) for x in pos if x.track_id]
    meta = {str(t.id): t for t in db.query(Track).filter(Track.id.in_(ids)).all()} if ids else {}
    tracks = []
    for item in pos:
        tid = str(item.track_id or "")
        t = meta.get(tid)
        tracks.append({
            "track_id": tid,
            "title": getattr(t, "title", None),
            "artist_name": getattr(t, "artist_name", None) or "unknown",
            "genre": getattr(t, "genre", None) or "unknown",
            "album_name": getattr(t, "album_name", None),
            "duration_sec": getattr(t, "duration_sec", None),
        })
    at = p.created_at or p.generated_for_date or datetime.utcnow()
    generated = p.generated_for_date or p.created_at or at
    return {
        "playlist_id": pid, "user_id": str(p.owner_user_id or ""),
        "kind": classify_kind(p.name), "day": generated.date().isoformat(),
        "at": at, "created_at": p.created_at.isoformat() if p.created_at else None,
        "name": p.name or "", "comment": p.comment or "",
        "is_auto_generated": bool(p.is_auto_generated), "tracks": tracks,
    }


def evaluate_generated_playlists(db, *, days: int = 30, user_id: str | None = None,
                                 kind: str | None = None, include_non_auto: bool = False,
                                 n: int = 30, limit: int = 5000) -> dict[str, Any]:
    """Read-only evaluation over existing `Playlist` snapshots."""
    from app.db.models import (ArtistBan, Favorite, PlayHistory, Playlist,
                               RecommendationFeedback, TrackDislike, WaveSettings)

    since = datetime.utcnow() - timedelta(days=max(1, int(days or 30)))
    q = db.query(Playlist).filter(Playlist.created_at >= since)
    if not include_non_auto:
        q = q.filter(Playlist.is_auto_generated.is_(True))
    if user_id:
        q = q.filter(Playlist.owner_user_id == str(user_id))
    rows = q.order_by(Playlist.created_at.desc()).limit(max(1, min(20000, int(limit or 5000)))).all()
    snapshots = [_snapshot(db, p) for p in rows]
    if kind:
        snapshots = [s for s in snapshots if s.get("kind") == kind]
    user_ids = sorted({s["user_id"] for s in snapshots if s.get("user_id")})

    profiles: dict[str, dict[str, Any]] = {}
    played: dict[str, list[dict[str, Any]]] = {}
    for uid in user_ids:
        favorite_ids = {str(r.track_id) for r in db.query(Favorite.track_id).filter(Favorite.user_id == uid).all() if r.track_id}
        disliked_ids = {str(r.track_id) for r in db.query(TrackDislike.track_id).filter(TrackDislike.user_id == uid).all() if r.track_id}
        banned_artists = {_slug(r.artist_name) for r in db.query(ArtistBan.artist_name).filter(ArtistBan.user_id == uid).all() if r.artist_name}
        history = db.query(PlayHistory).filter(PlayHistory.user_id == uid).all()
        rec_count = db.query(RecommendationFeedback.id).filter(RecommendationFeedback.user_id == uid).count()
        ws = db.query(WaveSettings).filter(WaveSettings.user_id == uid).first()
        profiles[uid] = {
            "favorite_ids": sorted(favorite_ids), "disliked_ids": sorted(disliked_ids),
            "banned_artists": sorted(banned_artists), "history_count": len(history),
            "unique_tracks": len({str(h.track_id) for h in history if h.track_id}),
            "rec_feedback_count": int(rec_count or 0),
            "wave_settings": dict(getattr(ws, "settings", None) or {}),
            "wave_settings_version": int(getattr(ws, "version", 1) or 1) if ws else None,
        }
        played[uid] = [
            {"track_id": str(h.track_id), "played_at": h.played_at.isoformat() if h.played_at else None}
            for h in history if h.track_id and h.played_at
        ]

    outcome_q = db.query(RecommendationFeedback).filter(RecommendationFeedback.served_at >= since)
    if user_id:
        outcome_q = outcome_q.filter(RecommendationFeedback.user_id == str(user_id))
    outcomes = [{
        "user_id": str(r.user_id), "source": r.source, "kind": classify_kind(r.source, r.source),
        "outcome": r.outcome or "no_signal", "reason": r.reason, "reason_code": r.reason_code,
        "score": r.score, "score_raw": r.score, "score_breakdown": r.score_breakdown,
        "settings_snapshot": r.settings_snapshot, "rebuild_reason": r.rebuild_reason,
        "id_for_from": r.id_for_from,
    } for r in outcome_q.all()]

    report = summarize_snapshots(snapshots, profiles=profiles, played=played, outcomes=outcomes, n=n)
    report["window_days"] = max(1, int(days or 30))
    report["filters"] = {"user_id": user_id, "kind": kind, "include_non_auto": bool(include_non_auto),
                         "limit": max(1, int(limit or 5000))}

    try:
        from app.db.models import Track, TrackEmbedding, TrackFeatures

        n_tracks = int(db.query(Track.id).count() or 0)
        n_feat = int(db.query(TrackFeatures.track_id).count() or 0)
        n_clap = int(db.query(TrackEmbedding).filter(TrackEmbedding.model == "clap_text").count() or 0)
        report["library"] = {"tracks": n_tracks, "track_features": n_feat,
                             "track_features_rate": round(n_feat / n_tracks, 4) if n_tracks else None,
                             "clap_text": n_clap, "clap_text_rate": round(n_clap / n_tracks, 4) if n_tracks else None}
    except Exception as e:  # noqa: BLE001
        report["library_error"] = str(e)[:200]
    report["user_profiles"] = profiles
    return report


def _main() -> None:
    import argparse
    from app.db.database import SessionLocal

    parser = argparse.ArgumentParser(description="Read-only generated playlist baseline")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--user-id")
    parser.add_argument("--kind")
    parser.add_argument("--include-non-auto", action="store_true")
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--limit", type=int, default=5000)
    args = parser.parse_args()

    db = SessionLocal()
    try:
        report = evaluate_generated_playlists(
            db, days=args.days, user_id=args.user_id, kind=args.kind,
            include_non_auto=args.include_non_auto, n=args.n, limit=args.limit,
        )
    finally:
        db.close()
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    _main()
