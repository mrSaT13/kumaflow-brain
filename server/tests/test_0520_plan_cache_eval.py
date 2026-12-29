"""0.5.20: фоновый «Показать план», кэш тяжёлых read-only отчётов, wave-eval."""
from datetime import datetime

from app.api import library as lib_api
from app.api import scan as scan_api
from app.db.database import SessionLocal
from app.db.models import AppSetting, MediaServer, ScanLog, ScanRun, Track
from app.services import dedup as dedup_svc
from app.services import wave_eval_job as wej
from app.workers import tasks


def test_background_plan_job_saves_result_and_progress(monkeypatch):
    session = SessionLocal()
    sid = "srv-plan-bg"
    rid = "run-plan-bg"
    session.add(MediaServer(id=sid, type="navidrome", name="N", url="http://music.invalid", enabled=True))
    session.add(ScanRun(id=rid, server_id=sid, phase="recanonicalize_plan", status="running",
                        total_items=4, processed_items=0))
    session.commit()

    calls = []
    fake_plan = {
        "dry_run": True, "groups": 2, "recannonicalize": 0, "drop_local": 1, "same_file": 1,
        "tracks_to_merge": 3, "features_to_move": 1, "by_tier": {"exact_meta": 1}, "needs_review": 0,
        "review_sample": [], "local_orphans": 0, "unmatchable": 0, "unmatchable_samples": [],
        "plan": [{"title": "A"}, {"title": "B"}], "note": "n",
    }

    def fake_recannonicalize(db, dry_run=True, limit_groups=10000, progress=None, should_stop=None):
        calls.append({"dry_run": dry_run})
        assert dry_run is True
        progress("candidates", 0, 1)
        progress("plan", 0, 10)
        progress("done", 2, 2)
        assert should_stop is not None and should_stop() is False
        return fake_plan

    monkeypatch.setattr(dedup_svc, "recannonicalize", fake_recannonicalize)
    res = tasks.recannonicalize_job(rid, dry_run=True)

    assert res["status"] == "success" and res["groups"] == 2
    assert calls == [{"dry_run": True}]
    session.expire_all()
    run = session.get(ScanRun, rid)
    assert run.status == "success" and run.finished_at is not None
    assert run.total_items == 4 and run.processed_items == 4
    assert (run.metadata_extra or {}).get("dry_run") is True
    saved = (run.metadata_extra or {}).get("result") or {}
    assert saved.get("dry_run") is True and saved.get("groups") == 2
    assert len(saved.get("plan") or []) == 2
    logs = [l.message for l in session.query(ScanLog).filter_by(run_id=rid).all()]
    assert any("План готов: групп 2" in m for m in logs)
    # Фаза плана — read-only, в «Продолжить» не попадает и имеет свой таймаут.
    fn, timeout, base = scan_api._phase_spec("recanonicalize_plan")
    assert fn is tasks.recannonicalize_job and base == {"dry_run": True} and timeout == 3600
    assert "recanonicalize_plan" not in scan_api.RESUMABLE_PHASES


def test_background_plan_job_stopped(monkeypatch):
    session = SessionLocal()
    sid = "srv-plan-stop"
    rid = "run-plan-stop"
    session.add(MediaServer(id=sid, type="navidrome", name="N", url="http://music.invalid", enabled=True))
    session.add(ScanRun(id=rid, server_id=sid, phase="recanonicalize_plan", status="running"))
    session.commit()

    def fake_recannonicalize(db, dry_run=True, limit_groups=10000, progress=None, should_stop=None):
        return {"dry_run": True, "stopped": True, "groups": 0, "tracks_to_merge": 0}

    monkeypatch.setattr(dedup_svc, "recannonicalize", fake_recannonicalize)
    res = tasks.recannonicalize_job(rid, dry_run=True)
    assert res["status"] == "partial"
    session.expire_all()
    assert session.get(ScanRun, rid).status == "partial"


def test_dedup_dry_run_reports_stages_and_honours_stop():
    session = SessionLocal()
    stages = []
    res = dedup_svc.recannonicalize(session, dry_run=True,
                                    progress=lambda st, d, t: stages.append(st))
    assert res["dry_run"] is True and res["groups"] == 0
    assert stages[:1] == ["candidates"] and stages[-1] == "done"
    assert "paths" in stages

    stopped = dedup_svc.recannonicalize(session, dry_run=True, should_stop=lambda: True)
    assert stopped.get("dry_run") is True and stopped.get("stopped") is True
    assert stopped.get("tracks_to_merge") == 0


def test_overview_cached_and_invalidated():
    session = SessionLocal()
    # другие тесты в этом же процессе могли оставить закоммиченные строки
    session.query(Track).delete(synchronize_session=False)
    session.query(AppSetting).filter(AppSetting.key.like("lib_snapshot:%")).delete(synchronize_session=False)
    session.commit()
    sid = "srv-overview-cache"
    session.add(MediaServer(id=sid, type="navidrome", name="N", url="http://music.invalid", enabled=True))
    session.add(Track(id="tr-cache-0000000000000000000000001", server_id=sid, external_id="cache-1",
                      title="T", artist_name="A", duration_sec=100))
    session.commit()
    lib_api.invalidate_read_caches()
    try:
        first = lib_api.overview(session)
        assert first["tracks"] == 1
        session.add(Track(id="tr-cache-0000000000000000000000002", server_id=sid, external_id="cache-2",
                          title="T2", artist_name="A", duration_sec=100))
        session.commit()
        again = lib_api.overview(session)
        assert again["tracks"] == 1  # из TTL-кэша / снимка
        lib_api.invalidate_read_caches("overview")
        from app.services import library_snapshot as _ls
        _ls.invalidate_snapshots(session, "overview")
        fresh = lib_api.overview(session)
        assert fresh["tracks"] == 2
        assert "snapshot_at" in fresh and "snapshot_age_sec" in fresh
        # Второй вызов после снимка не пересчитывает (возраст обновляется, данные те же).
        session.add(Track(id="tr-cache-0000000000000000000000003", server_id=sid, external_id="cache-3",
                          title="T3", artist_name="A", duration_sec=100))
        session.commit()
        cached_snap = lib_api.overview(session)
        assert cached_snap["tracks"] == 2
        # Фоновый обновлятор: refresh_due(force=True) пересчитывает снимки.
        from app.services import library_snapshot as _ls2
        up = _ls2.refresh_due(force=True)
        assert "overview" in up
        lib_api.invalidate_read_caches("overview")
        fresh2 = lib_api.overview(session)
        assert fresh2["tracks"] == 3
        # При ошибке расчёта отдаём прошлый удачный результат, а не 500.
        lib_api._cached_read("unit:key", 0.0, lambda: {"v": 1})
        assert lib_api._cached_read("unit:key", 0.0, lambda: (_ for _ in ()).throw(RuntimeError("db"))) == {"v": 1}
    finally:
        lib_api.invalidate_read_caches()


def test_wave_eval_job_baseline_and_delta(monkeypatch):
    session = SessionLocal()
    rows = [
        {"batch": ("u1", "b1"), "pos": 0, "outcome": "early_skip"},
        {"batch": ("u1", "b1"), "pos": 1, "outcome": "completed"},
        {"batch": ("u1", "b2"), "pos": 0, "outcome": "liked"},
        {"batch": ("u1", "b2"), "pos": 1, "outcome": "disliked"},
    ]
    monkeypatch.setattr("app.verify_wave_eval.collect_rows", lambda db, days=30, limit=20000, user_id=None: list(rows))
    res = wej.run_sync(session, days=7, limit=1000, save_baseline=True)
    assert res["batches"] == 2 and res["rows"] == 4
    assert res["recall_at_10"] == 1.0 and res["ndcg_at_10"] is not None
    assert res["early_skip_auc"] is not None
    assert "delta_vs_baseline" not in res
    st = wej.status(session)
    assert st["has_baseline"] is True and st["last"]["days"] == 7

    # «После включения adaptive» — хороший трек в b1 поднялся выше плохого: Δ > 0.
    rows[:] = [
        {"batch": ("u1", "b1"), "pos": 0, "outcome": "completed"},
        {"batch": ("u1", "b1"), "pos": 1, "outcome": "early_skip"},
        {"batch": ("u1", "b2"), "pos": 0, "outcome": "liked"},
        {"batch": ("u1", "b2"), "pos": 1, "outcome": "disliked"},
    ]
    res2 = wej.run_sync(session, days=7, limit=1000)
    assert res2["recall_at_10"] is not None
    assert "delta_vs_baseline" in res2
    assert res2["delta_vs_baseline"]["ndcg_at_10"] > 0.15
    st2 = wej.status(session)
    assert st2["delta"] is not None

    st3 = wej.set_baseline(session, clear=True)
    assert st3["has_baseline"] is False
    # baseline из «ничего» не сделать осмысленно — ошибка
    session.query(AppSetting).filter(AppSetting.key == wej.KEY_LAST).delete()
    session.commit()
    try:
        wej.set_baseline(session, clear=False)
        raised = False
    except ValueError:
        raised = True
    assert raised


def test_group_runs_collapses_legacy_analysis_chunks():
    """Старые чанки sonic-анализа без chained_from больше не засоряют историю."""
    from datetime import timedelta

    from app.db.models import ScanRun as SR

    t0 = datetime(2026, 12, 24, 5, 28, 0)
    rows = []
    for i in range(4):
        rows.append(SR(
            id=f"00000000-0000-0000-0000-00000000000{i}", server_id="s", phase="analysis",
            status="success", total_items=10, processed_items=10,
            started_at=t0 + timedelta(minutes=2 * i),
            finished_at=t0 + timedelta(minutes=2 * i, seconds=40),
            metadata_extra={"job_id": f"j{i}"},
        ))
    # Другой прогон, начатый через час, — отдельная строка истории.
    rows.append(SR(
        id="00000000-0000-0000-0000-0000000000ff", server_id="s", phase="analysis",
        status="success", total_items=50, processed_items=50,
        started_at=t0 + timedelta(hours=2), finished_at=t0 + timedelta(hours=2, minutes=1),
        metadata_extra={"job_id": "jx"},
    ))
    out = scan_api._group_runs(list(reversed(rows)))
    batches = sorted((int(g.get("batches") or 1)) for g in out)
    assert batches == [1, 4], batches
    big = next(g for g in out if g.get("batches") == 4)
    assert big["status"] == "success" and big["phase"] == "analysis"


def test_replay_index_neighbors_works_on_synthetic_matrix():
    """Проверка, что kNN по матрице в replay сам по себе рабочий (не нули из-за кода)."""
    import pytest

    np = pytest.importorskip("numpy")
    from app.services import wave_replay as wr

    ids = ["a", "b", "c", "d"]
    M = np.asarray([[1.0, 0.0], [0.9, 0.1], [0.0, 1.0], [0.1, 0.9]], dtype="float32")
    M = M / np.linalg.norm(M, axis=1, keepdims=True)
    index = (ids, M, {t: i for i, t in enumerate(ids)})
    got = wr._index_neighbors(index, ["a"], {"a"}, 2)
    assert got and got[0] == "b" and "a" not in got
    # Цель — трек с близким вектором, а не случайный id из 86k: kNN его находит.
    assert "c" not in got[:1]
