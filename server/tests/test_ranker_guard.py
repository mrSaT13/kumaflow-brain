"""0.5.17.2: ранкер нельзя включить без обученной модели; запрос волны не
запускает обучение и не грузит CPU (мобильный таймаут 18с больше не ловит
локальный fallback из-за фонового фита)."""
from app.db.database import SessionLocal
from app.db.models import AppSetting
from app.services import ranker as _r


def test_ranker_enable_requires_model_and_apply_does_not_train():
    db = SessionLocal()
    old = None
    try:
        with _r._cache_lock:
            old = dict(_r._cache)
            _r._cache.update({"pipe": None, "at": 0.0, "none_at": 0.0,
                              "training": False})
        row = db.query(AppSetting).filter_by(key=_r.MODEL_BLOB_KEY).first()
        if row is not None:
            db.delete(row)
        db.flush()
        _r.set_flags(db, {"enabled": False})

        try:
            _r.set_flags(db, {"enabled": True})
            raise AssertionError("enable without model must be rejected")
        except ValueError as e:
            assert "not trained" in str(e)

        # Модель можно сохранить как общий blob — после этого включение разрешено.
        assert _r._save_model_blob(db, {"fake": True}) is True
        cur = _r.set_flags(db, {"enabled": True})
        assert cur["enabled"] is True
        st = _r.status(db)
        assert st["model_trained"] is True

        # apply не должен запускать обучение даже при отсутствии модели в памяти,
        # и не падает на несовместимом blob.
        with _r._cache_lock:
            _r._cache["pipe"] = None
        out = _r.apply(db, "u", [{"track_id": "x", "score": 1.0,
                                  "score_raw": 1.0, "comp": {}}])
        assert out[0]["score_raw"] == 1.0
        with _r._cache_lock:
            assert _r._cache["training"] is False
    finally:
        if old is not None:
            with _r._cache_lock:
                _r._cache.clear()
                _r._cache.update(old)
        try:
            db.rollback()
        except Exception:
            pass
        db.close()
