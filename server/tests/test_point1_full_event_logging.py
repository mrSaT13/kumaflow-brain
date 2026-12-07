from __future__ import annotations

import uuid

from sqlalchemy import inspect

from app.db.models import MediaServer, MediaUser, PlayEvent, RecommendationFeedback, Track
from app.services import rec_feedback
from app.services import taste
from app.services import wave


def _seed(db, prefix="point1"):
    srv = MediaServer(
        id=str(uuid.uuid4()),
        type="navidrome",
        name=prefix,
        url=f"http://{prefix}.invalid",
        enabled=True,
    )
    user = MediaUser(
        id=str(uuid.uuid4()),
        server_id=srv.id,
        external_id=prefix,
        username=prefix,
    )
    track = Track(
        id=str(uuid.uuid4()),
        server_id=srv.id,
        external_id=f"{prefix}-track",
        title="Point 1",
        artist_name="KumaFlow",
        genre="rock",
        duration_sec=200,
    )
    db.add_all([srv, user, track])
    db.commit()
    return user, track


def test_rich_event_is_preserved_and_scrubbed(db=None):
    # `db` argument is intentionally not used; pytest injects nothing named db.
    from app.db.database import SessionLocal

    session = SessionLocal()
    try:
        user, track = _seed(session)
        result = taste.record_events(
            session,
            str(user.id),
            [
                {
                    "track_id": track.external_id,
                    "action": "skip",
                    "position_sec": 1,
                    "listened_seconds": 2,
                    "endPositionSeconds": 2,
                    "trackLengthSeconds": 200,
                    "timestamp": "2026-12-07T10:00:00Z",
                    "reason": "not for me",
                    "changeReason": "skip",
                    "sessionId": "session-1",
                    "radioSessionId": "radio-1",
                    "batchId": "batch-1",
                    "eventId": "event-1",
                    "playId": "play-1",
                    "source": "embedded-radio",
                    "context": "my-wave",
                    "contextItem": "user-onyourwave",
                    "from": "player",
                    "idForFrom": "user-onyourwave_settingDiversity:favorite",
                    "playbackSpeed": 1.0,
                    "seek": False,
                    "pause": False,
                    "fromCache": False,
                    "isRestored": False,
                    "settings": {"settingDiversity": "favorite"},
                    "renderedPosition": 3,
                    "rebuildReason": "settings_change",
                    "Authorization": "Bearer should-not-persist",
                    "Cookie": "secret-cookie",
                    "downloadInfo": {"key": "secret-key", "url": "https://signed.invalid"},
                }
            ],
        )
        assert result["stored"] == 1
        event = session.query(PlayEvent).filter_by(user_id=user.id).one()
        assert event.listened_seconds == 2
        assert event.end_position_sec == 2
        assert event.track_duration_sec == 200
        assert event.event_id == "event-1"
        assert event.play_id == "play-1"
        assert event.session_id == "session-1"
        assert event.radio_session_id == "radio-1"
        assert event.batch_id == "batch-1"
        assert event.reason == "not for me"
        assert event.change_reason == "skip"
        assert event.event_source == "embedded-radio"
        assert event.context == "my-wave"
        assert event.context_item == "user-onyourwave"
        assert event.event_from == "player"
        assert event.id_for_from == "user-onyourwave_settingDiversity:favorite"
        assert event.settings_snapshot == {"settingDiversity": "favorite"}
        assert event.event_timestamp is not None
        raw = event.event_data or {}
        assert raw["playbackSpeed"] == 1.0
        assert raw["renderedPosition"] == 3
        assert raw["rebuildReason"] == "settings_change"
        assert "Authorization" not in raw
        assert "Cookie" not in raw
        nested = raw.get("downloadInfo") or {}
        assert "key" not in nested
        assert "url" not in nested

        # No recommendation was marked served; rec_feedback safely returns without creating one.
        assert session.query(RecommendationFeedback).filter_by(user_id=user.id).first() is None
    finally:
        session.close()


def test_listened_seconds_beats_integer_position_and_old_events_still_work():
    assert rec_feedback.classify_outcome("skip", position_sec=120, duration_sec=200) == "skipped"
    assert rec_feedback.classify_outcome("skip", position_sec=120, duration_sec=200, listened_seconds=2) == "early_skip"
    assert rec_feedback.classify_outcome("skip", position_sec=2, duration_sec=200, listened_seconds=120) == "skipped"

    assert taste.action_reward("skip", pos=120) == -2.0
    assert taste.action_reward("skip", pos=120, listened_seconds=2) == -5.0
    assert taste.action_reward("skip", pos=2, listened_seconds=120) == -2.0


def test_record_events_links_recommendation_and_uses_listened_seconds():
    from app.db.database import SessionLocal

    session = SessionLocal()
    try:
        user, track = _seed(session, "point1rec")
        assert rec_feedback.mark_served(
            session,
            str(user.id),
            [
                {
                    "track_id": str(track.id),
                    "score": 0.4,
                    "score_raw": 0.4,
                    "reason": "Similar to what you love",
                    "reason_code": "audio",
                    "rank": 0,
                    "comp": {"audio": 0.9},
                    "duration_sec": 200,
                }
            ],
            source="wave",
        ) == 1

        taste.record_events(
            session,
            str(user.id),
            [
                {
                    "track_id": track.external_id,
                    "action": "skip",
                    "position_sec": 120,
                    "listened_seconds": 2,
                    "trackDurationSeconds": 200,
                    "sessionId": "session-2",
                    "radioSessionId": "radio-2",
                    "batchId": "batch-2",
                    "eventId": "event-2",
                    "playId": "play-2",
                    "renderedPosition": 0,
                    "rebuildReason": "settings_change",
                    "idForFrom": "user-onyourwave",
                    "settingsSnapshot": {"settingMoodEnergy": "fun"},
                    "changeReason": "skip",
                }
            ],
        )
        play = session.query(PlayEvent).filter_by(user_id=user.id).one()
        assert play.listened_seconds == 2
        feedback = session.query(RecommendationFeedback).filter_by(user_id=user.id).one()
        assert feedback.outcome == "early_skip"  # accurate listened_seconds wins over position_sec
        assert feedback.listened_seconds == 2
        assert feedback.end_position_sec is None
        assert feedback.track_duration_sec == 200
        assert feedback.session_id == "session-2"
        assert feedback.radio_session_id == "radio-2"
        assert feedback.batch_id == "batch-2"
        assert feedback.event_id == "event-2"
        assert feedback.play_id == "play-2"
        assert feedback.rendered_position == 0
        assert feedback.rebuild_reason == "settings_change"
        assert feedback.id_for_from == "user-onyourwave"
        assert feedback.settings_snapshot == {"settingMoodEnergy": "fun"}
        assert feedback.change_reason == "skip"
        assert feedback.score_breakdown == {"audio": 0.9}
        assert feedback.reason_code == "audio" or feedback.reason_code is None
    finally:
        session.close()


def test_mark_served_and_apply_delta_preserve_additive_fields():
    from app.db.database import SessionLocal

    session = SessionLocal()
    try:
        user, track = _seed(session, "point1wave")
        rec_feedback.mark_served(
            session,
            str(user.id),
            [{"track_id": str(track.id), "score": 0.8, "rank": 4}],
            source="wave",
            session_id="session-3",
            radio_session_id="radio-3",
            batch_id="batch-3",
            rendered_position=4,
            settings_snapshot={"mood": "calm"},
            rebuild_reason="settings_change",
            id_for_from="user-onyourwave",
        )
        feedback = session.query(RecommendationFeedback).filter_by(user_id=user.id).one()
        assert feedback.session_id == "session-3"
        assert feedback.radio_session_id == "radio-3"
        assert feedback.batch_id == "batch-3"
        assert feedback.rendered_position == 4
        assert feedback.settings_snapshot == {"mood": "calm"}
        assert feedback.rebuild_reason == "settings_change"
        assert feedback.id_for_from == "user-onyourwave"

        session.query(PlayEvent).filter_by(user_id=user.id).delete()
        session.query(RecommendationFeedback).filter_by(user_id=user.id).delete()
        session.commit()

        wave.apply_delta(
            session,
            str(user.id),
            None,
            [
                {
                    "track_id": track.external_id,
                    "action": "skip",
                    "position_sec": 1,
                    "listenedSeconds": 3,
                    "sessionId": "session-4",
                    "batchId": "batch-4",
                    "reason": "skip",
                }
            ],
        )
        event = session.query(PlayEvent).filter_by(user_id=user.id).one()
        assert event.listened_seconds == 3
        assert event.session_id == "session-4"
        assert event.batch_id == "batch-4"
        assert event.reason == "skip"
    finally:
        session.close()


def test_schema_patch_columns_registered():
    from app.db.database import engine

    columns = {column["name"] for column in inspect(engine).get_columns("play_events")}
    recommendation_columns = {column["name"] for column in inspect(engine).get_columns("recommendation_feedback")}
    assert {"listened_seconds", "end_position_sec", "track_duration_sec", "event_data"} <= columns
    assert {"session_id", "batch_id", "settings_snapshot"} <= columns
    assert {"session_id", "batch_id", "score_breakdown", "rendered_position"} <= recommendation_columns


def test_ensure_columns_upgrades_existing_database():
    from sqlalchemy import create_engine, text

    from app.db.schema_patch import ensure_columns

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE play_events (id VARCHAR(36) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE recommendation_feedback (id VARCHAR(36) PRIMARY KEY)"))

    added = set(ensure_columns(engine))
    assert "play_events.listened_seconds" in added
    assert "play_events.event_data" in added
    assert "recommendation_feedback.score_breakdown" in added
    assert "recommendation_feedback.rendered_position" in added

    # Idempotent on second startup.
    assert ensure_columns(engine) == []
