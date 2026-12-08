"""Кэш обложек артистов/альбомов из Navidrome.

Subsonic API: /rest/getCoverArt?id={artistId|albumId|songId}&size=300
Возвращает бинарные данные (jpg/png). Мы проксируем через наш бэк и кэшируем
на диск: /server/data/covers/{id}.{ext}
"""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Optional

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services.navidrome.client import SubsonicClient, SubsonicAuth

logger = get_logger("covers")


CACHE_DIR = Path(os.environ.get("KUMAFLOW_COVER_CACHE", "./data/covers"))
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _ext_from(content_type: str | None) -> str:
    if not content_type:
        return "jpg"
    ct = content_type.lower()
    if "png" in ct:
        return "png"
    if "webp" in ct:
        return "webp"
    return "jpg"


def _path_for(cover_id: str, size: int | None = None) -> Path:
    h = hashlib.sha1(cover_id.encode("utf-8")).hexdigest()
    if size:
        return CACHE_DIR / f"{h}_{size}.bin"
    return CACHE_DIR / f"{h}.bin"


def _ext_path_for(cover_id: str, size: int | None = None) -> Path:
    h = hashlib.sha1(cover_id.encode("utf-8")).hexdigest()
    if size:
        return CACHE_DIR / f"{h}_{size}.ext"
    return CACHE_DIR / f"{h}.ext"


def _is_image_bytes(data: bytes) -> bool:
    if not data or len(data) < 8:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return True
    if data.startswith(b"RIFF") and b"WEBP" in data[:12]:
        return True
    if data.startswith(b"BM"):
        return True
    return False


def clear_expired(ttl_days: int = 7, max_mb: int = 2048) -> dict:
    """Очистка старых/лишних как на mobile SafeManager 400/7d."""
    import time

    now = time.time()
    ttl = ttl_days * 86400
    files = [p for p in CACHE_DIR.glob("*.bin")]
    removed = 0
    # TTL
    for p in files:
        try:
            if now - p.stat().st_mtime > ttl:
                p.unlink(missing_ok=True)
                (CACHE_DIR / f"{p.stem}.ext").unlink(missing_ok=True)
                removed += 1
        except Exception:
            pass
    # size cap LRU
    files = [p for p in CACHE_DIR.glob("*.bin")]
    total = sum(p.stat().st_size for p in files if p.exists())
    if total > max_mb * 1024 * 1024:
        files.sort(key=lambda pp: pp.stat().st_mtime)
        for p in files:
            if total <= max_mb * 1024 * 1024:
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                (CACHE_DIR / f"{p.stem}.ext").unlink(missing_ok=True)
                total -= sz
                removed += 1
            except Exception:
                pass
    return {"removed": removed, "remaining": len(list(CACHE_DIR.glob("*.bin")))}


def cached_path(cover_id: str) -> Optional[Path]:
    p = _path_for(cover_id)
    if p.exists():
        return p
    return None


def _auth_params(user: str, password: str) -> dict[str, str]:
    salt = __import__("secrets").token_hex(6)
    token = hashlib.md5(f"{password}{salt}".encode()).hexdigest()
    return {
        "u": user,
        "v": "1.16.1",
        "c": "KumaFlowBrain",
        "f": "json",
        "t": token,
        "s": salt,
    }


def get_cover(cover_id: str, size: int = 300, cfg: dict | None = None) -> bytes | None:
    """Проксировать обложку (для API proxy). Храним per-size, валидим magic bytes."""
    # Сначала size-specific, потом legacy без size
    for cand in (_path_for(cover_id, size), _path_for(cover_id)):
        if cand.exists():
            try:
                data = cand.read_bytes()
                if not _is_image_bytes(data):
                    cand.unlink(missing_ok=True)
                    continue
                try:
                    cand.touch()  # LRU: чистка старых по mtime GC
                except Exception:
                    pass
                return data
            except Exception:
                pass
    if cfg is None:
        cfg = _load_cfg()
    url = (cfg.get("url") or "").rstrip("/")
    user = (cfg.get("user") or "").strip()
    password = (cfg.get("password") or "")
    token = (cfg.get("token") or "").strip()
    if not url or (not user and not token):
        return None
    params = {
        "v": "1.16.1",
        "c": "KumaFlowBrain",
        "f": "json",
    }
    if token:
        params["apiKey"] = token
    else:
        params.update(_auth_params(user, password))
    params.update({"id": cover_id, "size": str(size)})
    try:
        r = httpx.get(f"{url}/rest/getCoverArt", params=params, timeout=20.0)
    except httpx.HTTPError as e:
        logger.warning("cover fetch error: {}", e)
        return None
    if r.status_code != 200 or not r.content:
        return None
    ctype = (r.headers.get("content-type") or "").lower()
    if "json" in ctype or "xml" in ctype:
        return None
    if not _is_image_bytes(r.content):
        return None
    p = _path_for(cover_id, size)
    p.write_bytes(r.content)
    _ext_path_for(cover_id, size).write_text(_ext_from(r.headers.get("content-type")))
    # также кладём legacy для совместимости
    legacy = _path_for(cover_id)
    if not legacy.exists():
        try:
            legacy.write_bytes(r.content)
            _ext_path_for(cover_id).write_text(_ext_from(r.headers.get("content-type")))
        except Exception:
            pass
    return r.content


def _load_cfg() -> dict:
    """Конфиг медиа-сервера: сначала БД (веб-UI), иначе env."""
    try:
        from app.db.database import session_scope
        from app.services.media_server import get_media_server_config

        with session_scope() as db:
            return dict(get_media_server_config(db))
    except Exception:
        pass
    s = get_settings()
    return {
        "type": s.media_server_type,
        "url": s.navidrome_url,
        "user": s.navidrome_user,
        "password": s.navidrome_password,
        "token": "",
    }


def get_disk_cover(track_path: str | None) -> bytes | None:
    """Встроенная обложка из аудиофайла (для треков с диска)."""
    if not track_path or not os.path.isfile(track_path):
        return None
    try:
        from mutagen import File as _MutagenFile

        audio = _MutagenFile(track_path)
    except Exception:
        return None
    if audio is None:
        return None
    try:
        # MP3/APIC, FLAC/MP4 covr, Vorbis METADATA_BLOCK_PICTURE
        if hasattr(audio, "tags") and audio.tags:
            for key in ("APIC:", "APIC:Cover", "covr", "METADATA_BLOCK_PICTURE"):
                for k in list(audio.tags.keys()):
                    if k == key or k.startswith("APIC"):
                        v = audio.tags[k]
                        vals = v if isinstance(v, list) else [v]
                        for item in vals:
                            data = getattr(item, "data", None)
                            if data:
                                return bytes(data)
                            if isinstance(item, (bytes, bytearray)):
                                # base64 picture block (vorbis)
                                import base64

                                try:
                                    raw = base64.b64decode(bytes(item))
                                    # FLAC picture: skip header (32+len bytes); ищем JPEG/PNG сигнатуру
                                    for sig in (b"\xff\xd8\xff", b"\x89PNG"):
                                        i = raw.find(sig)
                                        if i > 0:
                                            return raw[i:]
                                    return raw
                                except Exception:
                                    continue
    except Exception:
        return None
    return None


def cached_content_type(cover_id: str, size: int | None = None) -> str:
    for cand in (_ext_path_for(cover_id, size), _ext_path_for(cover_id)):
        if cand.exists():
            ct = cand.read_text().strip()
            return {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ct, "image/jpeg")
    return "image/jpeg"


def resolve_track_cover_id(db, track) -> str | None:
    """Обложка трека с фолбэком: своя → альбома → соседа по альбому.

    Navidrome обычно не отдаёт song-level coverArt, поэтому у большинства
    треков cover_art_id пустой, а у альбома — есть. Без фолбэка UI
    показывает прозрачный плейсхолдер (пустые квадраты в волне).
    """
    try:
        own = (getattr(track, "cover_art_id", None) or "").strip()
        if own:
            return own
        album_ext = (getattr(track, "album_external_id", None) or "").strip()
        server_id = str(getattr(track, "server_id", "") or "")
        if not album_ext or not server_id:
            return None
        from app.db.models import Album, Track as _Track

        alb = db.query(Album).filter_by(server_id=server_id, external_id=album_ext).first()
        if alb is not None and (alb.cover_art_id or "").strip():
            return str(alb.cover_art_id).strip()
        sib = db.query(_Track.cover_art_id).filter(
            _Track.server_id == server_id,
            _Track.album_external_id == album_ext,
            _Track.cover_art_id.isnot(None),
            _Track.cover_art_id != "",
        ).first()
        if sib and sib[0]:
            return str(sib[0]).strip()
    except Exception:
        pass
    return None
    return "image/jpeg"


def resolve_track_covers(db, tracks: list[object]) -> dict[str, str | None]:
    """Batch-вариант `resolve_track_cover_id` для набора треков.

    Приоритет для каждого трека сохраняется: own → album → sibling → None.
    Чтение album / sibling выполняется одним запросом на весь набор, а не
    1–2 SQL на каждый результат. Best-effort semantics совпадают с single
    helper: проблема одного fallback-запроса не должна ломать выдачу волны.
    """
    result: dict[str, str | None] = {}
    pending: list[tuple[str, str, str]] = []  # track_id, server_id, album_ext
    seen_tracks: set[str] = set()

    for track in tracks or []:
        track_id = str(getattr(track, "id", "") or "")
        if not track_id or track_id in seen_tracks:
            continue
        seen_tracks.add(track_id)

        own = (getattr(track, "cover_art_id", None) or "").strip()
        if own:
            result[track_id] = own
            continue

        album_ext = (getattr(track, "album_external_id", None) or "").strip()
        server_id = str(getattr(track, "server_id", "") or "")
        if not album_ext or not server_id:
            result[track_id] = None
            continue

        result[track_id] = None  # filled below when album/sibling has cover
        pending.append((track_id, server_id, album_ext))

    if not pending:
        return result

    from sqlalchemy import or_

    from app.db.models import Album, Track as _Track

    pairs = {(server_id, album_ext) for _, server_id, album_ext in pending}

    album_covers: dict[tuple[str, str], str] = {}
    try:
        conditions = [
            (Album.server_id == server_id) & (Album.external_id == album_ext)
            for server_id, album_ext in pairs
        ]
        rows = db.query(Album).filter(or_(*conditions)).all()
        for alb in rows:
            key = (str(alb.server_id or ""), str(alb.external_id or ""))
            cover = (alb.cover_art_id or "").strip()
            if key in pairs and cover:
                album_covers[key] = cover
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        album_covers = {}

    keys_needed = {
        (server_id, album_ext)
        for _, server_id, album_ext in pending
        if (server_id, album_ext) not in album_covers
    }
    sibling_covers: dict[tuple[str, str], str] = {}
    if keys_needed:
        server_ids = sorted({server_id for server_id, _ in keys_needed})
        album_exts = sorted({album_ext for _, album_ext in keys_needed})
        try:
            rows = (
                db.query(_Track.server_id, _Track.album_external_id, _Track.cover_art_id)
                .filter(
                    _Track.server_id.in_(server_ids),
                    _Track.album_external_id.in_(album_exts),
                    _Track.cover_art_id.isnot(None),
                    _Track.cover_art_id != "",
                )
                .all()
            )
            for server_id, album_ext, cover in rows:
                key = (str(server_id or ""), str(album_ext or ""))
                if key not in keys_needed or key in sibling_covers:
                    continue
                if cover:
                    sibling_covers[key] = str(cover).strip()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            sibling_covers = {}

    for track_id, server_id, album_ext in pending:
        key = (server_id, album_ext)
        if key in album_covers:
            result[track_id] = album_covers[key]
        elif key in sibling_covers:
            result[track_id] = sibling_covers[key]
        else:
            result[track_id] = None

    return result


async def prefetch_artist_covers(artist_ids: list[str]) -> int:
    """Параллельно дёргает обложки артистов из Navidrome и кэширует."""
    cfg = _load_cfg()
    url = (cfg.get("url") or "").rstrip("/")
    user = (cfg.get("user") or "").strip()
    password = cfg.get("password") or ""
    if not url or not user:
        return 0
    token = (cfg.get("token") or "")
    auth = SubsonicAuth(user=user, password=password, api_key=token)

    async with SubsonicClient(url, auth) as client:
        sem = asyncio.Semaphore(4)

        async def one(aid: str) -> bool:
            async with sem:
                try:
                    # нет прямого бинарного метода в нашем клиенте — используем httpx
                    params = _auth_params(user, password)
                    params.update({"id": aid, "size": "300"})
                    r = await client._client.get(
                        f"{url}/rest/getCoverArt",
                        params=params,
                    )
                    if r.status_code == 200 and r.content:
                        p = _path_for(aid)
                        p.write_bytes(r.content)
                        _ext_path_for(aid).write_text(_ext_from(r.headers.get("content-type")))
                        return True
                except Exception as e:  # noqa: BLE001
                    logger.debug("prefetch {} failed: {}", aid, e)
            return False

        results = await asyncio.gather(*[one(a) for a in artist_ids])
        return sum(1 for x in results if x)
