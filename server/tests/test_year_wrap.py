"""Итоги года: цифры, черновик/финал, одно уведомление, без LLM."""
import uuid as _uuid
from datetime import datetime

from app.db import models
from app.db.database import SessionLocal
from app.services import ai, year_wrap


def _setup(db):
    srv = db.query(models.MediaServer).first()
    if srv is None:
        srv = models.MediaServer(type="navidrome", name="t", url="http://x")
        db.add(srv)
        db.flush()
    u = models.MediaUser(server_id=srv.id, external_id="year-u", username="year-u")
    db.add(u)
    db.flush()
    tracks = []
    for i in range(3):
        t = models.Track(id=str(_uuid.uuid4()), server_id=srv.id,
                         external_id=f"year-t{i}", title=f"Year track {i}",
                         artist_name="Artist", genre="rock", duration_sec=180)
        db.add(t)
        tracks.append(t)
    db.flush()
    for i, t in enumerate(tracks):
        db.add(models.PlayHistory(user_id=str(u.id), track_id=str(t.id),
                                  played_at=datetime(2026, 12, 20 + i, 10)))
    db.flush()
    return str(u.id), [str(t.id) for t in tracks]


def test_year_numbers_and_generate(monkeypatch):
    monkeypatch.setattr(ai, "is_configured", lambda: False)
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        n = year_wrap.year_numbers(db, uid, 2026)
        assert n["plays"] == 3
        assert n["unique_tracks"] == 3
        assert n["minutes"] == 9
        # Все прослушивания датированы — временные срезы честные.
        assert n["basis"] == "year"
        assert n["coverage"] == 1.0
        assert n["has_time_data"] is True
        assert n["active_days"] == 3
        assert n["top_artists"][0]["name"] == "Artist"
        assert n["top_artists"][0]["plays"] == 3
        # Wrapped на мобиле рисует обложку артиста по cover_track_id.
        assert n["top_artists"][0]["cover_track_id"] in tids
        assert n["top_tracks"][0]["external_id"].startswith("year-t")
        assert n["summary_text_ru"]
        assert n["summary_text_en"]
        # Прозвище (музыкальное альтер-эго) есть всегда, даже без LLM.
        assert n["persona_ru"]["nickname"]
        assert n["persona_en"]["nickname"]
        assert n["persona_ru"]["emoji"]
        assert len(n["persona_ru"]["colors"]) == 2

        draft = year_wrap.generate(db, uid, 2026, draft=True)
        assert draft["ok"] is True
        assert draft["draft"] is True
        assert draft["story"] == ""
        assert draft["status"] == "numbers"
        # Без LLM клиент всё равно получает текстовый комментарий.
        assert draft["comment"]
        assert draft["comment_source"] == "numbers"
        assert draft["persona"]["nickname"]
        assert draft["persona"]["source"] == "numbers"
        # Прозвище попадает и в текст уведомления («твоё альтер-эго — …»).
        note = db.query(models.Notification).filter(
            models.Notification.user_id == uid).first()
        assert note is not None
        assert draft["persona"]["nickname"] in (note.body or "")

        # повтор черновика не пересчитывает, уведомление одно
        again = year_wrap.generate(db, uid, 2026, draft=True)
        assert again["generated_at"] == draft["generated_at"]
        count = db.query(models.Notification).filter(
            models.Notification.user_id == uid).count()
        assert count == 1

        # финал 2 января перезаписывает черновик, но уведомление уже другое
        final = year_wrap.generate(db, uid, 2026, draft=False)
        assert final["draft"] is False
        assert final["generated_at"] >= draft["generated_at"]
        assert db.query(models.Notification).filter(
            models.Notification.user_id == uid).count() == 2
        assert db.query(models.YearSummary).count() == 1
    finally:
        db.close()


def test_year_uses_player_counters_when_history_is_sparse():
    """Главный баг: история писалась редко, а мозг знал про 100+ прослушиваний.

    Wrapped считал только строки PlayHistory (3), поэтому артист года
    показывал «3 прослушивания» при реальных 120. Теперь по треку берётся
    максимум из датированного и пер-юзерных счётчиков, а UI по `basis`
    понимает, что даты неполные.
    """
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        # Датированные строки есть (_setup: 3), но счётчик куда больше.
        db.add(models.TrackStat(user_id=uid, track_id=tids[0], plays=120))
        db.flush()

        n = year_wrap.year_numbers(db, uid, 2026)
        # 120 из счётчика + по одному датированному на двух других треках.
        assert n["plays"] == 122, n["plays"]
        assert n["basis"] == "all_time", n["basis"]
        assert n["coverage"] < 1.0
        # Временные срезы не выдумываем — их нет.
        assert n["has_time_data"] is False
        assert n["peak_hour"] is None
        assert n["top_months"] == []
        assert n["active_days"] == 0
        # А цифры и топ артиста — реальные (все три трека одного артиста).
        assert n["top_artists"][0]["plays"] == 122
        assert n["top_tracks"][0]["plays"] == 120
    finally:
        db.close()


def test_year_excludes_banned_artists_and_dislikes():
    """Забаненный артист не должен попадать в «Топ артистов» итогов года.

    В поле было: «почему в топе забаненный BTS». Статистика считалась по
    всей истории и не смотрела на баны/дизлайки — теперь смотрит.
    """
    db = SessionLocal()
    try:
        uid, tids = _setup(db)
        db.add(models.TrackDislike(user_id=uid, track_id=tids[2]))
        db.add(models.ArtistBan(user_id=uid, artist_name="Artist"))
        db.flush()

        n = year_wrap.year_numbers(db, uid, 2026)
        assert n["plays"] == 0, n["plays"]
        assert n["top_artists"] == []
        assert n["top_tracks"] == []
        assert n["filters"] == "bans_v1"
    finally:
        try:
            db.query(models.TrackDislike).filter_by(
                user_id=uid, track_id=tids[2]).delete()
            db.query(models.ArtistBan).filter_by(
                user_id=uid, artist_name="Artist").delete()
            db.commit()
        except Exception:
            db.rollback()
        db.close()


def test_year_persona_from_llm(monkeypatch):
    """LLM переопределяет прозвище, но цифры и эмодзи остаются."""
    monkeypatch.setattr(ai, "is_configured", lambda: True)

    def fake_chat(messages, **kwargs):
        prompt = messages[0]["content"]
        if "альтер-эго" in prompt:
            return ('```json\n{"nickname": "Ледяной зажигатель", '
                    '"description": "Пульс ночи."}\n```')
        return "История года."

    monkeypatch.setattr(ai, "chat", fake_chat)
    db = SessionLocal()
    try:
        uid, _ = _setup(db)
        res = year_wrap.generate(db, uid, 2026, lang="ru",
                                 draft=True, force=True)
        assert res["persona"]["nickname"] == "Ледяной зажигатель"
        assert res["persona"]["description"] == "Пульс ночи."
        assert res["persona"]["source"] == "llm"
        # Эмодзи/цвета — из детерминированной базы по жанру.
        assert res["persona"]["emoji"]
        assert len(res["persona"]["colors"]) == 2
        assert res["comment"] == "История года."
        assert res["comment_source"] == "llm"
    finally:
        db.close()

