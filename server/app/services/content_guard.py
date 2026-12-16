"""Защита рекомендаций и аудио-анализа от немузыкального контента.

Аудиокниги и подкасты живут в отдельных каталогах (Audiobookshelf / подкасты
на клиенте) и НЕ должны попадать в Sonic-анализ, CLAP, Сонар и пул волны.
Прокси Audiobookshelf в `tracks` ничего не пишет; этот модуль — второй барьер
на случай, если такие файлы всё же оказались в таблице `tracks` (например,
папка книг попала в Navidrome).
"""
from __future__ import annotations

from typing import Any

# Маркеры в жанре / альбоме / пути. Регистр не важен.
NON_MUSIC_TOKENS: tuple[str, ...] = (
    "audiobook",
    "audio book",
    "audio-book",
    "аудиокниг",
    "аудиокнига",
    "аудиокниги",
    "podcast",
    "подкаст",
    "аудиоспектакл",
    "радиоспектакл",
    "аудиосказк",
    "spoken word",
    "spokenword",
    "audio drama",
)


def _norm(v: Any) -> str:
    return str(v or "").strip().lower().replace("\\", "/")


def is_non_music_fields(
    *,
    genre: Any = None,
    album: Any = None,
    path: Any = None,
    title: Any = None,
) -> bool:
    """True, если поля трека указывают на аудиокнигу/подкаст/спектакль.

    Смотрим жанр, альбом и путь. `title` проверяем только как запасной
    вариант по сильным маркерам (аудиоспектакль/радиоспектакль/аудиосказка) —
    обычная песня «Podcast» может быть музыкой.
    """
    g = _norm(genre)
    a = _norm(album)
    p = _norm(path)
    fields = (g, a, p)
    for tok in NON_MUSIC_TOKENS:
        if any(tok in f for f in fields):
            return True
    t = _norm(title)
    for tok in ("аудиоспектакл", "радиоспектакл", "аудиосказк", "аудиокниг"):
        if tok in t:
            return True
    return False


def is_non_music_track(track: Any) -> bool:
    return is_non_music_fields(
        genre=getattr(track, "genre", None),
        album=getattr(track, "album_name", None),
        path=getattr(track, "path", None),
        title=getattr(track, "title", None),
    )


def music_only_filter(TrackModel):
    """SQLAlchemy-фильтр `~non_music` для запросов по `Track`."""
    from sqlalchemy import func, or_

    conds = []
    for col in (TrackModel.genre, TrackModel.album_name, TrackModel.path):
        low = func.lower(func.coalesce(col, ""))
        for tok in NON_MUSIC_TOKENS:
            conds.append(low.like(f"%{tok}%"))
    if not conds:
        return True  # pragma: no cover
    return ~or_(*conds)
