"""Прокси Audiobookshelf для плееров: книги, главы, прогресс, стрим, обложки.

Клиенты не знают адрес/токен ABS — всё через мозг (обычный brain-токен,
можно `?token=` для just_audio и <img>). В таблицу `tracks` ничего не пишется,
книги не попадают в Sonic/CLAP/Сонар и рекомендации.
"""
from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.auth import require_brain_auth
from app.core.logging import get_logger
from app.db import get_db
from app.services import audiobookshelf as _abs

router = APIRouter(dependencies=[Depends(require_brain_auth)])
logger = get_logger("audiobooks")

# Небольшой кэш обложек в памяти процесса: id+width+height -> (bytes, ctype, expires)
_COVERS: "OrderedDict[str, tuple[bytes, str, float]]" = OrderedDict()
_COVER_MAX = 128
_COVER_TTL = 7 * 86400.0


def _public_cfg(db: Session) -> dict[str, Any]:
    return _abs.get_abs_config(db, include_secrets=False)


def _raise_abs(e: _abs.AbsError) -> None:
    if isinstance(e, _abs.AbsNotFound):
        raise HTTPException(404, str(e))
    if e.status_code == 503:
        raise HTTPException(503, str(e))
    raise HTTPException(502, str(e))


# ---------------------------------------------------------------------------
# Статус / главная
# ---------------------------------------------------------------------------

@router.get("/health")
def health(db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    out = _public_cfg(db)
    if not _abs.cfg_ready(cfg):
        return {"ok": True, "available": False, **out}
    try:
        libs = _abs.list_libraries(db, cfg=cfg)
        return {"ok": True, "available": True, **out, "libraries": libs}
    except _abs.AbsError as e:
        return {"ok": False, "available": False, **out, "error": str(e)}


@router.get("/home")
def home(limit: int = 12, db: Session = Depends(get_db)):
    """Один лёгкий запрос для виджета на главной плеера."""
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        return {"ok": True, "available": False, "continue": [], "recent": []}
    limit = min(max(1, int(limit or 12)), 50)
    cont: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []
    try:
        cont = _abs.list_continue(db, limit=limit, cfg=cfg)
    except _abs.AbsError as e:
        logger.warning("ABS home continue failed: {}", e)
    if not cont:
        try:
            recent = _abs.list_books(
                db, filter="all", page=0, limit=min(limit, 10), cfg=cfg
            ).get("items", [])
        except _abs.AbsError as e:
            logger.warning("ABS home recent failed: {}", e)
    return {
        "ok": True,
        "available": True,
        "continue": cont,
        "recent": recent,
    }


@router.get("/continue")
def continue_listening(limit: int = 12, db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        return {"ok": True, "items": []}
    try:
        items = _abs.list_continue(db, limit=limit, cfg=cfg)
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, "items": items}


@router.get("/libraries")
def libraries(db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    try:
        libs = _abs.list_libraries(db, cfg=cfg)
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, "libraries": libs}


# ---------------------------------------------------------------------------
# Книги
# ---------------------------------------------------------------------------

@router.get("/books")
def books(
    library_id: str = "",
    q: str = "",
    filter: str = "all",
    page: int = 0,
    limit: int = 50,
    sort: str = "addedAt",
    db: Session = Depends(get_db),
):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    try:
        res = _abs.list_books(
            db, library_id=library_id, q=q, filter=filter,
            page=page, limit=limit, sort=sort, cfg=cfg,
        )
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, **res}


@router.get("/books/{book_id}")
def book_detail(book_id: str, db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    try:
        book = _abs.get_book_detail(db, book_id, cfg=cfg)
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, **book}


@router.get("/books/{book_id}/progress")
def book_progress(book_id: str, db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    try:
        prog = _abs.get_progress(db, book_id, cfg=cfg)
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, "item_id": book_id, "progress": prog}


@router.put("/books/{book_id}/progress")
def save_book_progress(book_id: str, payload: dict | None = None, db: Session = Depends(get_db)):
    cfg = _abs.get_abs_config(db, include_secrets=True)
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    body = payload or {}
    raw_cur = body.get("current_sec", body.get("currentTime"))
    if raw_cur is None:
        raise HTTPException(422, "Нужно поле current_sec")
    raw_dur = body.get("duration_sec", body.get("duration"))
    raw_fin = body.get("is_finished", body.get("isFinished"))
    try:
        cur = float(raw_cur)
    except (TypeError, ValueError):
        raise HTTPException(422, "current_sec должен быть числом")
    dur = None
    if raw_dur is not None:
        try:
            dur = float(raw_dur)
        except (TypeError, ValueError):
            dur = None
    if raw_fin is None:
        is_fin = None
    elif isinstance(raw_fin, bool):
        is_fin = raw_fin
    else:
        # bool("false") == True: строковые значения трактуем явно
        is_fin = str(raw_fin).strip().lower() in ("1", "true", "yes", "on")
    try:
        prog = _abs.save_progress(
            db, book_id, current_sec=cur, duration_sec=dur,
            is_finished=is_fin, cfg=cfg,
        )
    except _abs.AbsError as e:
        _raise_abs(e)
    return {"ok": True, "item_id": book_id, "progress": prog}


# ---------------------------------------------------------------------------
# Обложки
# ---------------------------------------------------------------------------

@router.get("/covers/{book_id}")
async def book_cover(
    book_id: str,
    request: Request,
    width: int = 400,
    height: int | None = None,
    db: Session = Depends(get_db),
):
    cfg = await run_in_threadpool(
        lambda: _abs.get_abs_config(db, include_secrets=True)
    )
    if not _abs.cfg_ready(cfg):
        raise HTTPException(404, "Audiobookshelf не настроен")
    width = min(max(int(width or 400), 32), 1600)
    h = None
    if height is not None and int(height) > 0:
        h = min(max(int(height), 32), 1600)
    key = f"{_abs._cfg_key(cfg)}:{book_id}:{width}:{h or 0}"
    import time as _t

    now = _t.monotonic()
    hit = _COVERS.get(key)
    if hit is not None and hit[2] > now:
        data, ctype = hit[0], hit[1]
    else:
        params: dict[str, Any] = {"width": width}
        if h:
            params["height"] = h
        url = f"{(cfg.get('url') or '').rstrip('/')}/api/items/{quote(book_id, safe='')}/cover"
        try:
            async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                r = await client.get(url, headers={"Authorization": f"Bearer {cfg.get('token') or ''}"}, params=params)
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Audiobookshelf недоступен: {e}")
        if r.status_code == 404:
            raise HTTPException(404, "Обложка не найдена")
        if r.status_code >= 400:
            raise HTTPException(502, f"Audiobookshelf ответил {r.status_code}")
        data = r.content
        ctype = (r.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
        if not data:
            raise HTTPException(404, "Пустая обложка")
        _COVERS[key] = (data, ctype, now + _COVER_TTL)
        while len(_COVERS) > _COVER_MAX:
            _COVERS.popitem(last=False)
    etag = hashlib.sha1(data).hexdigest()[:16]
    inm_raw = (request.headers.get("if-none-match") or "").strip()
    if inm_raw:
        # Сравнение по правилам RFC: слабые валидаторы W/"…" и списки
        # If-None-Match, "*" — иначе лишний 200 вместо 304.
        cand = [c.strip().removeprefix("W/").strip('"')
                for c in inm_raw.split(",")]
        if etag in cand or "*" in cand:
            return Response(status_code=304, headers={"ETag": f'"{etag}"'})
    return Response(
        content=data,
        media_type=ctype,
        headers={
            "Cache-Control": "public, max-age=604800, immutable",
            "ETag": f'"{etag}"',
        },
    )


# ---------------------------------------------------------------------------
# Стрим файла книги (Range passthrough)
# ---------------------------------------------------------------------------

async def _resolve_stream_file(db: Session, book_id: str, cfg: dict[str, Any], file_id: str | None) -> str:
    if file_id:
        return str(file_id)
    detail = await run_in_threadpool(
        lambda: _abs.get_book_detail(db, book_id, cfg=cfg)
    )
    parts = detail.get("parts") or []
    if parts and parts[0].get("file_id"):
        return str(parts[0]["file_id"])
    files = detail.get("audio_files") or []
    if files and files[0].get("id"):
        return str(files[0]["id"])
    raise HTTPException(404, "У книги нет аудиофайлов")


@router.api_route("/books/{book_id}/stream", methods=["GET", "HEAD"])
async def book_stream(
    book_id: str,
    request: Request,
    file: str | None = None,
    db: Session = Depends(get_db),
):
    cfg = await run_in_threadpool(
        lambda: _abs.get_abs_config(db, include_secrets=True)
    )
    if not _abs.cfg_ready(cfg):
        raise HTTPException(503, "Audiobookshelf не настроен или выключен")
    try:
        file_id = await _resolve_stream_file(db, book_id, cfg, file)
    except _abs.AbsError as e:
        _raise_abs(e)
    url = (
        f"{(cfg.get('url') or '').rstrip('/')}/api/items/"
        f"{quote(book_id, safe='')}/file/{quote(file_id, safe='')}"
    )
    headers = {"Authorization": f"Bearer {cfg.get('token') or ''}"}
    rng = request.headers.get("range")
    if rng:
        headers["Range"] = rng
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, read=120.0), follow_redirects=True
    )
    req = client.build_request("HEAD" if request.method == "HEAD" else "GET", url, headers=headers)
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(502, f"Audiobookshelf недоступен: {e}")
    if upstream.status_code >= 400:
        try:
            await upstream.aclose()
        except Exception:
            pass
        await client.aclose()
        if upstream.status_code == 404:
            raise HTTPException(404, "Файл книги не найден")
        if upstream.status_code in (401, 403):
            raise HTTPException(502, "Audiobookshelf отклонил токен")
        raise HTTPException(502, f"Audiobookshelf ответил {upstream.status_code}")

    out_headers: dict[str, str] = {}
    for h in (
        "content-length", "content-range", "accept-ranges", "content-type",
        "last-modified", "etag",
    ):
        v = upstream.headers.get(h)
        if v:
            out_headers[h] = v
    out_headers.setdefault("accept-ranges", "bytes")
    out_headers["cache-control"] = "no-store"

    if request.method == "HEAD":
        try:
            await upstream.aclose()
        except Exception:
            pass
        await client.aclose()
        return Response(status_code=upstream.status_code, headers=out_headers)

    async def _gen():
        try:
            async for chunk in upstream.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            try:
                await upstream.aclose()
            except Exception:
                pass
            try:
                await client.aclose()
            except Exception:
                pass

    return StreamingResponse(
        _gen(), status_code=upstream.status_code, headers=out_headers
    )
