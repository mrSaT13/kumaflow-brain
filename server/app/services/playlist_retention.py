"""Retention for generated playlists.

First concrete fix: keep last N AI-generated playlists per user + server.
Only rows explicitly marked `generated_playlist_type="ai"` are touched.
Manual playlists and other generated kinds are never removed.

Local retention is authoritative. Navidrome remote copies are removed
best-effort; remote failure does not keep stale local rows alive.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.core.logging import get_logger

logger = get_logger("playlist_retention")

AI_GENERATED_TYPE = "ai"
AI_GENERATED_KEEP = 30


def _created_key(p) -> tuple[bool, str, str]:
    created = getattr(p, "created_at", None)
    generated = getattr(p, "generated_for_date", None)
    return (created is not None, str(created or ""), str(generated or ""))


def delete_remote_copy(db, remote_id: str | None) -> bool:
    """Delete Navidrome playlist copy. Returns True on success, False on skipped/error."""
    if not remote_id:
        return False
    try:
        import asyncio

        from app.services.media_server import get_media_server_config
        from app.services.navidrome.client import SubsonicAuth, SubsonicClient

        try:
            cfg = get_media_server_config(db)
        except Exception:
            cfg = {}

        async def _rm() -> None:
            async with SubsonicClient(
                cfg.get("url") or "",
                SubsonicAuth(cfg.get("user") or "", cfg.get("password") or "", cfg.get("token") or ""),
            ) as client:
                await client.delete_playlist(remote_id)

        if cfg.get("url") and (cfg.get("user") or cfg.get("token")):
            asyncio.run(_rm())
            return True
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("remote playlist delete failed ({}): {}", remote_id, e)
        return False


def prune_old_ai_generated(db, *, server_id: str | None = None,
                           owner_id: Any = None,
                           keep: int = AI_GENERATED_KEEP,
                           commit: bool = True) -> dict[str, int]:
    """Remove oldest AI-generated playlists above `keep`, per user+server.

    `owner_id=None` + `server_id=None` = scan all users. `keep=30` default.
    Returns local removal count + remote deletion attempts/successes/failures.
    """
    from app.db.models import Playlist, PlaylistTrack

    keep = max(0, min(10000, int(keep or AI_GENERATED_KEEP)))
    q = db.query(Playlist).filter(Playlist.generated_playlist_type == AI_GENERATED_TYPE)
    if server_id:
        q = q.filter(Playlist.server_id == str(server_id))
    if owner_id:
        q = q.filter(Playlist.owner_user_id == owner_id)

    rows = q.all()
    groups: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for p in rows:
        key = (str(p.server_id), "" if p.owner_user_id is None else str(p.owner_user_id))
        groups[key].append(p)

    doomed: list[Any] = []
    for group in groups.values():
        group.sort(key=_created_key, reverse=True)
        if len(group) > keep:
            doomed.extend(group[keep:])

    remote_ids: list[str] = []
    local_deleted = 0
    for p in doomed:
        pid = str(p.id)
        try:
            db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pid).delete(
                synchronize_session=False)
            db.delete(p)
            local_deleted += 1
            if p.external_id:
                remote_ids.append(str(p.external_id))
        except Exception as e:  # noqa: BLE001
            logger.warning("local generated playlist prune failed ({}): {}", pid, e)

    if commit:
        try:
            db.commit()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            logger.warning("generated playlist prune commit failed: {}", e)
            return {"local_deleted": 0, "remote_attempted": 0,
                    "remote_deleted": 0, "remote_failed": 0}

    remote_deleted = 0
    remote_failed = 0
    for remote_id in remote_ids:
        if delete_remote_copy(db, remote_id):
            remote_deleted += 1
        else:
            remote_failed += 1

    return {
        "local_deleted": local_deleted,
        "remote_attempted": len(remote_ids),
        "remote_deleted": remote_deleted,
        "remote_failed": remote_failed,
    }
