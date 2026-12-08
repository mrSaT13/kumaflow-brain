from app.api.status import recommendation_metrics
from app.db import SessionLocal


def test_recommendation_metrics_does_not_require_optional_fields_or_datetime_import():
    db = SessionLocal()
    try:
        result = recommendation_metrics(days=1, db=db)
    finally:
        db.close()

    assert result["ok"] is True
    assert result["since"]
