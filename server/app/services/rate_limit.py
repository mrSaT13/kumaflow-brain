"""Общий лимитер попыток: Redis с TTL, память — только fallback.

Раньше счётчик логина жил в памяти процесса. При `uvicorn --workers 2` это
два независимых счётчика, а после рестарта они обнулялись. Redis делает
один счётчик на всех воркеров и переживает рестарт; если Redis лежит,
вход не блокируем намертво — откатываемся на память.
"""
from __future__ import annotations

import threading
import time

_MEM: dict[str, list[float]] = {}
_MEM_LOCK = threading.Lock()


def client_ip(request) -> str:
    try:
        return request.client.host if request.client else "unknown"
    except Exception:
        return "unknown"


def hit(key: str, limit: int, window_sec: int) -> tuple[bool, int]:
    """Учесть попытку. Возвращает (разрешено, сколько секунд ждать)."""
    now = time.time()
    try:
        from app.services.queue import get_redis

        r = get_redis()
        bucket = int(now // max(1, window_sec))
        redis_key = f"rl:{key}:{bucket}"
        n = int(r.incr(redis_key))
        if n == 1:
            r.expire(redis_key, int(window_sec) + 1)
        if n > limit:
            ttl = int(r.ttl(redis_key) or window_sec)
            return False, max(1, ttl)
        return True, 0
    except Exception:
        pass
    with _MEM_LOCK:
        hits = [t for t in _MEM.get(key, []) if now - t < window_sec]
        if len(hits) >= limit:
            wait = int(window_sec - (now - hits[0])) + 1
            _MEM[key] = hits
            return False, max(1, wait)
        hits.append(now)
        _MEM[key] = hits
        if len(_MEM) > 512:
            for k in [k for k, v in _MEM.items()
                      if not any(now - t < window_sec for t in v)]:
                _MEM.pop(k, None)
        return True, 0
