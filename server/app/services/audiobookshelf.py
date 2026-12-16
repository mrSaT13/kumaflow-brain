"""Audiobookshelf: настройки, прокси и нормализация каталога книг.

Мозг — единственная точка, которая знает адрес и токен ABS. Клиенты ходят в
`/api/audiobooks/*` со своим обычным brain-токеном. В `tracks` ничего не
пишется: книги не участвуют в Sonic/CLAP/Сонаре и рекомендациях.

Токен ABS хранится шифром Fernet в Vault (`AppSetting.audiobookshelf.token_enc`),
как токен Яндекс Музыки. Env `AUDIOBOOKSHELF_URL/TOKEN` — fallback первого
запуска и для compose.
"""
from __future__ import annotations

import base64
import html as _html
import os
import re
import threading
import time
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.orm import Session

from app.core.logging import get_logger

logger = get_logger("audiobookshelf")

SETTING_KEY = "audiobookshelf"

# Кэш в памяти процесса: (key) -> (expires_at, value)
_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()
_LIBS_TTL = 60.0
_PAGE_TTL = 30.0
_DETAIL_TTL = 15.0


class AbsError(Exception):
    """Ошибка обращения к Audiobookshelf (человекочитаемый текст)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AbsNotFound(AbsError):
    pass


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

def _norm_url(u: Any) -> str:
    s = str(u or "").strip().rstrip("/")
    if not s:
        return ""
    if not s.startswith("http://") and not s.startswith("https://"):
        s = "http://" + s
    return s


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def _encrypt_token(token: str) -> str:
    from app.services import vault as _vault

    _vault.ensure_vault_key()
    return base64.b64encode(_vault.encrypt_password(token)).decode("ascii")


def _decrypt_token(blob: Any) -> str:
    if not blob:
        return ""
    try:
        from app.services import vault as _vault

        return _vault.decrypt_password(base64.b64decode(str(blob)))
    except Exception as e:  # noqa: BLE001
        logger.warning("ABS token decrypt failed: {}", e)
        return ""


def _env_cfg() -> dict[str, Any]:
    url = ""
    token = ""
    enabled = True
    try:
        from app.core.config import get_settings

        s = get_settings()
        url = (s.audiobookshelf_url or "").strip()
        token = (s.audiobookshelf_token or "").strip()
        enabled = bool(getattr(s, "audiobookshelf_enabled", True))
    except Exception:
        pass
    if not url:
        url = os.getenv("AUDIOBOOKSHELF_URL") or os.getenv("ABS_URL") or ""
    if not token:
        token = os.getenv("AUDIOBOOKSHELF_TOKEN") or os.getenv("ABS_TOKEN") or ""
    url = _norm_url(url)
    token = token.strip()
    return {"url": url, "token": token, "enabled": enabled}


def get_abs_config(db: Session, *, include_secrets: bool = True) -> dict[str, Any]:
    """Конфиг ABS: сначала БД, затем env. С секретами — для внутренних вызовов."""
    row = db.get(_get_setting_model(), SETTING_KEY)
    db_val = row.value if row is not None and isinstance(row.value, dict) else {}
    source = "none"
    url = ""
    enabled = False
    token = ""
    has_token = False
    if db_val and db_val.get("url"):
        source = "db"
        url = _norm_url(db_val.get("url"))
        enabled = bool(db_val.get("enabled", True))
        enc = db_val.get("token_enc") or ""
        has_token = bool(enc)
        if include_secrets and enc:
            token = _decrypt_token(enc)
    if not url:
        env = _env_cfg()
        if env["url"]:
            source = "env"
            url = env["url"]
            enabled = bool(env["enabled"])
            has_token = bool(env["token"])
            if include_secrets:
                token = env["token"]
    out: dict[str, Any] = {
        "configured": bool(url and has_token),
        "enabled": bool(enabled),
        "url": url,
        "has_token": bool(has_token),
        "source": source,
    }
    if include_secrets:
        out["token"] = token
    return out


def _get_setting_model():
    from app.db.models import AppSetting

    return AppSetting


def cfg_ready(cfg: dict[str, Any]) -> bool:
    return bool(cfg and cfg.get("enabled") and cfg.get("url") and cfg.get("token"))


def save_abs_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Сохранить настройки. Пустой token = оставить прежний; clear_token — стереть."""
    AppSetting = _get_setting_model()
    existing = get_abs_config(db, include_secrets=True)
    clear_token = _truthy(payload.get("clear_token"))
    token_in = payload.get("token")
    if clear_token:
        token = ""
    elif isinstance(token_in, str) and token_in.strip():
        token = token_in.strip()
    else:
        token = existing.get("token") or ""

    raw_url = payload.get("url") if "url" in (payload or {}) else existing.get("url")
    url = _norm_url(raw_url)
    if not url:
        raise ValueError("URL Audiobookshelf обязателен")
    if "enabled" in (payload or {}):
        enabled = _truthy(payload.get("enabled"))
    else:
        enabled = bool(existing.get("enabled")) if existing.get("source") == "db" else True

    value = {
        "url": url,
        "enabled": enabled,
        "token_enc": _encrypt_token(token) if token else "",
    }
    row = db.get(AppSetting, SETTING_KEY)
    if row is None:
        row = AppSetting(key=SETTING_KEY, value=value)
        db.add(row)
    else:
        row.value = value
    db.commit()
    _cache_clear()
    return get_abs_config(db, include_secrets=False)


# ---------------------------------------------------------------------------
# Кэш
# ---------------------------------------------------------------------------

def _cache_get(key: str) -> Any | None:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        expires, value = hit
        if expires <= time.monotonic():
            _CACHE.pop(key, None)
            return None
        return value


def _cache_put(key: str, value: Any, ttl: float) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) > 512:
            _CACHE.clear()
        _CACHE[key] = (time.monotonic() + ttl, value)


def _cache_clear() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _cfg_key(cfg: dict[str, Any]) -> str:
    import hashlib

    raw = f"{cfg.get('url')}|{cfg.get('token')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# HTTP к ABS
# ---------------------------------------------------------------------------

def _abs_headers(cfg: dict[str, Any]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {cfg.get('token') or ''}",
        "Accept": "application/json",
    }


def _request_json(
    cfg: dict[str, Any],
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    timeout: float = 12.0,
) -> Any:
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    url = (cfg.get("url") or "").rstrip("/") + path
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            r = client.request(
                method, url, headers=_abs_headers(cfg), params=params, json=json_body
            )
    except httpx.HTTPError as e:
        raise AbsError(f"Audiobookshelf недоступен: {e}") from e
    if r.status_code in (401, 403):
        raise AbsError("Audiobookshelf отклонил токен (401/403)", status_code=r.status_code)
    if r.status_code == 404:
        raise AbsNotFound("Не найдено в Audiobookshelf", status_code=404)
    if r.status_code >= 400:
        raise AbsError(
            f"Audiobookshelf ответил {r.status_code}: {(r.text or '')[:180]}",
            status_code=r.status_code,
        )
    if r.status_code == 204 or not (r.content or b"").strip():
        return {}
    try:
        return r.json()
    except Exception as e:  # noqa: BLE001
        raise AbsError("Audiobookshelf вернул не JSON") from e


# ---------------------------------------------------------------------------
# Нормализация
# ---------------------------------------------------------------------------

def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        n = float(v)
        if n != n:  # NaN
            return default
        return n
    except (TypeError, ValueError):
        return default


def _strip_html(s: Any) -> str:
    t = str(s or "")
    if not t:
        return ""
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = _html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _media_of(item: dict[str, Any]) -> dict[str, Any]:
    if isinstance(item.get("libraryItem"), dict):
        item = item["libraryItem"]
    m = item.get("media")
    return m if isinstance(m, dict) else {}


def _unwrap(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Вернуть (item-с-media, progress-источник) для разных форм ответов ABS."""
    li = item.get("libraryItem") if isinstance(item.get("libraryItem"), dict) else item
    prog_src: dict[str, Any] = {}
    for cand in (li, item):
        if isinstance(cand, dict) and any(
            k in cand for k in ("userMediaProgress", "mediaProgress", "currentTime", "progress")
        ):
            prog_src = cand
            break
    return li, prog_src


def _duration_of(item: dict[str, Any]) -> float:
    media = _media_of(item)
    dur = _f(media.get("duration"))
    if dur > 0:
        return dur
    dur = _f(item.get("duration"))
    if dur > 0:
        return dur
    files = media.get("audioFiles") or []
    if isinstance(files, list):
        return sum(_f(f.get("duration")) for f in files if isinstance(f, dict))
    return 0.0


def normalize_progress(
    item: dict[str, Any], *, duration: float | None = None
) -> dict[str, Any]:
    """Прогресс ABS в единый вид (current_sec/fraction/is_finished/last_update)."""
    li, src = _unwrap(item)
    dur = _f(duration) if duration else _duration_of(li)
    if dur <= 0:
        dur = _duration_of(item)
    p: dict[str, Any] = {}
    for key in ("userMediaProgress", "mediaProgress"):
        val = src.get(key)
        if isinstance(val, dict):
            p = dict(val)
            break
    if not p:
        val = src.get("progress")
        if isinstance(val, dict):
            p = dict(val)
        elif isinstance(val, (int, float)):
            p = {"progress": val}
    # Некоторые ответы (items-in-progress, /api/me/progress) кладут поля наверх.
    for key in ("currentTime", "isFinished", "lastUpdate", "updatedAt", "duration"):
        if key in src and src.get(key) is not None and key not in p:
            p[key] = src.get(key)
    if p.get("duration") and dur <= 0:
        dur = _f(p.get("duration"))

    cur = _f(p.get("currentTime"), -1.0)
    frac = _f(p.get("progress"), -1.0)
    if dur > 0:
        if cur < 0 and frac >= 0:
            cur = frac * dur if frac <= 1.0 else min(frac, dur)
        if cur < 0:
            cur = 0.0
        if frac < 0:
            frac = (cur / dur) if dur > 0 else 0.0
        elif frac > 1.0:
            frac = (frac / dur) if dur > 0 else 0.0
        if cur <= 0 and frac > 0:
            cur = frac * dur
    else:
        cur = max(cur, 0.0)
        frac = 0.0
    frac = min(max(frac, 0.0), 1.0)
    explicit = p.get("isFinished")
    is_finished = bool(explicit) if isinstance(explicit, bool) else (frac >= 0.99)
    if is_finished:
        frac = 1.0
    last_update = int(_f(p.get("lastUpdate") or p.get("updatedAt"), 0.0))
    return {
        "current_sec": round(cur, 3),
        "duration_sec": round(dur, 3),
        "fraction": round(frac, 4),
        "is_finished": bool(is_finished),
        "last_update": last_update,
    }


def _meta_of(item: dict[str, Any]) -> dict[str, Any]:
    media = _media_of(item)
    meta = media.get("metadata")
    return meta if isinstance(meta, dict) else {}


def normalize_book(item: dict[str, Any]) -> dict[str, Any]:
    """Карточка книги в едином формате мозга."""
    li, _ = _unwrap(item)
    media = _media_of(li)
    meta = _meta_of(li)
    item_id = str(
        li.get("id") or item.get("libraryItemId") or item.get("id") or ""
    )
    title = str(meta.get("title") or li.get("title") or "").strip() or "Без названия"

    authors = meta.get("authors")
    if isinstance(authors, list) and authors:
        author = ", ".join(
            str(a.get("name") if isinstance(a, dict) else a) for a in authors
            if (a.get("name") if isinstance(a, dict) else a)
        )
    else:
        author = str(
            meta.get("authorName") or meta.get("author") or li.get("author") or ""
        ).strip()

    narrators = meta.get("narrators")
    if isinstance(narrators, list) and narrators:
        narrator = ", ".join(str(n) for n in narrators if n)
    else:
        narrator = str(meta.get("narratorName") or "").strip()

    series_out: list[dict[str, str]] = []
    series_raw = meta.get("series")
    if isinstance(series_raw, list):
        for s in series_raw:
            if isinstance(s, dict):
                series_out.append({
                    "name": str(s.get("name") or s.get("series") or "").strip(),
                    "sequence": str(s.get("sequence") or s.get("book") or "").strip(),
                })
            elif s:
                series_out.append({"name": str(s), "sequence": ""})
    elif isinstance(series_raw, str) and series_raw.strip():
        series_out.append({"name": series_raw.strip(), "sequence": ""})

    description = _strip_html(
        meta.get("descriptionPlain") or meta.get("description") or li.get("description")
    )
    genres = meta.get("genres") if isinstance(meta.get("genres"), list) else []
    genres = [str(g) for g in genres if g]

    duration = _duration_of(li)
    progress = normalize_progress(li, duration=duration)

    raw_chapters = media.get("chapters")
    chapters_count = len(raw_chapters) if isinstance(raw_chapters, list) else 0
    files = media.get("audioFiles")
    files_count = len(files) if isinstance(files, list) else 0
    if chapters_count == 0:
        if files_count > 1:
            chapters_count = files_count
        elif files_count == 1:
            chapters_count = 1

    return {
        "id": item_id,
        "title": title,
        "author": author,
        "narrator": narrator,
        "series": series_out,
        "description": description,
        "publisher": str(meta.get("publisher") or "").strip(),
        "year": meta.get("publishedYear") or meta.get("year"),
        "language": str(meta.get("language") or "").strip(),
        "genres": genres,
        "duration_sec": round(duration, 3),
        "cover_url": f"/api/audiobooks/covers/{quote(item_id, safe='')}",
        "progress": progress,
        "chapters_count": chapters_count,
        "audio_files_count": files_count,
        "added_at": int(_f(li.get("addedAt") or media.get("addedAt"), 0.0)),
        "updated_at": int(_f(li.get("updatedAt") or media.get("updatedAt"), 0.0)),
    }


def build_chapters_and_parts(
    item: dict[str, Any], item_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Главы + плоские `parts` (глава × файл), уже готовые для плеера.

    Возвращает (chapters, parts, audio_files). Главы в секундах от начала книги,
    `parts[].file_start/file_end` — внутри своего аудиофайла.
    """
    li, _ = _unwrap(item)
    media = _media_of(li)
    meta = _meta_of(li)
    raw_files = media.get("audioFiles")
    raw_files = raw_files if isinstance(raw_files, list) else []

    files: list[dict[str, Any]] = []
    for idx, f in enumerate(raw_files):
        if not isinstance(f, dict):
            continue
        fid_raw = f.get("ino")
        if fid_raw is None or str(fid_raw).strip() == "":
            fid_raw = f.get("id") or ""
        fid = str(fid_raw) if fid_raw is not None else ""
        fm = f.get("metadata") if isinstance(f.get("metadata"), dict) else {}
        filename = str(
            fm.get("filename") or f.get("filename") or f.get("title") or f"Файл {idx + 1}"
        )
        files.append({
            "index": idx,
            "id": fid,
            "filename": filename,
            "duration_sec": _f(f.get("duration")),
        })

    total_dur = _f(media.get("duration")) or _f(li.get("duration"))
    if total_dur <= 0:
        total_dur = sum(f["duration_sec"] for f in files)
    # Если у файлов нет длительностей, а общая есть — делим поровну.
    if files and total_dur > 0:
        lost = [f for f in files if f["duration_sec"] <= 0]
        known = sum(f["duration_sec"] for f in files if f["duration_sec"] > 0)
        if lost:
            rest = max(total_dur - known, 0.0)
            share = rest / len(lost) if rest > 0 else total_dur / len(files)
            for f in lost:
                f["duration_sec"] = share
    starts: list[float] = []
    acc = 0.0
    for f in files:
        starts.append(acc)
        acc += max(f["duration_sec"], 0.0)
    if total_dur <= 0:
        total_dur = acc

    # --- сырые главы ---
    raw_chapters: list[dict[str, Any]] = []
    top_chapters = media.get("chapters")
    if isinstance(top_chapters, list) and top_chapters:
        raw_chapters = [c for c in top_chapters if isinstance(c, dict)]
    if not raw_chapters:
        # audioFiles[].chapters (обычно относительные — сдвигаем на начало файла)
        for i, rf in enumerate(raw_files):
            if not isinstance(rf, dict):
                continue
            fch = rf.get("chapters")
            if isinstance(fch, list) and fch:
                off = starts[i] if i < len(starts) else 0.0
                for c in fch:
                    if isinstance(c, dict):
                        c2 = dict(c)
                        c2["start"] = _f(c.get("start")) + off
                        c2["end"] = _f(c.get("end")) + off
                        raw_chapters.append(c2)
        if raw_chapters:
            top_chapters = []

    chapters: list[dict[str, Any]] = []
    if raw_chapters:
        for i, ch in enumerate(raw_chapters):
            st = max(_f(ch.get("start")), 0.0)
            en = ch.get("end")
            en_f = _f(en, -1.0) if en is not None else -1.0
            if en_f <= st:
                # следующая глава или конец книги
                nxt = None
                if i + 1 < len(raw_chapters):
                    nxt = _f(raw_chapters[i + 1].get("start"), -1.0)
                en_f = nxt if (nxt is not None and nxt > st) else (total_dur or st)
            title = str(ch.get("title") or f"Глава {i + 1}").strip() or f"Глава {i + 1}"
            chapters.append({
                "index": len(chapters),
                "title": title,
                "start": round(st, 3),
                "end": round(en_f, 3),
                "duration": round(max(en_f - st, 0.0), 3),
            })
    elif len(files) > 1:
        for i, f in enumerate(files):
            st = starts[i]
            en = st + max(f["duration_sec"], 0.0)
            chapters.append({
                "index": i,
                "title": f["filename"] or f"Глава {i + 1}",
                "start": round(st, 3),
                "end": round(en, 3),
                "duration": round(max(en - st, 0.0), 3),
            })
    elif len(files) == 1:
        chapters.append({
            "index": 0,
            "title": str(meta.get("title") or "Книга"),
            "start": 0.0,
            "end": round(max(total_dur, files[0]["duration_sec"], 0.0), 3),
            "duration": round(max(total_dur, files[0]["duration_sec"], 0.0), 3),
        })
    elif total_dur > 0:
        chapters.append({
            "index": 0,
            "title": str(meta.get("title") or "Книга"),
            "start": 0.0,
            "end": round(total_dur, 3),
            "duration": round(total_dur, 3),
        })

    # --- главы -> файлы (parts) ---
    parts: list[dict[str, Any]] = []
    eps = 0.01
    if files and chapters:
        for ch in chapters:
            overlaps: list[tuple[int, float, float]] = []
            for fi, f in enumerate(files):
                fs = starts[fi]
                fe = fs + max(f["duration_sec"], 0.0)
                if fe <= ch["start"] + eps:
                    continue
                if fs >= ch["end"] - eps:
                    break
                os_ = max(ch["start"], fs)
                oe = min(ch["end"], fe)
                if oe - os_ > eps:
                    overlaps.append((fi, os_, oe))
            if not overlaps:
                # Нулевая/кривая длительность: цепляем к ближайшему файлу.
                fi = 0
                for j in range(len(files)):
                    if starts[j] <= ch["start"] + eps:
                        fi = j
                f = files[fi]
                fs = starts[fi]
                dur = max(f["duration_sec"], 0.0)
                rel_s = min(max(ch["start"] - fs, 0.0), max(dur - eps, 0.0))
                rel_e = min(max(ch["end"] - fs, rel_s + eps), dur) if dur > 0 else rel_s
                if rel_e <= rel_s:
                    rel_e = min(rel_s + max(ch["duration"], 0.0), dur) if dur > 0 else rel_s
                overlaps = [(fi, fs + rel_s, fs + rel_e)]
            count = len(overlaps)
            for k, (fi, os_, oe) in enumerate(overlaps):
                f = files[fi]
                fs = starts[fi]
                fid_q = quote(f["id"], safe="")
                title = ch["title"]
                if count > 1:
                    title = f"{title} · часть {k + 1}"
                parts.append({
                    "index": len(parts),
                    "chapter_index": ch["index"],
                    "part_index": k,
                    "part_count": count,
                    "title": title,
                    "start": round(os_, 3),
                    "end": round(oe, 3),
                    "duration": round(max(oe - os_, 0.0), 3),
                    "file_id": f["id"],
                    "file_index": fi,
                    "file_start": round(max(os_ - fs, 0.0), 3),
                    "file_end": round(max(oe - fs, 0.0), 3),
                    "stream_path": (
                        f"/api/audiobooks/books/{quote(item_id, safe='')}"
                        f"/stream?file={fid_q}"
                    ),
                })
    return chapters, parts, files


# ---------------------------------------------------------------------------
# Чтение каталога
# ---------------------------------------------------------------------------

def list_libraries(db: Session, *, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    key = f"libs:{_cfg_key(cfg)}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    data = _request_json(cfg, "GET", "/api/libraries")
    raw = data.get("libraries") if isinstance(data, dict) else data
    raw = raw if isinstance(raw, list) else []
    out = []
    for lib in raw:
        if not isinstance(lib, dict):
            continue
        out.append({
            "id": str(lib.get("id") or ""),
            "name": str(lib.get("name") or "Библиотека"),
            "media_type": str(lib.get("mediaType") or lib.get("media_type") or ""),
        })
    _cache_put(key, out, _LIBS_TTL)
    return out


def _pick_library(db: Session, cfg: dict[str, Any], library_id: str = "") -> str:
    if library_id:
        return library_id
    libs = list_libraries(db, cfg=cfg)
    for lib in libs:
        mt = (lib.get("media_type") or "").lower()
        if mt in ("book", "books", "audiobook"):
            return str(lib["id"])
    return str(libs[0]["id"]) if libs else ""


def _fetch_items_page(
    cfg: dict[str, Any],
    library_id: str,
    page: int,
    limit: int,
    *,
    sort: str = "addedAt",
    desc: bool = True,
) -> dict[str, Any]:
    key = f"items:{_cfg_key(cfg)}:{library_id}:{page}:{limit}:{sort}:{int(desc)}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    params = {
        "limit": int(limit),
        "page": int(page),
        "sort": sort or "addedAt",
        "desc": 1 if desc else 0,
        "expanded": 1,
        "include": "progress,media",
    }
    data = _request_json(cfg, "GET", f"/api/libraries/{quote(library_id, safe='')}/items", params=params)
    out = data if isinstance(data, dict) else {"results": data}
    _cache_put(key, out, _PAGE_TTL)
    return out


def _items_of(page_data: dict[str, Any]) -> list[dict[str, Any]]:
    for k in ("results", "items", "books"):
        v = page_data.get(k)
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    return []


def _matches_filter(book: dict[str, Any], flt: str) -> bool:
    prog = book.get("progress") or {}
    frac = _f(prog.get("fraction"))
    fin = bool(prog.get("is_finished"))
    if flt == "in_progress":
        return frac > 0.001 and not fin
    if flt == "finished":
        return fin
    if flt == "not_started":
        return frac <= 0.001 and not fin
    return True


def list_books(
    db: Session,
    *,
    library_id: str = "",
    q: str = "",
    filter: str = "all",
    page: int = 0,
    limit: int = 50,
    sort: str = "addedAt",
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    lib_id = _pick_library(db, cfg, library_id)
    if not lib_id:
        return {"items": [], "total": 0, "page": max(0, int(page)),
                "limit": int(limit), "has_more": False, "library_id": ""}
    page = max(0, int(page))
    limit = min(max(1, int(limit)), 100)
    flt = (filter or "all").strip().lower()
    q = (q or "").strip()

    if q:
        data = _request_json(
            cfg, "GET",
            f"/api/libraries/{quote(lib_id, safe='')}/search",
            params={"q": q, "limit": 100},
        )
        raw = []
        if isinstance(data, dict):
            for k in ("book", "books", "results", "items"):
                if isinstance(data.get(k), list):
                    raw = [x for x in data[k] if isinstance(x, dict)]
                    break
        books = [normalize_book(x) for x in raw]
        books = [b for b in books if _matches_filter(b, flt)]
        total = len(books)
        start = page * limit
        chunk = books[start:start + limit]
        return {
            "items": chunk, "total": total, "page": page, "limit": limit,
            "has_more": start + limit < total, "library_id": lib_id,
        }

    if flt == "all":
        data = _fetch_items_page(cfg, lib_id, page, limit, sort=sort)
        items = [normalize_book(x) for x in _items_of(data)]
        total_raw = data.get("total")
        try:
            total = int(total_raw) if total_raw is not None else len(items)
        except (TypeError, ValueError):
            total = len(items)
        has_more = bool(data.get("hasMore")) if "hasMore" in data else (page + 1) * limit < total
        return {
            "items": items, "total": total, "page": page, "limit": limit,
            "has_more": has_more, "library_id": lib_id,
        }

    # Фильтр по прогрессу: ABS не везде умеет filter=in_progress — сканируем
    # страницы (до 500 книг) и фильтруем на сервере. Кэш страниц 30с.
    matched: list[dict[str, Any]] = []
    scan_limit = 500
    step = 100
    scanned = 0
    api_page = 0
    while scanned < scan_limit:
        data = _fetch_items_page(cfg, lib_id, api_page, step, sort=sort)
        raw_items = _items_of(data)
        if not raw_items:
            break
        for x in raw_items:
            book = normalize_book(x)
            if _matches_filter(book, flt):
                matched.append(book)
        scanned += len(raw_items)
        has_more_raw = bool(data.get("hasMore")) if "hasMore" in data else True
        if "total" in data:
            try:
                has_more_raw = scanned < int(data.get("total") or 0)
            except (TypeError, ValueError):
                pass
        if not has_more_raw or len(raw_items) < step:
            break
        api_page += 1
    total = len(matched)
    start = page * limit
    chunk = matched[start:start + limit]
    return {
        "items": chunk, "total": total, "page": page, "limit": limit,
        "has_more": start + limit < total, "library_id": lib_id,
    }


def get_book_detail(
    db: Session, item_id: str, *, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    key = f"detail:{_cfg_key(cfg)}:{item_id}"
    raw = _cache_get(key)
    if raw is None:
        raw = _request_json(
            cfg, "GET", f"/api/items/{quote(item_id, safe='')}",
            params={"expanded": 1, "include": "progress,media"},
        )
        if not isinstance(raw, dict):
            raise AbsError("Audiobookshelf вернул неожиданный ответ по книге")
        _cache_put(key, raw, _DETAIL_TTL)
    book = normalize_book(raw)
    chapters, parts, files = build_chapters_and_parts(raw, item_id)
    book["chapters"] = chapters
    book["parts"] = parts
    book["audio_files"] = [
        {"id": f["id"], "filename": f["filename"],
         "duration_sec": round(max(f["duration_sec"], 0.0), 3)}
        for f in files
    ]
    book["chapters_count"] = len(chapters) or book.get("chapters_count", 0)
    book["audio_files_count"] = len(files) or book.get("audio_files_count", 0)
    return book


def list_continue(
    db: Session, *, limit: int = 12, cfg: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    limit = min(max(1, int(limit)), 50)
    data = _request_json(cfg, "GET", "/api/me/items-in-progress")
    raw: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for k in ("items", "libraryItems", "results", "data"):
            if isinstance(data.get(k), list):
                raw = [x for x in data[k] if isinstance(x, dict)]
                if raw:
                    break
    books = [normalize_book(x) for x in raw]
    books = [b for b in books if not (b.get("progress") or {}).get("is_finished")]
    books.sort(key=lambda b: int((b.get("progress") or {}).get("last_update") or 0), reverse=True)
    if books:
        return books[:limit]
    # Фолбэк: нет /api/me/items-in-progress (старый ABS) — фильтруем каталог.
    lib_id = _pick_library(db, cfg)
    if not lib_id:
        return []
    out: list[dict[str, Any]] = []
    for api_page in range(3):
        try:
            page_data = _fetch_items_page(cfg, lib_id, api_page, 100, sort="addedAt")
        except AbsError:
            break
        for x in _items_of(page_data):
            b = normalize_book(x)
            prog = b.get("progress") or {}
            if _f(prog.get("fraction")) > 0.001 and not prog.get("is_finished"):
                out.append(b)
        if len(out) >= limit:
            break
    out.sort(key=lambda b: int((b.get("progress") or {}).get("last_update") or 0), reverse=True)
    return out[:limit]


# ---------------------------------------------------------------------------
# Прогресс
# ---------------------------------------------------------------------------

def get_progress(
    db: Session, item_id: str, *, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    data = _request_json(cfg, "GET", f"/api/me/progress/{quote(item_id, safe='')}")
    if not isinstance(data, dict):
        data = {}
    prog = normalize_progress({**data, "media": {}})
    if prog["duration_sec"] <= 0:
        try:
            detail = get_book_detail(db, item_id, cfg=cfg)
            prog["duration_sec"] = _f(detail.get("duration_sec"))
            if prog["duration_sec"] > 0 and prog["fraction"] == 0 and prog["current_sec"] > 0:
                prog["fraction"] = round(min(prog["current_sec"] / prog["duration_sec"], 1.0), 4)
        except AbsError:
            pass
    return prog


def save_progress(
    db: Session,
    item_id: str,
    *,
    current_sec: float,
    duration_sec: float | None = None,
    is_finished: bool | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = cfg or get_abs_config(db, include_secrets=True)
    if not cfg_ready(cfg):
        raise AbsError("Audiobookshelf не настроен или выключен", status_code=503)
    cur = max(_f(current_sec), 0.0)
    dur = _f(duration_sec)
    if dur <= 0:
        try:
            dur = _f(get_book_detail(db, item_id, cfg=cfg).get("duration_sec"))
        except AbsError:
            dur = 0.0
    frac = (cur / dur) if dur > 0 else 0.0
    frac = min(max(frac, 0.0), 1.0)
    if is_finished is None:
        is_finished = bool(dur > 0 and (cur >= dur - 1.0 or frac >= 0.99))
    else:
        is_finished = bool(is_finished)
    if is_finished:
        frac = 1.0
    body = {
        "currentTime": round(cur, 3),
        "duration": round(dur, 3),
        "progress": round(frac, 6),
        "isFinished": is_finished,
        "lastUpdate": int(time.time() * 1000),
    }
    try:
        data = _request_json(
            cfg, "PATCH", f"/api/me/progress/{quote(item_id, safe='')}", json_body=body
        )
    except AbsError as e:
        # Некоторые сборки ABS не принимают PATCH — пробуем POST тем же телом.
        if e.status_code in (404, 405):
            data = _request_json(
                cfg, "POST", f"/api/me/progress/{quote(item_id, safe='')}", json_body=body
            )
        else:
            raise
    # Сбрасываем кэш деталей/страниц, чтобы виджеты не показывали старый прогресс.
    _invalidate_progress_cache(cfg, item_id)
    if isinstance(data, dict) and data.get("currentTime") is not None:
        try:
            return normalize_progress({**data, "media": {"duration": dur}})
        except Exception:
            pass
    return {
        "current_sec": round(cur, 3),
        "duration_sec": round(dur, 3),
        "fraction": round(frac, 4),
        "is_finished": is_finished,
        "last_update": body["lastUpdate"],
    }


def _invalidate_progress_cache(cfg: dict[str, Any], item_id: str) -> None:
    ck = _cfg_key(cfg)
    prefix = f"detail:{ck}:{item_id}"
    with _CACHE_LOCK:
        _CACHE.pop(prefix, None)
        for k in list(_CACHE.keys()):
            if k.startswith(f"items:{ck}:"):
                _CACHE.pop(k, None)


# ---------------------------------------------------------------------------
# Тест подключения из настроек
# ---------------------------------------------------------------------------

def test_connection(db: Session, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    saved = get_abs_config(db, include_secrets=True)
    url = _norm_url((payload or {}).get("url") or saved.get("url"))
    token = (payload or {}).get("token")
    token = token.strip() if isinstance(token, str) and token.strip() else (saved.get("token") or "")
    if not url:
        return {"ok": False, "error": "Укажите URL Audiobookshelf"}
    if not token:
        return {"ok": False, "error": "Укажите API-токен Audiobookshelf"}
    cfg = {"url": url, "token": token, "enabled": True}
    try:
        libs = list_libraries(db, cfg=cfg)
        return {"ok": True, "libraries": libs}
    except AbsError as e:
        return {"ok": False, "error": str(e)}
