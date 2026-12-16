from __future__ import annotations

from fastapi.testclient import TestClient

from app.db.database import SessionLocal
from app.db.models import AppSetting
from app.main import app
from app.services import audiobookshelf as abs_svc
from app.services.content_guard import is_non_music_fields, music_only_filter


def _reset_caches():
    abs_svc._cache_clear()


def test_config_save_masks_token_and_encrypts_in_vault():
    db = SessionLocal()
    saved = abs_svc.save_abs_config(db, {
        "url": "192.168.1.10:13378",
        "token": "secret-abs-token",
        "enabled": True,
    })
    assert saved["configured"] is True
    assert saved["has_token"] is True
    assert saved["url"] == "http://192.168.1.10:13378"
    assert "token" not in saved

    row = db.get(AppSetting, "audiobookshelf")
    assert row is not None
    # В БД лежит только шифротекст, не открытый токен.
    assert "secret-abs-token" not in str(row.value)
    assert row.value.get("token_enc")

    cfg = abs_svc.get_abs_config(db, include_secrets=True)
    assert cfg["token"] == "secret-abs-token"

    # Пустой token = оставить прежний секрет.
    abs_svc.save_abs_config(db, {
        "url": "http://192.168.1.10:13378", "token": "", "enabled": False,
    })
    cfg = abs_svc.get_abs_config(db, include_secrets=True)
    assert cfg["token"] == "secret-abs-token"
    assert cfg["enabled"] is False

    # clear_token = явно стереть.
    saved2 = abs_svc.save_abs_config(db, {
        "url": "http://192.168.1.10:13378", "clear_token": True, "enabled": True,
    })
    assert saved2["has_token"] is False
    assert saved2["configured"] is False
    _reset_caches()


def test_normalize_progress_variants():
    p = abs_svc.normalize_progress({
        "media": {"duration": 1000},
        "userMediaProgress": {
            "currentTime": 250, "progress": 0.25, "isFinished": False, "lastUpdate": 123,
        },
    })
    assert p["current_sec"] == 250
    assert p["duration_sec"] == 1000
    assert p["fraction"] == 0.25
    assert p["is_finished"] is False
    assert p["last_update"] == 123

    # Ответ /api/me/progress — поля на верхнем уровне.
    p = abs_svc.normalize_progress({
        "media": {}, "currentTime": 990, "duration": 1000,
        "isFinished": True, "lastUpdate": 5,
    })
    assert p["is_finished"] is True
    assert p["fraction"] == 1.0
    assert p["current_sec"] == 990

    # Только число progress (секунды/дробь) без currentTime.
    p = abs_svc.normalize_progress({"media": {"duration": 200}, "progress": 50})
    assert p["current_sec"] == 50
    assert p["fraction"] == 0.25

    p = abs_svc.normalize_progress({"media": {"duration": 200}, "progress": 0.5})
    assert p["current_sec"] == 100
    assert p["fraction"] == 0.5


def test_normalize_book_metadata():
    book = abs_svc.normalize_book({
        "id": "li_1",
        "addedAt": 111,
        "media": {
            "duration": 3600,
            "metadata": {
                "title": "Книга",
                "authors": [{"name": "Автор 1"}, {"name": "Автор 2"}],
                "narrators": ["Чтец"],
                "description": "<p>Описание <b>книги</b></p>",
                "series": [{"name": "Серия", "sequence": "2"}],
                "genres": ["Фантастика"],
                "publishedYear": 2020,
            },
            "chapters": [{"start": 0, "end": 100, "title": "Глава 1"}],
            "audioFiles": [{"ino": "f1", "duration": 3600}],
        },
        "userMediaProgress": {"currentTime": 360, "progress": 0.1},
    })
    assert book["id"] == "li_1"
    assert book["title"] == "Книга"
    assert book["author"] == "Автор 1, Автор 2"
    assert book["narrator"] == "Чтец"
    assert book["description"] == "Описание книги"
    assert book["series"] == [{"name": "Серия", "sequence": "2"}]
    assert book["duration_sec"] == 3600
    assert book["chapters_count"] == 1
    assert book["audio_files_count"] == 1
    assert book["progress"]["current_sec"] == 360
    assert book["cover_url"] == "/api/audiobooks/covers/li_1"


def test_parts_single_file_with_chapters():
    item = {
        "id": "b1",
        "media": {
            "duration": 100,
            "audioFiles": [{"ino": "f1", "duration": 100}],
            "chapters": [
                {"start": 0, "end": 30, "title": "A"},
                {"start": 30, "end": 100, "title": "B"},
            ],
        },
    }
    chapters, parts, files = abs_svc.build_chapters_and_parts(item, "b1")
    assert len(chapters) == 2 and chapters[1]["start"] == 30
    assert len(parts) == 2
    assert parts[0]["file_id"] == "f1"
    assert parts[0]["file_start"] == 0 and parts[0]["file_end"] == 30
    assert parts[1]["file_start"] == 30 and parts[1]["file_end"] == 100
    assert parts[0]["stream_path"] == "/api/audiobooks/books/b1/stream?file=f1"
    assert files[0]["id"] == "f1"


def test_parts_multifile_one_to_one_fallback():
    item = {
        "id": "b2",
        "media": {
            "audioFiles": [
                {"ino": "f1", "duration": 50, "metadata": {"filename": "Part 1.mp3"}},
                {"ino": "f2", "duration": 50, "metadata": {"filename": "Part 2.mp3"}},
            ],
        },
    }
    chapters, parts, _ = abs_svc.build_chapters_and_parts(item, "b2")
    assert [c["title"] for c in chapters] == ["Part 1.mp3", "Part 2.mp3"]
    assert chapters[1]["start"] == 50 and chapters[1]["end"] == 100
    assert len(parts) == 2
    assert parts[1]["file_id"] == "f2"
    assert parts[1]["file_start"] == 0 and parts[1]["file_end"] == 50


def test_parts_chapter_spanning_files_is_split():
    item = {
        "id": "b3",
        "media": {
            "duration": 100,
            "audioFiles": [
                {"ino": "f1", "duration": 50},
                {"ino": "f2", "duration": 50},
            ],
            "chapters": [
                {"start": 0, "end": 75, "title": "Длинная"},
                {"start": 75, "end": 100, "title": "Финал"},
            ],
        },
    }
    chapters, parts, _ = abs_svc.build_chapters_and_parts(item, "b3")
    assert len(chapters) == 2
    long_parts = [p for p in parts if p["chapter_index"] == 0]
    assert len(long_parts) == 2  # глава разрезана по границе файлов
    assert long_parts[0]["file_id"] == "f1" and long_parts[0]["file_start"] == 0
    assert long_parts[0]["file_end"] == 50
    assert long_parts[1]["file_id"] == "f2" and long_parts[1]["file_start"] == 0
    assert long_parts[1]["file_end"] == 25
    assert long_parts[0]["part_count"] == 2
    final = [p for p in parts if p["chapter_index"] == 1]
    assert len(final) == 1
    assert final[0]["file_id"] == "f2"
    assert final[0]["file_start"] == 25 and final[0]["file_end"] == 50


def test_chapters_fallback_from_audio_files_with_offset():
    item = {
        "id": "b4",
        "media": {
            "duration": 30,
            "audioFiles": [
                {"ino": "f1", "duration": 10, "chapters": [{"start": 0, "end": 10, "title": "c1"}]},
                {"ino": "f2", "duration": 20, "chapters": [{"start": 0, "end": 20, "title": "c2"}]},
            ],
        },
    }
    chapters, parts, _ = abs_svc.build_chapters_and_parts(item, "b4")
    assert chapters[0]["start"] == 0 and chapters[0]["end"] == 10
    assert chapters[1]["start"] == 10 and chapters[1]["end"] == 30
    assert parts[1]["file_id"] == "f2"
    assert parts[1]["file_start"] == 0 and parts[1]["file_end"] == 20


def test_content_guard_fields():
    assert is_non_music_fields(genre="Audiobook") is True
    assert is_non_music_fields(album="Аудиокниги") is True
    assert is_non_music_fields(path="/music/Podcasts/ep1.mp3") is True
    assert is_non_music_fields(path="D:\\books\\audiobooks\\a.mp3") is True
    assert is_non_music_fields(genre="Rock", album="Best", path="/music/rock/1.mp3") is False
    # «Podcast» в названии песни не повод выкидывать музыку.
    assert is_non_music_fields(genre="Rock", title="Podcast") is False

    from app.db.models import Track
    from app.services.demo import ensure_demo_server

    db = SessionLocal()
    srv = ensure_demo_server(db)
    db.add(Track(id="guard-t1", server_id=srv.id, external_id="guard-e1", title="Song",
                 genre="Rock", album_name="Album", path="/music/rock/1.mp3"))
    db.add(Track(id="guard-t2", server_id=srv.id, external_id="guard-e2", title="Book",
                 genre="Audiobook", album_name="Books", path="/music/books/1.mp3"))
    db.add(Track(id="guard-t3", server_id=srv.id, external_id="guard-e3", title="Ep",
                 genre="Podcast", album_name="Pod", path="/music/pod/1.mp3"))
    db.flush()
    ids = {str(r[0]) for r in db.query(Track.id).filter(Track.id.like("guard-%")).filter(music_only_filter(Track)).all()}
    assert ids == {"guard-t1"}


def test_audiobooks_api_home_detail_progress(monkeypatch):
    db = SessionLocal()
    abs_svc.save_abs_config(db, {
        "url": "http://abs.invalid", "token": "abs-token", "enabled": True,
    })
    _reset_caches()
    calls: list[tuple[str, str, dict | None, dict | None]] = []

    def fake_request(cfg, method, path, *, params=None, json_body=None, timeout=12.0):
        calls.append((method, path, params, json_body))
        if path == "/api/me/items-in-progress":
            return {"items": [{
                "id": "li_1",
                "media": {"duration": 1000, "metadata": {"title": "Книга", "authorName": "Автор"}},
                "userMediaProgress": {
                    "currentTime": 100, "duration": 1000, "progress": 0.1,
                    "isFinished": False, "lastUpdate": 11,
                },
            }]}
        if path == "/api/items/li_1":
            return {
                "id": "li_1",
                "media": {
                    "duration": 100,
                    "metadata": {"title": "Книга", "authorName": "Автор"},
                    "chapters": [{"start": 0, "end": 40, "title": "Гл 1"}],
                    "audioFiles": [{"ino": "f1", "duration": 100}],
                },
                "userMediaProgress": {"currentTime": 10, "duration": 100, "progress": 0.1},
            }
        if path == "/api/me/progress/li_1":
            if method == "PATCH":
                body = json_body or {}
                return {
                    "currentTime": body["currentTime"],
                    "duration": body["duration"],
                    "progress": body["progress"],
                    "isFinished": body["isFinished"],
                    "lastUpdate": body["lastUpdate"],
                }
            return {
                "currentTime": 100, "duration": 100, "progress": 0.1,
                "isFinished": False, "lastUpdate": 11,
            }
        raise AssertionError(f"unexpected ABS call {method} {path}")

    monkeypatch.setattr(abs_svc, "_request_json", fake_request)
    client = TestClient(app)

    r = client.get("/api/audiobooks/home?limit=5")
    assert r.status_code == 200
    data = r.json()
    assert data["available"] is True
    assert data["continue"][0]["title"] == "Книга"

    r = client.get("/api/audiobooks/books/li_1")
    assert r.status_code == 200
    detail = r.json()
    assert detail["parts"][0]["file_id"] == "f1"
    assert detail["parts"][0]["stream_path"].startswith("/api/audiobooks/books/li_1/stream")

    r = client.put(
        "/api/audiobooks/books/li_1/progress",
        json={"current_sec": 400, "duration_sec": 1000},
    )
    assert r.status_code == 200
    prog = r.json()["progress"]
    assert prog["current_sec"] == 400
    assert prog["fraction"] == 0.4
    patch_calls = [c for c in calls if c[1] == "/api/me/progress/li_1" and c[0] == "PATCH"]
    assert patch_calls and patch_calls[0][3]["currentTime"] == 400

    r = client.get("/api/audiobooks/books/li_1/progress")
    assert r.status_code == 200
    assert r.json()["progress"]["current_sec"] == 100
    _reset_caches()
