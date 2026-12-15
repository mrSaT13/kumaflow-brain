"""Единый реестр типов плейлистов Brain.

Зачем: у каждого типа исторически был свой endpoint (`generate-daily`,
`my-wave`, `weekly-discovery`, `ai-generate`), а клиенты знали имена и
параметры только по памяти. Здесь один контракт:

* `GET  /api/playlists/kinds`    — каталог: какие типы есть, их параметры;
* `POST /api/playlists/generate` — создать плейлист по `kind` + `params`.

Старые endpoint'ы остаются алиасами: мобилка и PC не ломаются.

Типы `smart:*` (открытия/забытые/ночь/спорт) уже считаются ночным воркером
`smart_playlists`; в реестре они доступны и по запросу — тем же генератором,
что и в фоне, чтобы результат совпадал.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Param:
    name: str
    type: str  # "str" | "enum" | "int" | "bool"
    required: bool = False
    values: tuple[str, ...] = ()
    description_ru: str = ""
    description_en: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "required": self.required,
        }
        if self.values:
            out["values"] = list(self.values)
        if self.description_ru or self.description_en:
            out["description"] = {
                "ru": self.description_ru,
                "en": self.description_en,
            }
        return out


@dataclass(frozen=True)
class Kind:
    id: str
    group: str  # core | wave | discovery | ai | smart
    title_ru: str
    title_en: str
    emoji: str
    producer: str  # daily | my_wave | weekly_discovery | ai | smart:<kind>
    description_ru: str = ""
    description_en: str = ""
    default_n: int = 30
    min_n: int = 5
    max_n: int = 100
    schedule: str = "on_demand"  # daily | weekly | on_demand
    params: tuple[Param, ...] = ()
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "group": self.group,
            "title": {"ru": self.title_ru, "en": self.title_en},
            "description": {"ru": self.description_ru, "en": self.description_en},
            "emoji": self.emoji,
            "producer": self.producer,
            "default_n": self.default_n,
            "min_n": self.min_n,
            "max_n": self.max_n,
            "schedule": self.schedule,
            "params": [p.to_dict() for p in self.params],
            "aliases": list(self.aliases),
        }


_MOODS = (
    "calm", "happy", "sad", "energetic", "melancholy",
    "focus", "party", "romance",
)

KINDS: dict[str, Kind] = {
    # --- ядро ---------------------------------------------------------------
    "daily": Kind(
        id="daily",
        group="core",
        title_ru="Микс дня",
        title_en="Daily Mix",
        emoji="🌤",
        producer="daily",
        description_ru="Ежедневный микс из холодного старта и волны вкуса.",
        description_en="A daily mix built from cold start and your taste wave.",
        schedule="daily",
        aliases=("daily-mix", "generate-daily", "mix"),
    ),
    "my_wave": Kind(
        id="my_wave",
        group="wave",
        title_ru="Моя волна",
        title_en="My Wave",
        emoji="🌊",
        producer="my_wave",
        description_ru="Бесконечный персональный поток: от трека или настроения.",
        description_en="An endless personal stream seeded by a track or mood.",
        schedule="on_demand",
        params=(
            Param("seed_track_id", "str",
                  description_ru="Трек-сид для волны",
                  description_en="Seed track for the wave"),
            Param("mood", "enum", values=_MOODS,
                  description_ru="Настроение волны",
                  description_en="Wave mood"),
        ),
        aliases=("wave", "mywave", "my-wave"),
    ),
    # --- открытия -----------------------------------------------------------
    "discover_weekly": Kind(
        id="discover_weekly",
        group="discovery",
        title_ru="Открытия недели",
        title_en="Discover Weekly",
        emoji="💎",
        producer="weekly_discovery",
        description_ru="Неслушанное, близкое к твоему вкусу (CLAP).",
        description_en="Unheard tracks close to your taste (CLAP).",
        schedule="weekly",
        aliases=("weekly-discovery", "discover-weekly", "weekly",
                 "discoveries", "smart-discoveries"),
    ),
    # --- эпохи ---------------------------------------------------------------
    "decade": Kind(
        id="decade",
        group="discovery",
        title_ru="Волна по эпохе",
        title_en="Decade Wave",
        emoji="🕰",
        producer="decade",
        description_ru="Плейлист-снимок хитов выбранного десятилетия.",
        description_en="A snapshot playlist of hits from a chosen decade.",
        schedule="on_demand",
        params=(
            Param("decade", "int",
                  description_ru="Год внутри десятилетия, например 2010",
                  description_en="A year inside the decade, e.g. 2010"),
        ),
        aliases=("decades", "decade-wave", "эпоха"),
    ),
    # --- AI -----------------------------------------------------------------
    "ai": Kind(
        id="ai",
        group="ai",
        title_ru="AI-микс",
        title_en="AI Mix",
        emoji="✨",
        producer="ai",
        description_ru="Плейлист по текстовому запросу через LLM.",
        description_en="A playlist from a text prompt via LLM.",
        schedule="on_demand",
        params=(
            Param("query", "str", required=True,
                  description_ru="Например: «дождь и джаз»",
                  description_en="For example: “rain and jazz”"),
        ),
        aliases=("ai-generated", "ai-generate", "ai_mix"),
    ),
    # --- умные (воркер smart_playlists) --------------------------------------
    "forgotten": Kind(
        id="forgotten",
        group="smart",
        title_ru="Забытые любимые",
        title_en="Forgotten Favorites",
        emoji="🕰",
        producer="smart:forgotten",
        description_ru="Лайки, которые давно не звучали.",
        description_en="Liked tracks you haven't played in a while.",
        schedule="daily",
        params=(
            Param("days", "int",
                  description_ru="Сколько дней считать «давно» (по умолчанию 90)",
                  description_en="How many days count as “a while” (default 90)"),
        ),
    ),
    "night": Kind(
        id="night",
        group="smart",
        title_ru="Ночь",
        title_en="Night",
        emoji="🌙",
        producer="smart:night",
        description_ru="Спокойное и тихое — для позднего вечера.",
        description_en="Calm and quiet for late nights.",
        schedule="daily",
    ),
    "sport": Kind(
        id="sport",
        group="smart",
        title_ru="Спорт",
        title_en="Workout",
        emoji="⚡",
        producer="smart:sport",
        description_ru="Быстрый темп и высокая энергия.",
        description_en="Fast tempo and high energy.",
        schedule="daily",
        aliases=("workout", "sport-mix"),
    ),
}

# Нормализация входных имён: клиенты присылали и snake_case, и kebab-case.
_ALIASES: dict[str, str] = {}
for _kind in KINDS.values():
    _ALIASES[_kind.id] = _kind.id
    for _alias in _kind.aliases:
        _ALIASES[_alias.lower()] = _kind.id


def normalize(raw: Any) -> str | None:
    """Приводит имя типа к каноническому id (или None).

    Клиенты присылали и `daily-mix`, и `daily_mix`, и «Daily Mix» —
    принимаем все три написания.
    """
    key = str(raw or "").strip().lower().replace(" ", "_")
    return _ALIASES.get(key) or _ALIASES.get(key.replace("_", "-"))


def get(raw: Any) -> Kind | None:
    kind_id = normalize(raw)
    return KINDS.get(kind_id) if kind_id else None


def catalog() -> list[dict[str, Any]]:
    """Каталог для `/api/playlists/kinds` (стабильный порядок)."""
    return [k.to_dict() for k in KINDS.values()]


def clamp_n(kind: Kind, raw: Any) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = kind.default_n
    return max(kind.min_n, min(kind.max_n, n))


def smart_kind(raw: str) -> str | None:
    """`smart:<имя>` → имя генератора smart.py."""
    return raw.split(":", 1)[1] if raw.startswith("smart:") else None


__all__ = [
    "KINDS",
    "Kind",
    "Param",
    "catalog",
    "clamp_n",
    "get",
    "normalize",
    "smart_kind",
]
