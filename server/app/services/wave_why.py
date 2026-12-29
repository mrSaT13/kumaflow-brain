"""0.5.20: «Почему этот трек» — человеческие причины выбора в ответе волны.

У скоринга уже есть машинные компоненты (`comp`: anchor, clap, knn, timbre,
artist, genre, arm, assoc, novelty, mood_fit, …) и канал-победитель
(`channel` / `top_channels`). Здесь они превращаются в 1–3 понятные фразы,
которые плеер/веб показывают в карточке трека (`reasons: [{code, text}]`,
`why: "..."`). Ничего не считает заново — только объясняет готовый выбор.
"""
from __future__ import annotations

from typing import Any

CHANNEL_TEXT: dict[str, str] = {
    "clap_knn": "похожий звук — рядом по CLAP-эмбеддингу",
    "clap": "похожий звук — рядом по CLAP-эмбеддингу",
    "cooccur_user": "часто звучит рядом с твоими треками",
    "cooccur_global": "популярно у слушателей с похожим вкусом",
    "collab": "понравилось слушателям с похожим вкусом",
    "session": "продолжает текущую сессию",
    "assoc": "связано с тем, что ты слушал недавно",
    "artist": "твой артист",
    "genre": "твой жанр",
    "anchor": "похоже на трек-якорь волны",
    "explore": "немного нового для разнообразия",
    "hybrid": "сочетание вкуса и похожести",
    "popular": "популярный трек из твоей библиотеки",
    "cold_start": "подходит под твой профиль вкуса",
}

MOOD_RU: dict[str, str] = {
    "energetic": "бодрое", "happy": "весёлое", "calm": "спокойное",
    "relaxed": "расслабленное", "chill": "чиловое", "sad": "грустное",
    "melancholic": "меланхоличное", "dark": "тёмное", "aggressive": "агрессивное",
    "dance": "танцевальное", "dreamy": "мечтательное", "warm": "тёплое",
    "tense": "напряжённое", "romantic": "романтичное", "epic": "эпичное",
    "neutral": "нейтральное",
}


def _num(comp: dict, key: str) -> float:
    try:
        v = comp.get(key)
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def explain_reasons(track: dict[str, Any], settings: dict | None = None,
                    limit: int = 3) -> list[dict[str, str]]:
    """Список причин [{code, text}] по убыванию вклада (1..limit)."""
    t = dict(track or {})
    comp = t.get("comp") if isinstance(t.get("comp"), dict) else {}
    settings = dict(settings or {})
    artist = str(t.get("artist_name") or "").strip()
    genre = str(t.get("genre") or "").strip()
    channel = str(t.get("channel") or comp.get("channel") or "").strip()
    cand: list[tuple[float, str, str]] = []

    mc = str(t.get("mood_code") or "").strip().lower()
    mood_set = str(settings.get("mood") or "").strip().lower()
    mood_eff = str(t.get("mood") or "").strip().lower()
    mood_show = mood_set if mood_set and (mc == mood_set or mood_eff in (mood_set, MOOD_RU.get(mood_set, ""))) else ""

    a_anchor = _num(comp, "anchor")
    if a_anchor > 0.03 or channel == "anchor":
        cand.append((a_anchor + 0.45, "anchor", "похоже по звуку на трек-якорь волны"))

    sim = max(_num(comp, "clap"), _num(comp, "knn"), _num(comp, "timbre"))
    if sim > 0.01:
        cand.append((sim + 0.25, "similar_sound", "звучит похоже на то, что тебе нравится"))
    elif channel in ("clap", "clap_knn"):
        cand.append((0.30, "similar_sound", "похожий звук — рядом по CLAP-эмбеддингу"))

    a_artist = _num(comp, "artist")
    a_arm = _num(comp, "arm")
    if a_artist > 0.02 or a_arm > 0.01 or channel == "artist":
        txt = f"ты часто слушаешь {artist}" if artist else "твой любимый артист"
        cand.append((max(a_artist, a_arm) + 0.30, "artist", txt))

    a_genre = _num(comp, "genre")
    if a_genre > 0.03 or channel == "genre":
        txt = f"твой жанр — {genre}" if genre else "в твоём любимом жанре"
        cand.append((a_genre + 0.20, "genre", txt))

    a_mood = max(_num(comp, "mood_fit"), _num(comp, "mood_prof"), _num(comp, "mood_arm"))
    if mood_show:
        cand.append((a_mood + 0.22, "mood", f"в вайбе «{MOOD_RU.get(mood_show, mood_show)}»"))
    elif a_mood > 0.02:
        label = MOOD_RU.get(mc, mc) if mc else "настроение"
        cand.append((a_mood + 0.15, "mood", f"подходит по настроению ({label})"))

    a_assoc = _num(comp, "assoc")
    if a_assoc > 0.01 or channel in ("session", "assoc"):
        cand.append((a_assoc + 0.16, "session", "продолжает текущую сессию"))

    a_time = _num(comp, "time")
    if a_time > 0.02:
        cand.append((a_time + 0.10, "time", "ты часто слушаешь такое в это время"))

    a_nov = max(_num(comp, "novelty"), _num(comp, "depth"))
    if a_nov > 0.02 or channel in ("explore", "novelty"):
        cand.append((a_nov + 0.12, "novelty", "новый или давно не звучавший трек — для разнообразия"))

    if channel and channel in CHANNEL_TEXT:
        cand.append((0.08, f"channel:{channel}", CHANNEL_TEXT[channel]))
    for ch in (t.get("top_channels") or [])[:2]:
        ch = str(ch or "")
        if ch and ch != channel and ch in CHANNEL_TEXT:
            cand.append((0.05, f"channel:{ch}", CHANNEL_TEXT[ch]))

    # Дедуп по тексту, сортировка по силе вклада.
    cand.sort(key=lambda x: -x[0])
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for _w, code, text in cand:
        if text in seen:
            continue
        seen.add(text)
        out.append({"code": code, "text": text})
        if len(out) >= max(1, int(limit or 3)):
            break
    if not out:
        out.append({"code": "taste", "text": "подходит по совокупности вкуса, звука и новизны"})
    return out
