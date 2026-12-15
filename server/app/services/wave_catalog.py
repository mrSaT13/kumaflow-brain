"""Каталог готовых волн/плейлистов для клиентов (только чтение, без DDL).

Карточка — это НЕ заранее собранный поток, а пресет: клиент рисует название
и палитру, а по тапу вызывает `play.endpoint` (`/api/wave/continue`).
Плейлист-снимок собирается отдельно через `playlist.endpoint` и лежит в вебе.

Всё считается из уже существующих данных: пилюль, Track.year, жанров и
коллаборативки. Покрытие/эмбеддинги не нужны — карточки работают сейчас,
включая пилот «2010-е».
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

# Пилот — 2010-е; остальные эпохи добавляются тем же механизмом.
DECADES: tuple[tuple[int, str, str], ...] = (
    (1980, "80-е", "Хиты 1980–1989"),
    (1990, "90-е", "Хиты 1990–1999"),
    (2000, "2000-е", "Хиты 2000–2009"),
    (2010, "2010-е", "Хиты 2010–2019"),
    (2020, "2020-е", "Хиты 2020–2029"),
)

# Коды из MOOD_PRESETS / MOOD_TARGETS — контракт с уже существующими пилюлями.
MOOD_CARDS: tuple[tuple[str, str, str], ...] = (
    ("happy", "Счастливое", "Светлое и бодрое настроение"),
    ("sad", "Грустное", "Когда хочется побыть с собой"),
    ("energetic", "Энергичное", "Бодрый темп и драйв"),
    ("party", "Праздничное", "Максимум движа"),
    ("melancholic", "Меланхолия", "Тёплая задумчивость"),
    ("aggressive", "Агрессивное", "Жёстко и громко"),
)

# Коды из ACTIVITY_CATALOG / ACTIVITY_PRESETS. Остальные занятия из скрина
# (кулинария, чтение, гейминг, творчество) пока маппим на ближайшие пресеты —
# новые presets появятся отдельной правкой.
ACTIVITY_CARDS: tuple[tuple[str, str, str], ...] = (
    ("rest", "Медитация", "Спокойный ровный фон"),
    ("study", "Глубокая работа", "Не отвлекает"),
    ("workout", "Тренировка", "Темп и драйв"),
    ("sleep", "Сон", "Тихо и медленно"),
    ("work", "Работаю", "Ровный фон"),
    ("walk", "Прогулка", "Светлое, в движении"),
    ("commute", "В дороге", "Энергия и темп"),
    ("party", "Вечеринка", "Максимум движа"),
)


def _palette(key: str) -> dict[str, str]:
    """Стабильная пара цветов по id карточки — клиенту не нужны картинки."""
    h = hashlib.md5(key.encode("utf-8")).digest()
    hue1 = int(h[0]) * 360 // 256
    hue2 = (hue1 + 40 + int(h[1]) % 60) % 360
    return {
        "from": f"hsl({hue1}, 62%, 48%)",
        "to": f"hsl({hue2}, 58%, 32%)",
    }


def _play_body(user_id: str, card_id: str, title: str,
               settings: dict[str, str] | None = None,
               decade: int | None = None,
               base_seed: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "user_id": user_id,
        "count": 20,
        "card_id": card_id,
        "playlist_name": f"Волна {title}",
        "rebuild_reason": "settings_change",
        # Явные пустые пилюли: карточка не должна наследовать случайную
        # пилюлю из предыдущей волны (иначе «2010-е» сузится до спокойного).
        "settings": settings if settings is not None else {
            "mood": "", "activity": "", "characteristic": "", "language": "",
        },
    }
    if decade is not None:
        body["decade"] = decade
    if base_seed:
        body["base_seed"] = base_seed
    return body


def _card(card_id: str, title: str, subtitle: str, *, user_id: str,
          icon: str = "wave", settings: dict[str, str] | None = None,
          decade: int | None = None, base_seed: str | None = None,
          available: int | None = None, ready: bool = True,
          playlist: dict[str, Any] | None = None,
          snapshot: dict[str, Any] | None = None,
          name_alternatives: list[str] | None = None) -> dict[str, Any]:
    card: dict[str, Any] = {
        "id": card_id,
        "title": title,
        "subtitle": subtitle,
        "palette": _palette(card_id),
        "icon": icon,
        "ready": ready,
        "play": {
            "method": "POST",
            "endpoint": "/api/wave/continue",
            "body": _play_body(user_id, card_id, title, settings,
                               decade, base_seed),
        },
    }
    if available is not None:
        card["available"] = available
    if playlist:
        card["playlist"] = playlist
    if snapshot:
        card["snapshot"] = snapshot
    if name_alternatives:
        card["name_alternatives"] = name_alternatives
    return card


def _decade_counts(db: Session) -> dict[int, int]:
    from app.db.models import Track

    from app.services import playable as _pl

    out: dict[int, int] = {}
    for start, _, _ in DECADES:
        try:
            q = db.query(Track.id).filter(
                Track.year.isnot(None),
                Track.year >= start, Track.year <= start + 9)
            try:
                q = _pl.apply(q, db)
            except Exception:
                pass
            out[start] = int(q.count())
        except Exception:
            out[start] = 0
    return out


def _snapshot_info(db: Session, user_id: str, name_prefix: str,
                   kind: str) -> dict[str, Any] | None:
    """Последний сохранённый снимок плейлиста — для «обновлено N дн назад»."""
    from app.db.models import Playlist, PlaylistTrack

    try:
        row = (db.query(Playlist)
               .filter(Playlist.owner_user_id == user_id,
                       Playlist.generated_playlist_type == kind,
                       Playlist.name.like(f"{name_prefix} %"))
               .order_by(Playlist.created_at.desc().nullslast())
               .first())
        if row is None:
            return None
        count = (db.query(PlaylistTrack)
                 .filter(PlaylistTrack.playlist_id == row.id).count())
        return {"id": str(row.id), "name": row.name, "track_count": count,
                "created_at": row.created_at.isoformat() if row.created_at else None}
    except Exception:
        return None


def _collab_seed(db: Session, user_id: str) -> str | None:
    try:
        from app.services import collab
        res = collab.recommend_for_user(db, user_id, n=3) or {}
        for r in (res.get("items") or []):
            tid = str(r.get("track_id") if isinstance(r, dict) else getattr(r, "track_id", ""))
            if tid:
                return tid
    except Exception:
        pass
    return None


def build_catalog(db: Session, user_id: str) -> dict[str, Any]:
    """Собрать персональный каталог. Read-only, без кэша в БД и без DDL."""
    uid = str(user_id)
    counts = _decade_counts(db)
    try:
        from app.services import playlist_naming as _naming
    except Exception:
        _naming = None  # type: ignore
    main = _card(
        "wave:main", "Моя волна", "Персональный поток на основе предпочтений",
        user_id=uid, icon="wave",
        settings={"mood": "", "activity": "", "characteristic": "", "language": ""},
    )
    # Без card_id у обычной волны — чтобы не портить её метрики и тёплый кэш.
    main["play"]["body"].pop("card_id", None)
    main["play"]["body"].pop("rebuild_reason", None)

    for_you = [main, _card(
        "seed:artist", "Instant Mix", "Микс на основе трека, артиста или жанра",
        user_id=uid, icon="target", ready=False)]

    moods = [
        _card(f"mood:{code}", label, hint, user_id=uid, icon="mood",
              settings={"mood": code, "activity": "", "characteristic": "", "language": ""})
        for code, label, hint in MOOD_CARDS
    ]
    activities = [
        _card(f"activity:{code}", label, hint, user_id=uid, icon="activity",
              settings={"mood": "", "activity": code, "characteristic": "", "language": ""})
        for code, label, hint in ACTIVITY_CARDS
    ]

    collab_seed = _collab_seed(db, uid)
    trends = [
        _card("trend:popular", "Популярное", "Чаще всего слушают в вашей библиотеке",
              user_id=uid, icon="trend",
              settings={"mood": "", "activity": "", "characteristic": "popular", "language": ""}),
        _card("trend:others", "Слушают другие", "Плейлисты на основе чужих лайков",
              user_id=uid, icon="globe", base_seed=collab_seed,
              ready=bool(collab_seed)),
    ]

    discovery = [
        _card("discover:weekly", "Открытия недели", "Новые треки каждую неделю",
              user_id=uid, icon="disc", ready=False,
              playlist={"method": "POST", "endpoint": "/api/playlists/generate",
                        "body": {"kind": "discover_weekly", "n": 30, "user_id": uid}},
              snapshot=_snapshot_info(db, uid, "Открытия недели", "discover_weekly")),
        _card("discover:forgotten", "Забытые любимые", "Лайки, которые давно не звучали",
              user_id=uid, icon="clock", ready=False,
              playlist={"method": "POST", "endpoint": "/api/playlists/generate",
                        "body": {"kind": "forgotten", "n": 30, "user_id": uid}},
              snapshot=_snapshot_info(db, uid, "Забытые любимые", "forgotten")),
    ]
    decades = [
        _card(f"decade:{start}", label, hint, user_id=uid, icon="disc",
              decade=start, available=counts.get(start, 0),
              ready=counts.get(start, 0) > 0,
              playlist={"method": "POST", "endpoint": "/api/playlists/generate",
                        "body": {"kind": "decade", "n": 30, "user_id": uid,
                                 "decade": start}},
              snapshot=_snapshot_info(db, uid, f"{start}-е", "decade"),
              name_alternatives=(_naming.generate_name(
                  "decade", seed=f"decade:{start}", decade=start)["alternatives"]
                  if _naming else None))
        for start, label, hint in DECADES
    ]

    sections = [
        {"id": "for_you", "title": "Для вас", "cards": for_you},
        {"id": "mood", "title": "Настроение", "cards": moods},
        {"id": "activity", "title": "Занятия", "cards": activities},
        {"id": "trends", "title": "Тренды", "cards": trends},
        {"id": "discovery", "title": "Открытия", "cards": discovery},
        {"id": "decades", "title": "Эпохи", "cards": decades},
    ]
    _stamps = "|".join(
        str((c.get("snapshot") or {}).get("created_at") or "")
        for s in sections for c in s["cards"])
    fingerprint = "|".join(
        c["id"] for s in sections for c in s["cards"]
    ) + "|" + "|".join(f"{k}:{v}" for k, v in sorted(counts.items())) + "|" + _stamps
    return {
        "ok": True,
        "user_id": uid,
        "version": int(hashlib.md5(fingerprint.encode()).hexdigest()[:8], 16),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sections": sections,
    }
