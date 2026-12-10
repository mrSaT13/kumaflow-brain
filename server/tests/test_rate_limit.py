"""Лимитер: Redis-путь и fallback в память."""
from app.services import rate_limit


def test_memory_fallback_blocks_after_limit(monkeypatch):
    monkeypatch.setattr("app.services.queue.get_redis", lambda: (_ for _ in ()).throw(RuntimeError("no redis")))
    rate_limit._MEM.clear()
    key = "test:memory"
    assert rate_limit.hit(key, 2, 60)[0] is True
    assert rate_limit.hit(key, 2, 60)[0] is True
    allowed, wait = rate_limit.hit(key, 2, 60)
    assert allowed is False and wait >= 1
