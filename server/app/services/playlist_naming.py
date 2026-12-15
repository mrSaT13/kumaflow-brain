"""Детерминированные шаблоны имён из ПК-плеера — фолбэк/подсказка LLM.

Логика перенесена из `playlist-naming.ts`, но случайность заменена на
`random.Random(seed)`: тот же плейлист получает то же имя при каждом вызове.
Никаких новых зависимостей; словари склонений берём из playlist_names.py.
"""
from __future__ import annotations

import random
from typing import Any, Iterable

from app.services import playlist_names as _pn

TEMPLATES: dict[str, tuple[str, ...]] = {
    "mix": (
        "Твой {genre} микс", "{genre} для души", "{genre} vibes",
        "Заряд {genre}", "{mood} настроение", "Вайб #{number}: {genre}",
        "На одной волне #{number}", "Микс #{number}", "Звуковая волна",
    ),
    "wave": (
        "Моя волна #{number}", "Волна #{number}: {mood}", "Поток #{number}",
        "Вайб #{number}: {genre}", "На одной волне #{number}",
        "{time} серфинг", "Микс настроения", "Твоя волна #{number}",
    ),
    "mood": (
        "{mood} настроение", "{time} микс · {mood}", "Микс {mood}",
        "{mood} для души", "Вайб {mood}",
    ),
    "decade": (
        "{decade}-е хиты", "Волна {decade}-х", "Музыка {decade}-х",
        "Ретро {decade}-х", "{decade}-е · на одной волне",
    ),
}

TIME_RU = {0: "Ночной", 1: "Ночной", 2: "Ночной", 3: "Ночной",
           4: "Ночной", 5: "Утренний", 6: "Утренний", 7: "Утренний",
           8: "Утренний", 9: "Утренний", 10: "Утренний", 11: "Утренний",
           12: "Дневной", 13: "Дневной", 14: "Дневной", 15: "Дневной",
           16: "Дневной", 17: "Дневной", 18: "Вечерний", 19: "Вечерний",
           20: "Вечерний", 21: "Вечерний", 22: "Вечерний", 23: "Ночной"}


def _genre_ru(g: str) -> str:
    g = _pn._strip(g)
    return _pn.GENRE_RU.get(g, g) or "музыка"


def _mood_ru(m: str) -> str:
    m = _pn._strip(m)
    return _pn.MOOD_RU.get(m, m) or "спокойное"


def generate_name(kind: str = "mix", *, seed: str = "",
                  genres: Iterable[str] = (), moods: Iterable[str] = (),
                  decade: int | None = None, hour: int | None = None) -> dict[str, Any]:
    """Вернуть `{name, alternatives, reason}` — стабильно для одного `seed`."""
    templates = TEMPLATES.get(kind) or TEMPLATES["mix"]
    keys = [str(g) for g in genres if str(g or "").strip()][:3]
    mds = [str(m) for m in moods if str(m or "").strip()][:2]
    rng = random.Random(f"{kind}:{seed}:{','.join(keys)}:{','.join(mds)}")
    top_genre = _genre_ru(keys[0]) if keys else "музыка"
    top_mood = _mood_ru(mds[0]) if mds else "спокойное"
    n = rng.randrange(1, 100)
    time_ru = TIME_RU.get(int(hour), "Ночной") if hour is not None else "Ночной"
    d = int(decade) if decade is not None else 2010
    vals = {
        "genre": top_genre, "genre2": _genre_ru(keys[1]) if len(keys) > 1 else top_genre,
        "mood": top_mood, "number": str(n), "week": "",
        "time": time_ru, "decade": str(d),
    }
    alternatives: list[str] = []
    for t in templates:
        filled = t
        for k, v in vals.items():
            filled = filled.replace("{" + k + "}", v)
        alternatives.append(_pn._cap(filled))
    name = alternatives[rng.randrange(max(1, len(alternatives) - 1))]
    return {
        "name": name[:80],
        "alternatives": alternatives[:3],
        "reason": f"{kind} | {top_genre} | {top_mood}" + (f" | {d}-е" if decade is not None else ""),
    }
