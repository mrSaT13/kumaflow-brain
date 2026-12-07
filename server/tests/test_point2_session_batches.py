from __future__ import annotations

import uuid

from app.db.database import SessionLocal
from app.db.models import MediaServer, MediaUser, PlayEvent, RecommendationFeedback, Track
from app.services import rec_feedback, taste, wave


def _seed(db, prefix="point2"):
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
        title="Point 2",
        artist_name="KumaFlow",
        genre="rock",
        duration_sec=200,
    )
    db.add_all([srv, user, track])
    db.commit()
    return user, track


def test_wave_continue_preserves_radio_session_batch_sequence():
    session = SessionLocal()
    user, track = _seed(session)
    try:
        served_count = rec_feedback.mark_served(
            session,
            str(user.id),
            [{
                "track_id": str(track.id),
                "score_raw": 0.5,
                "rank": 0,
                "rendered_position": 0,
            }],
            source="wave",
            radio_session_id="rad-test",
            batch_id="rad-test:batch-1",
            sequence=1,
            session_id="app-session",
            rendered_position=0,
        )
        assert served_count == 1
        row = session.query(RecommendationFeedback).filter_by(user_id=user.id).one()
        assert row.radio_session_id == "rad-test"
        assert row.batch_id == "rad-test:batch-1"
        assert row.sequence == 1
        assert row.rendered_position == 0

        result = wave.wave_continue(
            session,
            str(user.id),
            queue=[],
            count=1,
            radio_session_id="rad-test",
            batch_id="rad-test:batch-2",
            sequence=2,
        )
        assert result["radio_session_id"] == "rad-test"
        assert result["batch_id"] == "rad-test:batch-2"
        assert result["sequence"] == 2
        assert result["rendered_position"] is None
    finally:
        session.close()


def test_record_events_links_skip_to_radio_session_batch():
    session = SessionLocal()
    user, track = _seed(session, "point2events")
    try:
        assert rec_feedback.mark_served(
            session,
            str(user.id),
            [{"track_id": str(track.id), "score_raw": 0.8, "rank": 0}],
            source="wave",
            radio_session_id="rad-events",
            batch_id="rad-events:batch-1",
            sequence=1,
        ) == 1

        result = taste.record_events(
            session,
            str(user.id),
            [{
                "track_id": track.external_id,
                "action": "skip",
                "position_sec": 1,
                "listened_seconds": 2,
                "totalPlayedSeconds": 2,
                "radioSessionId": "rad-events",
                "batchId": "rad-events:batch-1",
                "batchSequence": 1,
                "renderedPosition": 0,
                "reason": "skip",
                "changeReason": "skip",
                "rebuildReason": "auto_refill",
                "eventId": "event-skip",
                "playId": "play-skip",
                "sessionId": "app-session",
            }],
        )
        assert result["stored"] == 1
        play_event = session.query(PlayEvent).filter_by(user_id=user.id).one()
        assert play_event.listened_seconds == 2
        assert play_event.radio_session_id == "rad-events"
        assert play_event.batch_id == "rad-events:batch-1"
        assert play_event.sequence == 1
        assert play_event.rendered_position == 0
        feedback = session.query(RecommendationFeedback).filter_by(user_id=user.id).one()
        assert feedback.radio_session_id == "rad-events"
        assert feedback.batch_id == "rad-events:batch-1"
        assert feedback.sequence == 1
        assert feedback.radio_session_id == "rad-events"
    finally:
        session.close()


def test_recent_events_keep_legacy_and_current_session_only():
    session = SessionLocal()
    user, track = _seed(session, "point2scope")
    try:
        base = {
            "track_id": track.external_id,
            "action": "replay",
            "position_sec": 0,
            "listened_seconds": 1,
        }
        legacy = dict(base, event_id="legacy")
        current = dict(base, event_id="current", radio_session_id="rad-current", batch_id="rad-current:batch-1", sequence=1)
        previous = dict(base, event_id="previous", radio_session_id="rad-previous", batch_id="rad-previous:batch-9", sequence=9)
        other = dict(base, event_id="other", radioSessionId="rad-other")

        applied = wave.apply_delta(
            session,
            str(user.id),
            [],
            [legacy, current, previous, other],
            radio_session_id="rad-current",
        )
        assert applied["events_applied"] == 2
        event_ids = {e.event_id for e in session.query(PlayEvent).filter_by(user_id=user.id).all()}
        assert event_ids == {"legacy", "current"}
    finally:
        session.close()
