"""Выгрузка автоплейлистов в Navidrome (чтобы появились в родном клиенте).

Одна функция на всех: ручной Export из UI и авто-пуш из крона
(daily/smart/weekly) за тумблером automation.playlists_push_navidrome.
Повторный вызов пересоздаёт удалённый плейлист; id запоминаем в
Playlist.external_id. Треки с диска (disk:/demo-) пропускаются —
Navidrome их не знает.
"""
from __future__ import annotations

import asyncio

from app.core.logging import get_logger

logger = get_logger("playlist_push")


def push_playlist_to_navidrome(db, playlist_id: str) -> dict:
    """Синхронная выгрузка плейлиста. Возвращает dict ok/navidrome_id/exported/skipped/error."""
    import uuid as _uuid

    from app.db.models import Playlist, PlaylistTrack, Track

    try:
        _uuid.UUID(str(playlist_id))
    except ValueError:
        return {"ok": False, "error": "invalid id"}
    p = db.get(Playlist, str(playlist_id))
    if not p:
        return {"ok": False, "error": "not found"}
    items = (
        db.query(PlaylistTrack)
        .filter(PlaylistTrack.playlist_id == p.id)
        .order_by(PlaylistTrack.position.asc())
        .all()
    )
    nav_ids: list[str] = []
    skipped = 0
    for it in items:
        t = db.get(Track, it.track_id)
        ext = str(t.external_id or "") if t else ""
        if ext and not ext.startswith(("disk:", "dartist:", "dalbum:", "demo-")):
            nav_ids.append(ext)
        else:
            skipped += 1
    if not nav_ids:
        return {"ok": False, "error": "только файлы с диска — выгружать нечего"}
    from app.services.media_server import get_media_server_config
    from app.services.navidrome.client import SubsonicAuth, SubsonicClient

    try:
        cfg = get_media_server_config(db)
    except Exception:
        cfg = {}
    url, user, password = (cfg.get("url") or ""), (cfg.get("user") or ""), (cfg.get("password") or "")
    if not url or not user:
        return {"ok": False, "error": "Медиа-сервер не настроен"}
    # Дальше — до 60с+ сети к Navidrome. Коннект пула на это время не нужен:
    # nav_ids/имя/комментарий уже сняты в локалы, сессия переоткроет коннект
    # после rollback на записи external_id.
    _pl_name = str(p.name or "")
    _pl_comment = str(p.comment or "").strip()[:1000]
    _pl_id = str(p.id)
    _pl_ext = str(p.external_id or "")
    try:
        db.rollback()
    except Exception:
        pass

    async def _push() -> str:
        token = (cfg.get("token") or "")
        async with SubsonicClient(url, SubsonicAuth(user=user, password=password, api_key=token), timeout=60.0) as client:
            if _pl_ext:
                try:
                    await client.delete_playlist(_pl_ext)
                except Exception:
                    pass
            created = await client.create_playlist(name=_pl_name, song_ids=nav_ids)
            remote_id = str(created.get("id") or "")
            if not remote_id:
                raise RuntimeError("Navidrome не вернул id созданного плейлиста")
            # Комментарий не принимает createPlaylist — только updatePlaylist.
            # Без этого описание («почему такой микс») терялось бы именно там,
            # где клиент его как раз показывает.
            if _pl_comment:
                try:
                    await client.update_playlist(remote_id, comment=_pl_comment)
                except Exception as e:  # noqa: BLE001 — не роняем пуш из-за описания
                    logger.warning("playlist {}: не удалось записать comment в Navidrome: {}",
                                   playlist_id, e)
            return remote_id

    try:
        remote_id = asyncio.run(_push())
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Navidrome: {str(e)[:300]}"}
    # p мог отвязаться после rollback — перечитываем строкой.
    prow = db.get(Playlist, _pl_id)
    if prow is not None:
        prow.external_id = remote_id
        db.commit()
    else:
        try:
            db.rollback()
        except Exception:
            pass
    return {"ok": True, "navidrome_id": remote_id, "exported": len(nav_ids), "skipped": skipped}


def maybe_auto_push(db, playlist_id: str) -> dict | None:
    """Пуш если включён тумблер playlists_push_navidrome. Иначе None. Не падает."""
    try:
        from app.services import automation as _auto

        if not _auto.playlists_push_enabled(db):
            return None
    except Exception:
        return None
    try:
        res = push_playlist_to_navidrome(db, playlist_id)
    except Exception as e:  # noqa: BLE001
        try:
            from app.core.logging import get_logger

            get_logger("playlist_push").warning("auto-push {} failed: {}", playlist_id, e)
        except Exception:
            pass
        return {"ok": False, "error": str(e)[:200]}
    # Отказ (нет медиа-сервера, только файлы с диска, ошибка Navidrome) раньше
    # возвращался в вызывающий код и там терялся в `except: pass` — по логам
    # выглядело как «тумблер включён, а плейлист не появился». Теперь это видно.
    if not res.get("ok"):
        try:
            from app.core.logging import get_logger

            get_logger("playlist_push").warning(
                "auto-push {} rejected: {}", playlist_id, res.get("error") or "unknown"
            )
        except Exception:
            pass
    return res


def delete_remote_playlists(remote_ids: list[str]) -> int:
    """Фон: удалить уже выгруженные в Navidrome плейлисты.

    Вызывается ПОСЛЕ ответа клиенту (FastAPI BackgroundTasks): сеть до
    Navidrome может занять секунды, а ретеншн не должен тормозить старт радио.
    Ошибки глотаются — локальный ретеншн уже выполнен, это best-effort уборка.
    """
    ids = [str(x).strip() for x in (remote_ids or []) if str(x).strip()]
    if not ids:
        return 0
    try:
        from app.db.database import session_scope
        from app.services.media_server import get_media_server_config
        from app.services.navidrome.client import SubsonicAuth, SubsonicClient

        with session_scope() as db:
            cfg = get_media_server_config(db)
        url = str(cfg.get("url") or "").strip()
        user = str(cfg.get("user") or "").strip()
        password = str(cfg.get("password") or "")
        token = str(cfg.get("token") or "")
        if not url or not user:
            return 0

        async def _remove() -> int:
            done = 0
            async with SubsonicClient(
                url,
                SubsonicAuth(user=user, password=password, api_key=token),
                timeout=60.0,
            ) as client:
                for pid in ids:
                    try:
                        await client.delete_playlist(pid)
                        done += 1
                    except Exception:
                        # Один битый/удалённый вручную плейлист не должен
                        # останавливать уборку остальных.
                        continue
            return done

        removed = asyncio.run(_remove())
        if removed:
            logger.info("Navidrome: удалено плейлистов по ретеншну: {}", removed)
        return removed
    except Exception as e:  # noqa: BLE001
        try:
            logger.warning("Navidrome cleanup failed: {}", e)
        except Exception:
            pass
        return 0
