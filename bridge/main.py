"""KumaFlow Bridge — кэширующий шлюз к MusicBrainz и Last.fm.

Зачем: внешние API имеют жёсткие лимиты (MusicBrainz ~1 req/s, Last.fm ~5 req/s).
Мост держит лимиты сам, кэширует ответы в памяти с TTL и отдаёт серверу
генерации единый нормализованный формат, изолируя его от изменений внешних API.

Статус: заготовка v0. Хранилище — in-memory (переживает только рестарт).
Позже: Redis-кэш + таблица artist_metadata на стороне backend.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

APP_VERSION = "0.1.0"

# --- env ---
LASTFM_API_KEY = os.getenv("LASTFM_API_KEY", "").strip()
USER_AGENT = os.getenv(
    "BRIDGE_USER_AGENT", "KumaFlowBridge/0.1 ( https://github.com/mrSaT13/kumaflow-brain )"
).strip()
CACHE_TTL_SEC = int(os.getenv("BRIDGE_CACHE_TTL_HOURS", "24")) * 3600
DEGRADED_TTL_SEC = int(os.getenv("BRIDGE_DEGRADED_TTL_MINUTES", "10")) * 60
MB_MIN_INTERVAL = 1.1   # MusicBrainz: не чаще ~1 req/s
LFM_MIN_INTERVAL = 0.25  # Last.fm: не чаще ~5 req/s
DZ_MIN_INTERVAL = 0.12   # Deezer: ~50 req / 5 s на IP

MB_API = "https://musicbrainz.org/ws/2"
LFM_API = "http://ws.audioscrobbler.com/2.0/"
DEEZER_API = "https://api.deezer.com"

app = FastAPI(title="KumaFlow Bridge", version=APP_VERSION)

_cache: dict[str, tuple[float, int, Any]] = {}
# Потолок in-memory кэша: ключи формируются из пользовательского ввода
# (search?q=, artist?name= и т.п.) и без лимита растут до рестарта.
CACHE_MAX_ENTRIES = 2000
_MB_LOCK = asyncio.Lock()
_LFM_LOCK = asyncio.Lock()
_DZ_LOCK = asyncio.Lock()
_locks = {"mb": _MB_LOCK, "lfm": _LFM_LOCK, "dz": _DZ_LOCK}
_intervals = {"mb": MB_MIN_INTERVAL, "lfm": LFM_MIN_INTERVAL, "dz": DZ_MIN_INTERVAL}
_lasts = {"mb": 0.0, "lfm": 0.0, "dz": 0.0}


def _get_cache(key: str) -> Any | None:
    hit = _cache.get(key)
    if not hit:
        return None
    ts, ttl, value = hit
    if time.time() - ts > ttl:
        _cache.pop(key, None)
        return None
    return value


def _set_cache(key: str, value: Any, ttl: int | None = None) -> None:
    if key not in _cache and len(_cache) >= CACHE_MAX_ENTRIES:
        now = time.time()
        for k in [k for k, (ts, t, _v) in _cache.items() if now - ts > t]:
            _cache.pop(k, None)
        while len(_cache) >= CACHE_MAX_ENTRIES:
            _cache.pop(next(iter(_cache)))  # FIFO по времени добавления
    _cache[key] = (time.time(), ttl or CACHE_TTL_SEC, value)


def _ttl(degraded: bool) -> int | None:
    """Пониженный TTL, если часть источников не ответила (чтобы не залипало на сутки)."""
    return DEGRADED_TTL_SEC if degraded else None


async def _throttle(which: str) -> None:
    """Простой rate-limiter: минимальный интервал между запросами к провайдеру."""
    async with _locks[which]:
        wait = _intervals[which] - (time.time() - _lasts[which])
        if wait > 0:
            await asyncio.sleep(wait)
        _lasts[which] = time.time()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=15,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )


def _err_brief(e: BaseException) -> str:
    """Короткий текст ошибки для detail ответа: БЕЗ query-string.

    str(httpx.HTTPStatusError) печатает полный URL запроса, включая
    api_key=… Last.fm — такой detail утекал бы в JSON-ответ клиенту (502).
    """
    s = str(e) or type(e).__name__
    if "?" in s:
        s = s.split("?", 1)[0] + "?…"
    s = s.replace("api_key=", "api_key=***")
    return s[:300]


def _image_url(node: dict[str, Any]) -> str:
    """Last.fm image[] -> URL最大的 доступного размера."""
    images = node.get("image") or []
    if isinstance(images, dict):
        images = [images]
    for size in ("extralarge", "large", "medium", "small"):
        for im in images:
            if isinstance(im, dict) and im.get("size") == size and im.get("#text"):
                return str(im["#text"])
    return ""


def _artist_list(payload: dict[str, Any], root: str) -> list[dict[str, Any]]:
    """Нормализация chart/geo/user списков артистов."""
    node = payload.get(root) or {}
    items = node.get("artist", []) if isinstance(node, dict) else []
    if isinstance(items, dict):
        items = [items]
    out = []
    for a in items:
        if not isinstance(a, dict):
            continue
        out.append({
            "name": str(a.get("name") or ""),
            "mbid": str(a.get("mbid") or ""),
            "listeners": str(a.get("listeners") or ""),
            "playcount": str(a.get("playcount") or ""),
            "image_url": _image_url(a),
            "url": str(a.get("url") or ""),
        })
    return out


async def _lfm_raw(method: str, **params: str) -> dict[str, Any]:
    """Произвольный Last.fm-метод, вернет сырой JSON."""
    if not LASTFM_API_KEY:
        return {}
    params.update({
        "method": method,
        "api_key": LASTFM_API_KEY,
        "format": "json",
        "autocorrect": "1",
    })
    await _throttle("lfm")
    async with _client() as c:
        r = await c.get(LFM_API, params=params)
        r.raise_for_status()
        return r.json()


async def _mb_search_artist(name: str) -> dict[str, Any] | None:
    await _throttle("mb")
    async with _client() as c:
        r = await c.get(f"{MB_API}/artist", params={"query": f'artist:"{name}"', "fmt": "json", "limit": 1})
        r.raise_for_status()
        artists = r.json().get("artists", [])
        return artists[0] if artists else None


async def _lfm_artist_info(name: str, mbid: str = "") -> dict[str, Any]:
    """Теги, похожие артисты, био. Без ключа возвращает пустую структуру (не ошибка)."""
    if not LASTFM_API_KEY:
        return {"tags": [], "similar": [], "bio": "", "url": "",
                "listeners": "", "playcount": "", "image_url": ""}
    params: dict[str, str] = {
        "method": "artist.getinfo",
        "artist": name,
        "api_key": LASTFM_API_KEY,
        "format": "json",
        "autocorrect": "1",
    }
    if mbid:
        params["mbid"] = mbid
    await _throttle("lfm")
    async with _client() as c:
        r = await c.get(LFM_API, params=params)
        r.raise_for_status()
        info = r.json().get("artist", {})
        if not isinstance(info, dict) or not info:
            # HTTP200 с payload ошибки (Pro-гейт и т.п.) — это не успех:
            # иначе lfm_ok=True при пустых данных и404 становится недостижим.
            raise ValueError("lastfm artist.getinfo: нет artist в ответе")
        tags = [t["name"] for t in info.get("tags", {}).get("tag", []) if t.get("name")]
        similar = [
            {"name": a.get("name", ""), "url": a.get("url", "")}
            for a in info.get("similar", {}).get("artist", [])
        ]
        return {
            "tags": tags,
            "similar": similar,
            "bio": (info.get("bio", {}) or {}).get("summary", ""),
            "url": info.get("url", ""),
            # artist.getinfo держит счётчики в artist.stats, а не наверху
            "listeners": str((info.get("stats") or {}).get("listeners") or info.get("listeners") or ""),
            "playcount": str((info.get("stats") or {}).get("playcount") or info.get("playcount") or ""),
            "image_url": _image_url(info),
        }


_EMPTY_LFM = {
    "tags": [], "similar": [], "bio": "", "url": "",
    "listeners": "", "playcount": "", "image_url": "",
}


async def _lfm_artist_info_safe(name: str, mbid: str = "") -> tuple[dict[str, Any], bool]:
    """Last.fm artist.getinfo без исключений: (данные, ok)."""
    if not LASTFM_API_KEY:
        return dict(_EMPTY_LFM), False
    try:
        data = await _lfm_artist_info(name, mbid)
        return data, True
    except Exception:
        return dict(_EMPTY_LFM), False


async def _mb_artist_lookup(mbid: str) -> dict[str, Any]:
    """Lookup артиста в MusicBrainz с тегами и жанрами (для mood-фолбэка)."""
    if not mbid:
        return {}
    try:
        await _throttle("mb")
        async with _client() as c:
            r = await c.get(f"{MB_API}/artist/{mbid}", params={"inc": "tags+genres", "fmt": "json"})
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _mb_tags(node: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("genres", "tags"):
        items = node.get(key) or []
        if isinstance(items, dict):
            items = [items]
        for t in items:
            if not isinstance(t, dict):
                continue
            n = str(t.get("name") or "").strip().lower()
            if n and n not in out:
                out.append(n)
    return out


# --- Deezer (бесплатный публичный API, без ключа) ---

def _dz_valid_url(v: Any) -> bool:
    # Deezer иногда отдаёт битую картинку с пустым хэшем: .../images/artist//1000x1000-...
    return isinstance(v, str) and bool(v) and "//" not in v.split("://", 1)[-1]


def _dz_pic(node: dict[str, Any]) -> str:
    for k in ("picture_xl", "picture_big", "picture_medium", "picture_small"):
        v = node.get(k)
        if _dz_valid_url(v):
            return v
    return ""


def _dz_cover(node: dict[str, Any]) -> str:
    for k in ("cover_xl", "cover_big", "cover_medium", "cover_small"):
        v = node.get(k)
        if _dz_valid_url(v):
            return v
    return ""


async def _deezer_get(path: str, **params: str) -> dict[str, Any]:
    await _throttle("dz")
    async with _client() as c:
        r = await c.get(f"{DEEZER_API}/{path.lstrip('/')}", params=params or None)
        r.raise_for_status()
        data = r.json()
    if isinstance(data, dict) and data.get("error"):
        raise httpx.HTTPError(f"Deezer error: {data['error']}")
    if not isinstance(data, dict):
        return {"data": data}
    return data


async def _dz_search_artist(name: str) -> dict[str, Any] | None:
    try:
        data = await _deezer_get("search/artist", q=name, limit="1")
    except httpx.HTTPError:
        raise  # сбой Deezer — не «артист не найден»: различаем выше
    except Exception:
        return None
    items = data.get("data") or []
    return items[0] if items and isinstance(items[0], dict) else None


def _dz_norm_artist(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(a.get("name") or ""),
        "url": str(a.get("link") or ""),
        "image_url": _dz_pic(a),
        "fans": str(a.get("nb_fan") or ""),
        "deezer_id": str(a.get("id") or ""),
    }


def _dz_norm_track(t: dict[str, Any]) -> dict[str, Any]:
    al = t.get("album") or {}
    ar = t.get("artist") or {}
    return {
        "title": str(t.get("title") or ""),
        "artist": str(ar.get("name") or ""),
        "album": str(al.get("title") or ""),
        "cover_url": _dz_cover(al) if isinstance(al, dict) else "",
        "duration": t.get("duration") or 0,
        "rank": t.get("rank") or 0,
        "url": str(t.get("link") or ""),
        "preview_url": str(t.get("preview") or ""),
        "deezer_id": str(t.get("id") or ""),
    }


async def _dz_artist_bundle(name: str) -> dict[str, Any]:
    """Похожие артисты, фото, популярность из Deezer по имени."""
    out: dict[str, Any] = {
        "deezer_id": "", "deezer_url": "", "image_url": "", "fans": "", "albums": "",
        "similar": [],
    }
    try:
        a = await _dz_search_artist(name)
    except httpx.HTTPError:
        a = None  # Deezer упал: обогащение деградирует, но /artist не падает
    if not a:
        return out
    aid = a.get("id")
    norm = _dz_norm_artist(a)
    out.update({
        "deezer_id": norm["deezer_id"],
        "deezer_url": norm["url"],
        "image_url": norm["image_url"],
        "fans": norm["fans"],
        "albums": str(a.get("nb_album") or ""),
    })
    if aid:
        try:
            rel = await _deezer_get(f"artist/{aid}/related", limit="30")
            out["similar"] = [
                _dz_norm_artist(x) for x in (rel.get("data") or [])
                if isinstance(x, dict) and x.get("name")
            ]
        except Exception:
            pass
    return out


async def _dz_top_tracks(name: str, limit: int = 10) -> list[dict[str, Any]]:
    a = await _dz_search_artist(name)
    if not a or not a.get("id"):
        return []
    try:
        top = await _deezer_get(f"artist/{a['id']}/top", limit=str(limit))
    except httpx.HTTPError:
        raise  # outage -> 502 у вызывающего, а не «not found» (404)
    except Exception:
        return []
    return [
        _dz_norm_track(t) for t in (top.get("data") or [])[:limit]
        if isinstance(t, dict) and t.get("title")
    ]


async def _dz_search_track(artist: str, title: str) -> dict[str, Any] | None:
    try:
        data = await _deezer_get("search/track", q=f"{artist} {title}", limit="10")
    except httpx.HTTPError:
        raise  # outage -> 502 у вызывающего, а не «track not found» (404)
    except Exception:
        return None
    items = [t for t in (data.get("data") or []) if isinstance(t, dict)]
    if not items:
        return None
    pick = None
    for t in items:
        a = str((t.get("artist") or {}).get("name") or "")
        if a.strip().lower() == artist.strip().lower():
            pick = t
            break
    pick = pick or items[0]
    tr = _dz_norm_track(pick)
    tr["name"] = tr.pop("title")
    tr["image_url"] = tr.pop("cover_url")
    return tr


async def _dz_search_album(artist: str, album: str) -> dict[str, Any] | None:
    try:
        data = await _deezer_get("search/album", q=f"{artist} {album}", limit="10")
    except httpx.HTTPError:
        raise  # outage -> 502 у вызывающего, а не «album not found» (404)
    except Exception:
        return None
    items = [a for a in (data.get("data") or []) if isinstance(a, dict)]
    if not items:
        return None
    pick = None
    for a in items:
        ar = str((a.get("artist") or {}).get("name") or "")
        if ar.strip().lower() == artist.strip().lower():
            pick = a
            break
    pick = pick or items[0]
    return {
        "name": str(pick.get("title") or album),
        "artist": str((pick.get("artist") or {}).get("name") or artist),
        "image_url": _dz_cover(pick),
        "url": str(pick.get("link") or ""),
        "nb_tracks": pick.get("nb_tracks") or 0,
        "release_date": str(pick.get("release_date") or ""),
        "deezer_id": str(pick.get("id") or ""),
    }


async def _artist_data(name: str, require_mb: bool = False) -> dict[str, Any]:
    """Единая сборка артиста: MusicBrainz + Last.fm (если жив) + Deezer-фолбэк."""
    mb: dict[str, Any] | None = None
    mb_err = ""
    try:
        mb = await _mb_search_artist(name)
    except (httpx.HTTPError, ValueError) as e:
        # Сбой MB — это НЕ «артиста нет»: раньше исключение маскировалось
        # в None и endpoint отдавал 404/чужой Deezer-фолбэк (ValueError =
        # битый/не-JSON ответ апстрима).
        mb_err = type(e).__name__
    if require_mb:
        if mb is None:
            if mb_err:
                raise HTTPException(status_code=502,
                                    detail=f"MusicBrainz unavailable: {mb_err}")
            # MB жив, но совпадений нет: не подсовываем чужие теги/био
            # из нечёткого фолбэка Deezer/Last.fm (иначе в БД сервера
            # на неделю попадают метаданные другого артиста).
            raise HTTPException(status_code=404, detail="artist not found")

    mbid = str((mb or {}).get("id") or "")
    mb_name = str((mb or {}).get("name") or name)
    lfm, lfm_ok = await _lfm_artist_info_safe(mb_name, mbid)

    mb_tags: list[str] = []
    if not lfm["tags"] and mbid:
        mb_tags = _mb_tags(await _mb_artist_lookup(mbid))

    dz = await _dz_artist_bundle(mb_name)

    tag_names: list[str] = []
    for t in [*lfm["tags"], *mb_tags]:
        t = str(t).strip()
        if t and t not in tag_names:
            tag_names.append(t)

    similar = lfm["similar"] or dz["similar"]
    # Фото из Deezer качественнее (Last.fm часто отдаёт звёздочку-заглушку)
    image_url = dz["image_url"] or lfm["image_url"]
    listeners = lfm["listeners"] or dz["fans"]
    degraded = (not lfm_ok and bool(LASTFM_API_KEY)) or not dz["deezer_id"] or not mbid

    return {
        "name": mb_name,
        "mbid": mbid,
        "country": str((mb or {}).get("country") or ""),
        "type": str((mb or {}).get("type") or ""),
        "tags": tag_names,
        "mood": _mood_from_tags(tag_names),
        "mood_tags": [t for t in tag_names if t.strip().lower() in MOOD_WORDS],
        "similar_artists": similar,
        "bio_summary": lfm["bio"],
        "lastfm_url": lfm["url"],
        "listeners": listeners,
        "playcount": lfm["playcount"],
        "image_url": image_url,
        "fans": dz["fans"],
        "albums": dz["albums"],
        "deezer_id": dz["deezer_id"],
        "deezer_url": dz["deezer_url"],
        "sources": {"musicbrainz": bool(mbid), "lastfm": lfm_ok, "deezer": bool(dz["deezer_id"])},
        "_degraded": degraded,
    }


def _strip_private(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if not k.startswith("_")}


@app.get("/api/bridge/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "providers": {
            "musicbrainz": True,
            "lastfm": bool(LASTFM_API_KEY),
            "deezer": True,
        },
        "cache_entries": len(_cache),
    }


@app.get("/api/bridge/artist")
async def artist(name: str = Query(..., min_length=1, max_length=256)) -> dict[str, Any]:
    """Нормализованные метаданные артиста. Единый формат для сервера генерации."""
    key = f"artist:{name.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    data = await _artist_data(name.strip(), require_mb=True)
    degraded = bool(data.pop("_degraded", False))
    result = _strip_private(data)
    _set_cache(key, result, _ttl(degraded))
    return {"cached": False, **result}


@app.get("/api/bridge/release")
async def release(
    artist: str = Query(..., min_length=1, max_length=256),
    album: str = Query(..., min_length=1, max_length=256),
) -> dict[str, Any]:
    """Поиск релиза в MusicBrainz, первый лучший матч."""
    key = f"release:{artist.strip().lower()}:{album.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    try:
        await _throttle("mb")
        async with _client() as c:
            r = await c.get(
                f"{MB_API}/release-group",
                params={"query": f'artist:"{artist}" AND release:"{album}"', "fmt": "json", "limit": 1},
            )
            r.raise_for_status()
            groups = r.json().get("release-groups", [])
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"MusicBrainz unavailable: {e}")
    if not groups:
        raise HTTPException(status_code=404, detail="release not found")
    g = groups[0]
    result = {
        "title": g.get("title", album),
        "mbid": g.get("id", ""),
        "primary_type": g.get("primary-type", ""),
        "first_release_date": g.get("first-release-date", ""),
    }
    _set_cache(key, result)
    return {"cached": False, **result}


# --- дополнительные эндпоинты (как на VPS-патче + новые для треков/альбомов) ---

# Только настроения. Жанры (electronic/rock/acoustic/indie/...) намеренно
# исключены: это атрибуты музыки, а не эмоциональная окраска.
# Значения: (valence, energy), диапазон -1..1.
MOOD_SCORES: dict[str, tuple[float, float]] = {
    "happy":         ( 0.9,  0.4),
    "cheerful":      ( 0.9,  0.6),
    "joyful":        ( 0.9,  0.5),
    "uplifting":     ( 0.8,  0.7),
    "euphoric":      ( 0.9,  0.9),
    "bright":        ( 0.6,  0.3),
    "hopeful":       ( 0.6,  0.3),
    "optimistic":    ( 0.7,  0.4),
    "romantic":      ( 0.7, -0.1),
    "sentimental":   ( 0.3, -0.3),
    "nostalgic":     (-0.2, -0.2),
    "bittersweet":   (-0.1, -0.1),
    "dreamy":        ( 0.2, -0.4),
    "mellow":        ( 0.2, -0.6),
    "calm":          ( 0.3, -0.9),
    "chill":         ( 0.3, -0.8),
    "relaxing":      ( 0.4, -0.9),
    "peaceful":      ( 0.5, -0.8),
    "introspective": (-0.2, -0.5),
    "moody":         (-0.4, -0.2),
    "dark":          (-0.7,  0.2),
    "melancholic":   (-0.7, -0.4),
    "sad":           (-0.9, -0.3),
    "gloomy":        (-0.8, -0.4),
    "depressive":    (-1.0, -0.6),
    "lonely":        (-0.8, -0.4),
    "angry":         (-0.7,  0.8),
    "aggressive":    (-0.5,  1.0),
    "energetic":     ( 0.3,  1.0),
    "intense":       ( 0.0,  0.9),
    "passionate":    ( 0.5,  0.8),
}
MOOD_WORDS = set(MOOD_SCORES)


def _mood_from_tags(tag_names: list[str]) -> dict[str, Any]:
    """Считает valence/energy только по настоящим mood-словам. Жанры игнорируются."""
    v = e = 0.0
    found: list[str] = []
    for raw in tag_names:
        name = str(raw).strip().lower()
        if name not in MOOD_SCORES:
            continue
        vv, ee = MOOD_SCORES[name]
        v += vv
        e += ee
        if name not in found:
            found.append(name)
    n = len(found)
    if n == 0:
        return {"valence": None, "energy": None, "mood": None, "mood_tags": []}
    v, e = round(v / n, 2), round(e / n, 2)
    val = "positive" if v > 0.35 else "negative" if v < -0.35 else "neutral"
    en = "energetic" if e > 0.35 else "calm" if e < -0.35 else "moderate"
    return {"valence": v, "energy": e, "mood": f"{val}/{en}", "mood_tags": found}


def _normalize_lfm_entity(payload: dict[str, Any]) -> dict[str, Any]:
    """Привести ответ track.getInfo/album.getInfo к единому виду."""
    ent = payload.get("track") or payload.get("album") or {}
    if not isinstance(ent, dict):
        ent = {}
    tags = ent.get("tags", {}).get("tag", []) if isinstance(ent.get("tags"), dict) else []
    if isinstance(tags, dict):
        tags = [tags]
    tag_names = [str(t.get("name", "")) for t in tags if isinstance(t, dict) and t.get("name")]
    similar = ent.get("similar", {}).get("track", []) if isinstance(ent.get("similar"), dict) else []
    if isinstance(similar, dict):
        similar = [similar]
    sim_names = [
        {"name": str(t.get("name", "")),
         "artist": str((t.get("artist") or {}).get("name", ""))
         if isinstance(t.get("artist"), dict) else str(t.get("artist") or "")}
        for t in similar if isinstance(t, dict) and t.get("name")
    ]
    wiki = ent.get("wiki") or ent.get("bio") or {}
    artist_val = ent.get("artist") or ""
    return {
        "name": str(ent.get("name", "")),
        "artist": str(artist_val.get("name", "")) if isinstance(artist_val, dict) else str(artist_val),
        "mbid": str(ent.get("mbid", "")),
        "tags": tag_names,
        "mood": _mood_from_tags(tag_names),
        "mood_tags": [t for t in tag_names if t.strip().lower() in MOOD_WORDS],
        "similar": sim_names[:30],
        "summary": str(wiki.get("summary", "")) if isinstance(wiki, dict) else "",
        "url": str(ent.get("url", "")),
        "listeners": str(ent.get("listeners") or ""),
        "playcount": str(ent.get("playcount") or ""),
        "image_url": _image_url(ent),
    }


async def _lfm_entity_info(method: str, **params: str) -> dict[str, Any]:
    """Универсальный Last.fm-запрос (track.getInfo / album.getInfo)."""
    if not LASTFM_API_KEY:
        return {"tags": [], "mood": _mood_from_tags([]), "similar": [],
                "summary": "", "url": "", "listeners": "", "playcount": "", "image_url": ""}
    params.update({"method": method, "api_key": LASTFM_API_KEY,
                   "format": "json", "autocorrect": "1"})
    await _throttle("lfm")
    async with _client() as c:
        r = await c.get(LFM_API, params=params)
        r.raise_for_status()
        return _normalize_lfm_entity(r.json())


@app.get("/api/bridge/cover")
async def cover(mbid: str = Query(..., min_length=1), size: int = Query(500, ge=100, le=1000)):
    """Обложка из Cover Art Archive по MusicBrainz release-group MBID."""
    return RedirectResponse(
        url=f"https://coverartarchive.org/release-group/{mbid}/front-{size}",
        status_code=302,
    )


@app.get("/api/bridge/mood")
async def mood(name: str = Query(..., min_length=1, max_length=256)):
    """Настроение артиста: только mood-слова, жанры отфильтрованы."""
    key = f"mood:{name.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    raw = await _artist_data(name.strip())
    degraded = bool(raw.pop("_degraded", False))
    data = _strip_private(raw)
    result = {
        "artist": data["name"],
        **data["mood"],
        "all_tags": data["tags"],
        "bio_summary": data["bio_summary"],
        "sources": data["sources"],
    }
    # Кэш обязателен: без него каждый запрос гонит MB+LFM+Deezer-цикл
    # (до5 апстрим-вызовов через общий throttle).
    _set_cache(key, result, _ttl(degraded))
    return {"cached": False, **result}


@app.get("/api/bridge/tags")
async def tags(name: str = Query(..., min_length=1, max_length=256)):
    """Все теги артиста + похожие + био + популярность."""
    key = f"tags:{name.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    raw = await _artist_data(name.strip())
    degraded = bool(raw.pop("_degraded", False))
    result = _strip_private(raw)
    _set_cache(key, result, _ttl(degraded))
    return {"cached": False, **result}


async def _mb_release(artist: str, album: str) -> dict[str, Any] | None:
    try:
        await _throttle("mb")
        async with _client() as c:
            r = await c.get(
                f"{MB_API}/release-group",
                params={"query": f'artist:"{artist}" AND release:"{album}"', "fmt": "json", "limit": 1},
            )
            r.raise_for_status()
            groups = r.json().get("release-groups", [])
    except Exception:
        return None
    if not groups:
        return None
    g = groups[0]
    return {
        "title": g.get("title", album),
        "mbid": g.get("id", ""),
        "primary_type": g.get("primary-type", ""),
        "first_release_date": g.get("first-release-date", ""),
    }


@app.get("/api/bridge/track")
async def track(
    artist: str = Query(..., min_length=1, max_length=256),
    title: str = Query(..., min_length=1, max_length=256),
):
    """Теги/настроение/похожие трека: Last.fm, а без него — Deezer."""
    key = f"track:{artist.strip().lower()}:{title.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    info: dict[str, Any] | None = None
    lfm_ok = False
    if LASTFM_API_KEY:
        try:
            cand = await _lfm_entity_info("track.getInfo", artist=artist.strip(), track=title.strip())
            if cand.get("name"):
                info = cand
                lfm_ok = True
        except Exception:
            info = None
    if info is None:
        try:
            dz = await _dz_search_track(artist.strip(), title.strip())
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502,
                                detail=f"Deezer unavailable: {_err_brief(e)}")
        if not dz:
            raise HTTPException(status_code=404, detail="track not found")
        info = {
            "name": dz["name"],
            "artist": dz["artist"],
            "mbid": "",
            "tags": [],
            "mood": _mood_from_tags([]),
            "mood_tags": [],
            "similar": [],
            "summary": "",
            "url": dz["url"],
            "listeners": "",
            "playcount": "",
            "image_url": dz["image_url"],
            "album": dz["album"],
            "duration": dz["duration"],
            "rank": dz["rank"],
            "preview_url": dz["preview_url"],
            "deezer_id": dz["deezer_id"],
        }
    info["sources"] = {"lastfm": lfm_ok, "deezer": bool(info.get("deezer_id"))}
    _set_cache(key, info, _ttl(not lfm_ok))
    return {"cached": False, **info}


@app.get("/api/bridge/album")
async def album(
    album_name: str = Query(..., min_length=1, max_length=256, alias="album"),
    artist: str = Query(..., min_length=1, max_length=256),
):
    """Альбом: Last.fm, а без него — MusicBrainz + Deezer-обложка."""
    key = f"album:{artist.strip().lower()}:{album_name.strip().lower()}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    info: dict[str, Any] | None = None
    lfm_ok = False
    if LASTFM_API_KEY:
        try:
            cand = await _lfm_entity_info("album.getInfo", artist=artist.strip(), album=album_name.strip())
            if cand.get("name"):
                info = cand
                lfm_ok = True
        except Exception:
            info = None
    if info is None:
        rel = await _mb_release(artist.strip(), album_name.strip())
        try:
            dz = await _dz_search_album(artist.strip(), album_name.strip())
        except httpx.HTTPError as e:
            # MB нашёл релиз — отдаём его без Deezer-обложки, а не 502/404.
            if rel:
                dz = None
            else:
                raise HTTPException(status_code=502,
                                    detail=f"Deezer unavailable: {_err_brief(e)}")
        if not rel and not dz:
            raise HTTPException(status_code=404, detail="album not found")
        info = {
            "name": (rel or {}).get("title") or (dz or {}).get("name") or album_name,
            "artist": (dz or {}).get("artist") or artist,
            "mbid": (rel or {}).get("mbid", ""),
            "tags": [],
            "mood": _mood_from_tags([]),
            "mood_tags": [],
            "similar": [],
            "summary": "",
            "url": (dz or {}).get("url", ""),
            "listeners": "",
            "playcount": "",
            "image_url": (dz or {}).get("image_url", ""),
            "nb_tracks": (dz or {}).get("nb_tracks", 0),
            "release_date": (rel or {}).get("first_release_date", "") or (dz or {}).get("release_date", ""),
            "deezer_id": (dz or {}).get("deezer_id", ""),
        }
    info["cover_url"] = (
        f"https://coverartarchive.org/release-group/{info['mbid']}/front-500"
        if info.get("mbid") else ""
    )
    if not info.get("image_url"):
        info["image_url"] = info["cover_url"]
    info["sources"] = {
        "lastfm": lfm_ok,
        "musicbrainz": bool(info.get("mbid")),
        "deezer": bool(info.get("deezer_id")),
    }
    _set_cache(key, info, _ttl(not lfm_ok))
    return {"cached": False, **info}


# --- чарты и топ пользователя ---

@app.get("/api/bridge/chart/artists")
async def chart_artists(limit: int = Query(50, ge=1, le=200)):
    """Глобальный чарт: Last.fm (chart.getTopArtists), без него — Deezer chart."""
    key = f"chart:artists:{limit}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, **hit}
    artists: list[dict[str, Any]] = []
    source = "lastfm"
    lfm_ok = False
    if LASTFM_API_KEY:
        try:
            payload = await _lfm_raw("chart.gettopartists", limit=str(limit))
            artists = _artist_list(payload, "artists")
            lfm_ok = bool(artists)
        except Exception:
            artists = []
    if not artists:
        try:
            payload = await _deezer_get("chart/0/artists", limit=str(limit))
        except (httpx.HTTPError, ValueError) as e:
            raise HTTPException(
                status_code=502,
                detail=f"Last.fm unavailable (API requires Last.fm Pro since 01.12.2026) and Deezer failed: {_err_brief(e)}",
            )
        artists = []
        for a in (payload.get("data") or [])[:limit]:
            if not isinstance(a, dict) or not a.get("name"):
                continue
            norm = _dz_norm_artist(a)
            artists.append({
                "name": norm["name"],
                "mbid": "",
                "listeners": norm["fans"],
                "playcount": "",
                "image_url": norm["image_url"],
                "url": norm["url"],
                "deezer_id": norm["deezer_id"],
                "position": a.get("position"),
            })
        source = "deezer"
    result = {"source": source, "artists": artists}
    _set_cache(key, result, _ttl(not lfm_ok))
    return {"cached": False, **result}


@app.get("/api/bridge/geo/artists")
async def geo_artists(
    country: str = Query("Russian Federation", min_length=2, max_length=64),
    limit: int = Query(50, ge=1, le=200),
):
    """Топ артистов страны (geo.getTopArtists). Доступно только с Last.fm Pro."""
    country = country.strip()
    if country.lower() in ("russia", "rf", "россия"):
        country = "Russian Federation"
    key = f"geo:artists:{country.lower()}:{limit}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, "country": country, "artists": hit}
    try:
        payload = await _lfm_raw("geo.gettopartists", country=country.strip(), limit=str(limit))
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(
            status_code=502,
            detail=f"Last.fm unavailable (API requires Last.fm Pro since 01.12.2026): {_err_brief(e)}",
        )
    artists = _artist_list(payload, "topartists")
    _set_cache(key, artists)
    return {"cached": False, "country": country, "artists": artists}


@app.get("/api/bridge/top-artists")
async def top_artists(
    user: str = Query(..., min_length=1, max_length=128),
    period: str = Query("7day", pattern="^(7day|1month|3month|6month|12month|overall)$"),
    limit: int = Query(50, ge=1, le=200),
):
    """Топ артистов пользователя Last.fm. Доступно только с Last.fm Pro."""
    key = f"top:{user.strip().lower()}:{period}:{limit}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, "user": user, "period": period, "artists": hit}
    try:
        payload = await _lfm_raw(
            "user.gettopartists",
            user=user.strip(), period=period, limit=str(limit),
        )
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(
            status_code=502,
            detail=f"Last.fm unavailable (API requires Last.fm Pro since 01.12.2026): {_err_brief(e)}",
        )
    artists = _artist_list(payload, "topartists")
    _set_cache(key, artists)
    return {"cached": False, "user": user, "period": period, "artists": artists}


# --- Deezer: топ-треки и поиск ---

@app.get("/api/bridge/top-tracks")
async def top_tracks(
    artist: str = Query(..., min_length=1, max_length=256),
    limit: int = Query(10, ge=1, le=50),
):
    """Топ-треки артиста из Deezer."""
    key = f"top-tracks:{artist.strip().lower()}:{limit}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, "artist": artist, "source": "deezer", "tracks": hit}
    try:
        tracks = await _dz_top_tracks(artist.strip(), limit)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502,
                            detail=f"Deezer unavailable: {_err_brief(e)}")
    if not tracks:
        raise HTTPException(status_code=404, detail="artist not found in Deezer")
    _set_cache(key, tracks)
    return {"cached": False, "artist": artist, "source": "deezer", "tracks": tracks}


@app.get("/api/bridge/search")
async def search(
    q: str = Query(..., min_length=1, max_length=256),
    type: str = Query("artist", pattern="^(artist|track|album)$"),
    limit: int = Query(10, ge=1, le=50),
):
    """Поиск в Deezer: type=artist|track|album."""
    key = f"search:{type}:{q.strip().lower()}:{limit}"
    hit = _get_cache(key)
    if hit is not None:
        return {"cached": True, "query": q, "type": type, "source": "deezer", "results": hit}
    try:
        if type == "artist":
            payload = await _deezer_get("search/artist", q=q.strip(), limit=str(limit))
            results: list[dict[str, Any]] = [
                _dz_norm_artist(a) for a in (payload.get("data") or [])
                if isinstance(a, dict) and a.get("name")
            ]
        elif type == "track":
            payload = await _deezer_get("search/track", q=q.strip(), limit=str(limit))
            results = [
                _dz_norm_track(t) for t in (payload.get("data") or [])
                if isinstance(t, dict) and t.get("title")
            ]
        else:
            payload = await _deezer_get("search/album", q=q.strip(), limit=str(limit))
            results = [{
                "title": str(a.get("title") or ""),
                "artist": str((a.get("artist") or {}).get("name") or ""),
                "image_url": _dz_cover(a),
                "nb_tracks": a.get("nb_tracks") or 0,
                "release_date": str(a.get("release_date") or ""),
                "url": str(a.get("link") or ""),
                "deezer_id": str(a.get("id") or ""),
            } for a in (payload.get("data") or []) if isinstance(a, dict) and a.get("title")]
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(status_code=502, detail=f"Deezer unavailable: {_err_brief(e)}")
    _set_cache(key, results)
    return {"cached": False, "query": q, "type": type, "source": "deezer", "results": results}
