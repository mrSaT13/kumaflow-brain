"""Единый реестр умных плейлистов: каталог, алиасы, валидация kind."""
import os

os.environ["REDIS_HOST"] = "localhost"

from fastapi.testclient import TestClient

from app.main import app
from app.services import playlist_kinds as pk

client = TestClient(app)


def test_catalog_covers_core_and_smart_kinds():
    r = client.get("/api/playlists/kinds")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    ids = {k["id"] for k in body["kinds"]}
    assert {
        "daily", "my_wave", "discover_weekly", "ai",
        "forgotten", "night", "sport",
    } <= ids
    by_id = {k["id"]: k for k in body["kinds"]}
    # Каждый тип двуязычный: клиент выбирает по языку приложения.
    for kind in body["kinds"]:
        assert kind["title"]["ru"] and kind["title"]["en"]
        assert kind["producer"]
        assert kind["emoji"]
    wave = by_id["my_wave"]
    mood = next(p for p in wave["params"] if p["name"] == "mood")
    assert "calm" in mood["values"]
    assert by_id["ai"]["params"][0]["required"] is True


def test_alias_normalization_keeps_pc_names_working():
    assert pk.normalize("Daily Mix") == "daily"
    assert pk.normalize("daily-mix") == "daily"
    assert pk.normalize("discover-weekly") == "discover_weekly"
    assert pk.normalize("weekly-discovery") == "discover_weekly"
    assert pk.normalize("ai-generated") == "ai"
    assert pk.normalize("discoveries") == "discover_weekly"
    assert pk.normalize("workout") == "sport"
    assert pk.normalize("nope") is None


def test_n_is_clamped_to_kind_limits():
    daily = pk.get("daily")
    assert pk.clamp_n(daily, 5000) == daily.max_n
    assert pk.clamp_n(daily, -3) == daily.min_n
    assert pk.clamp_n(daily, "abc") == daily.default_n


def test_unknown_kind_returns_404_with_hint():
    r = client.post("/api/playlists/generate", json={"kind": "nope"})
    assert r.status_code == 404
    assert "/api/playlists/kinds" in r.json()["detail"]


def test_ai_kind_requires_query():
    r = client.post("/api/playlists/generate", json={"kind": "ai"})
    assert r.status_code == 400
    assert "query" in r.json()["detail"]
