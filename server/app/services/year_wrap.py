"""Итоги года: цифры по пользователю + (если настроена LLM) красивую историю.

Источники — готовые таблицы (PlayHistory/PlayEvent/Favorite/TrackDislike/
ArtistBan/Track), схему не меняем. Результат кладётся в year_summaries:
цифры можно отдать клиенту даже без модели, а историю веб покажет отдельно.

Запуск:
  * крон 24 декабря — черновик за текущий год (`draft=True`);
  * крон 2 января — финал за прошлый год (`draft=False`);
  * кнопка в вебе / POST /api/me/year/generate — пересчёт вручную.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from typing import Any

from app.core.logging import get_logger
from app.core.time import utcnow

logger = get_logger("year_wrap")


def _bounds(year: int) -> tuple[datetime, datetime]:
    return datetime(int(year), 1, 1), datetime(int(year) + 1, 1, 1)


def year_numbers(db, user_id: str, year: int) -> dict[str, Any]:
    """Агрегаты за год. Детерминировано, без LLM и без сети.

    Два источника правды:
      * датированные строки (`PlayHistory` + `PlayEvent('play')`) — точный
        «этот год», но клиенты пишут их не всегда (bulk-синк шлёт агрегаты);
      * `TrackStat.plays` — пер-юзерные счётчики (max-семантика), но за ВСЁ
        время, без дат.

    По треку берём максимум из датированного и агрегата: иначе Wrapped
    показывал «3 прослушивания», пока мозг знал про 100+. Насколько данные
    датированные — отдаём в `coverage`, а `basis` говорит, что показано.
    Временные срезы (час/месяцы/дни) считаются ТОЛЬКО по датам: из агрегатов
    их не восстановить, поэтому при низком покрытии они пустые, а не нулевые.
    """
    from app.db.models import (ArtistBan, Favorite, PlayEvent, PlayHistory,
                               Track, TrackDislike, TrackStat)

    start, end = _bounds(year)
    uid = str(user_id)
    hist = (db.query(PlayHistory).filter(
        PlayHistory.user_id == uid,
        PlayHistory.played_at >= start, PlayHistory.played_at < end,
    ).all())
    base: dict[str, Any] = {
        "ok": True, "year": int(year), "plays": 0, "unique_tracks": 0,
        "minutes": 0, "active_days": 0, "peak_hour": None, "hours": [0] * 24,
        "top_tracks": [], "top_artists": [], "top_genres": [],
        "discoveries": 0, "discoveries_sample": [], "top_months": [],
        "new_likes": 0, "new_dislikes": 0, "new_bans": 0,
        "skips": 0, "replays": 0, "completes": 0,
        "basis": "year", "coverage": 0.0, "has_time_data": False,
        "unheard_tracks": 0, "abandoned_tracks": 0,
        "filters": "bans_v1",
        "summary_text_ru": "", "summary_text_en": "",
    }

    # --- датированные прослушивания за год ---
    hist_cnt: Counter = Counter(
        str(h.track_id) for h in hist if h.track_id)
    ev_cnt: Counter = Counter(
        str(r[0]) for r in db.query(PlayEvent.track_id).filter(
            PlayEvent.user_id == uid,
            PlayEvent.created_at >= start,
            PlayEvent.created_at < end,
            PlayEvent.action == "play",
        ).all() if r[0])
    # Два датированных источника описывают одно и то же прослушивание —
    # берём максимум, а не сумму, чтобы не задвоить.
    dated_cnt: dict[str, int] = {}
    for tid in set(hist_cnt) | set(ev_cnt):
        dated_cnt[tid] = max(hist_cnt.get(tid, 0), ev_cnt.get(tid, 0))
    dated_total = sum(dated_cnt.values())

    # --- агрегаты за всё время (если дат нет) ---
    agg_rows = db.query(TrackStat).filter(TrackStat.user_id == uid).all()
    agg_cnt = {str(r.track_id): int(r.plays or 0) for r in agg_rows
               if int(r.plays or 0) > 0}

    plays_by_track: dict[str, int] = dict(agg_cnt)
    for tid, n in dated_cnt.items():
        # Датированное точнее к году, но если агрегат больше (синк пришёл
        # позже) — не занижаем: это тот же счётчик, просто без дат.
        plays_by_track[tid] = max(plays_by_track.get(tid, 0), n)

    total_plays = sum(plays_by_track.values())
    coverage = (dated_total / total_plays) if total_plays else 0.0
    if not plays_by_track:
        base["summary_text_ru"] = _summary_text(base, year, "ru")
        base["summary_text_en"] = _summary_text(base, year, "en")
        base["persona_ru"] = _persona(base, "ru")
        base["persona_en"] = _persona(base, "en")
        return base

    tids = list(plays_by_track.keys())
    meta = {str(t.id): t for t in db.query(Track).filter(Track.id.in_(tids)).all()} if tids else {}

    # Баны и дизлайки исключаем и из итогов: в «Топе артистов» оказывался
    # забаненный BTS, потому что статистика считалась по всей истории без
    # учёта того, что пользователь его выключил. Баны действуют на всё время
    # (не только за год) — так же, как в волне и плейлистах.
    try:
        _dis = {str(r[0]) for r in db.query(TrackDislike.track_id).filter(
            TrackDislike.user_id == uid).all()}
    except Exception:
        _dis = set()
    _ban_names: set[str] = set()
    _ban_ids: set[str] = set()
    try:
        from app.db.models import ArtistBan as _AB
        _now = datetime.utcnow()
        _ban_names = {
            str(r[0] or "").lower() for r in db.query(_AB.artist_name).filter(
                _AB.user_id == uid,
                (_AB.expires_at.is_(None)) | (_AB.expires_at > _now),
            ).all() if r[0]
        }
        try:
            from app.services.artist_names import load_bans as _lb
            _bn, _bi = _lb(db, uid)
            _ban_names |= {str(b).lower() for b in _bn}
            _ban_ids |= {str(i) for i in _bi}
        except Exception:
            pass
    except Exception:
        pass

    if _dis or _ban_names or _ban_ids:
        def _allowed(tid: str) -> bool:
            if tid in _dis:
                return False
            t = meta.get(tid)
            if t is None:
                return True
            a = str(getattr(t, "artist_name", "") or "").lower()
            if a and a in _ban_names:
                return False
            aid = str(getattr(t, "artist_external_id", "") or "")
            if aid and aid in _ban_ids:
                return False
            return True

        plays_by_track = {k: v for k, v in plays_by_track.items()
                          if _allowed(k)}
        total_plays = sum(plays_by_track.values())
        coverage = (dated_total / total_plays) if total_plays else 0.0
        if not plays_by_track:
            base["summary_text_ru"] = _summary_text(base, year, "ru")
            base["summary_text_en"] = _summary_text(base, year, "en")
            base["persona_ru"] = _persona(base, "ru")
            base["persona_en"] = _persona(base, "en")
            return base

    cnt = Counter(plays_by_track)
    # Минуты: длительность × число прослушиваний (датированное или агрегат).
    minutes = sum(
        (getattr(meta[tid], "duration_sec", 0) or 0) * n
        for tid, n in plays_by_track.items() if tid in meta
    ) // 60
    # Временные срезы — только по датированным строкам.
    days = Counter(h.played_at.date() for h in hist if h.played_at)
    months = Counter(h.played_at.month for h in hist if h.played_at)
    hours = [0] * 24
    for h in hist:
        if h.played_at:
            hours[int(h.played_at.hour) % 24] += 1
    # Временные срезы имеют смысл, только если даты покрывают заметную часть:
    # почти всё датировано — ок; иначе нужен и объём, и хотя бы четверть.
    has_time_data = (
        dated_total > 0 and (
            coverage >= 0.5
            or (dated_total >= 30 and coverage >= 0.25)
        )
    )
    peak = (max(range(24), key=lambda i: hours[i])
            if has_time_data and any(hours) else None)
    if not has_time_data:
        hours = [0] * 24
        days = Counter()
        months = Counter()

    ac, gc = Counter(), Counter()
    for tid, n in cnt.items():
        t = meta.get(tid)
        if not t:
            continue
        if t.artist_name:
            ac[str(t.artist_name)] += n
        if t.genre:
            gc[str(t.genre)] += n

    # «Открытия» — только по датам: без истории непонятно, новинка это или
    # трек, который ты слушаешь третий год.
    before = {str(r[0]) for r in db.query(PlayHistory.track_id).filter(
        PlayHistory.user_id == uid, PlayHistory.played_at < start).all()}
    firsts = [t for t in cnt if t not in before] if has_time_data else []

    likes = db.query(Favorite).filter(
        Favorite.user_id == uid, Favorite.starred_at >= start,
        Favorite.starred_at < end).count()
    dislikes = db.query(TrackDislike).filter(
        TrackDislike.user_id == uid, TrackDislike.created_at >= start,
        TrackDislike.created_at < end).count()
    bans = db.query(ArtistBan).filter(
        ArtistBan.user_id == uid, ArtistBan.created_at >= start,
        ArtistBan.created_at < end).count()
    events = Counter(a[0] for a in db.query(PlayEvent.action).filter(
        PlayEvent.user_id == uid, PlayEvent.created_at >= start,
        PlayEvent.created_at < end).all())

    # Представительские треки артистов: обложка + самый игранный трек.
    # Мобильный Wrapped показывает карточки артистов с картинкой, а в top_artists
    # раньше были только имя и число — из-за этого всегда рисовалась иконка.
    artist_cover_track: dict[str, str] = {}
    artist_external: dict[str, str] = {}
    artist_top_track: dict[str, str] = {}
    for tid, _n in cnt.most_common():
        t = meta.get(tid)
        if not t or not t.artist_name:
            continue
        name = str(t.artist_name)
        if name not in artist_cover_track:
            artist_cover_track[name] = tid
            if t.title:
                artist_top_track[name] = str(t.title)
        if name not in artist_external and t.artist_external_id:
            artist_external[name] = str(t.artist_external_id)

    # Что показать в «крючке возврата»: сколько библиотеки ты не слышал
    # вообще и сколько треков бросал. Считается по счётчикам, не по датам.
    unheard = 0
    abandoned = 0
    try:
        total_tracks = db.query(Track).count()
        unheard = max(0, int(total_tracks) - len(plays_by_track))
        abandoned = sum(
            1 for r in agg_rows if int(r.abandons or 0) > 0
            or int(r.skips or 0) >= 3)
    except Exception:
        unheard, abandoned = 0, 0

    out: dict[str, Any] = {
        "ok": True, "year": int(year), "plays": int(total_plays),
        "unique_tracks": len(cnt), "minutes": int(minutes),
        "active_days": len(days), "peak_hour": peak, "hours": hours,
        "basis": "year" if coverage >= 0.6 else "all_time",
        "coverage": round(float(coverage), 3),
        # Маркер версии фильтров: старые сохранённые итоги без него
        # пересчитываются на чтении (баны/дизлайки теперь исключены).
        "filters": "bans_v1",
        "has_time_data": bool(has_time_data),
        "unheard_tracks": int(unheard), "abandoned_tracks": int(abandoned),
        "top_tracks": [
            {"track_id": tid, "title": (meta[tid].title if tid in meta else "—"),
             "artist_name": (meta[tid].artist_name if tid in meta else None),
             "album_name": (meta[tid].album_name if tid in meta else None),
             "external_id": (meta[tid].external_id if tid in meta else None),
             "duration_sec": (meta[tid].duration_sec if tid in meta else None),
             "plays": n}
            for tid, n in cnt.most_common(10)
        ],
        "top_artists": [
            {"name": name, "plays": n,
             "artist_external_id": artist_external.get(name),
             "cover_track_id": artist_cover_track.get(name),
             "top_track": artist_top_track.get(name)}
            for name, n in ac.most_common(8)
        ],
        "top_genres": [{"name": name, "plays": n} for name, n in gc.most_common(8)],
        "discoveries": len(firsts),
        "discoveries_sample": [
            {"track_id": tid, "title": (meta[tid].title if tid in meta else "—"),
             "artist_name": (meta[tid].artist_name if tid in meta else None),
             "external_id": (meta[tid].external_id if tid in meta else None)}
            for tid in firsts[:12]
        ],
        "top_months": [{"month": m, "plays": n} for m, n in months.most_common(12)],
        "new_likes": int(likes), "new_dislikes": int(dislikes), "new_bans": int(bans),
        # Скипы/повторы: есть даты — считаем по году, иначе по счётчикам
        # (max, чтобы не занизить то, что клиент успел прислать).
        "skips": max(events.get("skip", 0),
                     sum(int(r.skips or 0) for r in agg_rows) if not has_time_data else 0),
        "replays": max(events.get("replay", 0),
                       sum(int(r.replays or 0) for r in agg_rows) if not has_time_data else 0),
        "completes": max(events.get("complete", 0),
                         sum(int(r.completes or 0) for r in agg_rows) if not has_time_data else 0),
    }
    out["summary_text_ru"] = _summary_text(out, year, "ru")
    out["summary_text_en"] = _summary_text(out, year, "en")
    out["persona_ru"] = _persona(out, "ru")
    out["persona_en"] = _persona(out, "en")
    return out


def _summary_text(numbers: dict[str, Any], year: int, lang: str) -> str:
    """Короткий человеческий итог без LLM.

    Нужен, чтобы экран «Итоги года» не оставался без комментария, когда
    AI-провайдер не настроен. Текст строится только по точным цифрам.
    """
    ru = lang != "en"
    plays = int(numbers.get("plays") or 0)
    if plays <= 0:
        return (f"За {year} год пока нет прослушиваний — как только музыка "
                f"появится, итоги соберутся автоматически."
                if ru else
                f"There are no plays for {year} yet — the recap will build "
                f"itself as soon as you listen to something.")
    minutes = int(numbers.get("minutes") or 0)
    unique = int(numbers.get("unique_tracks") or 0)
    artists = numbers.get("top_artists") or []
    genres = numbers.get("top_genres") or []
    artist = str((artists[0] or {}).get("name") or "") if artists else ""
    genre = str((genres[0] or {}).get("name") or "") if genres else ""
    discoveries = int(numbers.get("discoveries") or 0)
    active_days = int(numbers.get("active_days") or 0)
    peak = numbers.get("peak_hour")
    parts: list[str] = []
    if ru:
        parts.append(f"За {year} год — {plays} прослушиваний, {unique} "
                     f"уникальных треков и примерно {minutes} минут музыки.")
        if artist:
            parts.append(f"Чаще всего звучал {artist}.")
        if genre:
            parts.append(f"Главный жанр года — {genre}.")
        if discoveries:
            parts.append(f"Открытий за год: {discoveries}.")
        if active_days:
            parts.append(f"Музыка была с тобой {active_days} дней.")
        if peak is not None:
            parts.append(f"Пик прослушиваний — около {int(peak)}:00.")
    else:
        parts.append(f"In {year} you played {plays} tracks — {unique} unique "
                     f"tracks and about {minutes} minutes of music.")
        if artist:
            parts.append(f"Your most played artist was {artist}.")
        if genre:
            parts.append(f"The genre of the year was {genre}.")
        if discoveries:
            parts.append(f"You discovered {discoveries} tracks.")
        if active_days:
            parts.append(f"Music was with you on {active_days} days.")
        if peak is not None:
            parts.append(f"Your listening peak was around {int(peak)}:00.")
    return " ".join(parts)


# ---- Прозвище (музыкальное альтер-эго) для карточек итогов ----------------
# Детерминированный подбор по главному жанру: экран не остаётся без прозвища,
# даже когда AI-провайдер не настроен. LLM может переопределить nickname
# (см. _llm_persona), но эмодзи и цвета остаются стабильными.
_PERSONA_GENRES: list[tuple[tuple[str, ...], dict[str, Any]]] = [
    (("techno", "house", "electronic", "edm", "dance", "trance", "dnb",
      "drum", "dubstep", "electro", "synth", "disco", "hardstyle", "rave"),
     {"ru": ("Зажигатель танцпола",
             "Твоя энергия превращает любой плейлист в вечеринку."),
      "en": ("Dancefloor Igniter",
             "Your energy turns any playlist into a party."),
      "emoji": "🕺", "colors": ["#FF6D00", "#FFD600"]}),
    (("rock", "metal", "punk", "grunge", "hardcore", "alternative"),
     {"ru": ("Рок-бунтарь", "Гитарный напор и никаких компромиссов."),
      "en": ("Rock Rebel", "Guitar-driven and uncompromising."),
      "emoji": "🎸", "colors": ["#D32F2F", "#7B1FA2"]}),
    (("hip", "rap", "trap", "drill", "grime"),
     {"ru": ("Хип-хоп рассказчик", "Ритм, панчи и истории на повтор."),
      "en": ("Hip-Hop Storyteller", "Rhythm, punchlines and stories on repeat."),
      "emoji": "🎤", "colors": ["#6A1B9A", "#FFB300"]}),
    (("jazz", "blues", "soul", "funk", "r&b", "rnb"),
     {"ru": ("Соул-романтик", "Тёплый грув и бархатный вечер."),
      "en": ("Soul Romantic", "Warm groove and a velvet evening."),
      "emoji": "🎷", "colors": ["#4E342E", "#FFB74D"]}),
    (("classical", "orchestra", "opera", "piano", "baroque", "symphony"),
     {"ru": ("Классический эстет", "Большая форма, глубина и тишина между нотами."),
      "en": ("Classical Aesthete", "Big form, depth and silence between notes."),
      "emoji": "🎻", "colors": ["#263238", "#90A4AE"]}),
    (("indie", "folk", "acoustic", "country", "singer"),
     {"ru": ("Инди-мечтатель", "Тёплые акустические истории и свой мир."),
      "en": ("Indie Dreamer", "Warm acoustic stories and a world of your own."),
      "emoji": "🌿", "colors": ["#1B5E20", "#81C784"]}),
    (("ambient", "chill", "lofi", "lo-fi", "sleep", "downtempo", "new age"),
     {"ru": ("Ночной созерцатель", "Тихие текстуры для мыслей и темноты."),
      "en": ("Night Contemplator", "Quiet textures for thoughts and the dark."),
      "emoji": "🌙", "colors": ["#1A237E", "#7986CB"]}),
    (("reggae", "ska", "latin", "salsa", "afro"),
     {"ru": ("Солнечный волновод", "Ритм, который греет даже зимой."),
      "en": ("Sunny Wave Rider", "A rhythm that warms you even in winter."),
      "emoji": "🌴", "colors": ["#F57F17", "#00C853"]}),
    (("pop", "dance pop", "k-pop", "j-pop"),
     {"ru": ("Поп-звезда", "Хиты, припевы и настроение на максимум."),
      "en": ("Pop Star", "Hooks, choruses and maximum mood."),
      "emoji": "✨", "colors": ["#E91E63", "#FF80AB"]}),
]
_PERSONA_DEFAULT: dict[str, Any] = {
    "ru": ("Музыкальный путешественник",
           "Жанры меняются, а вкус остаётся твоим."),
    "en": ("Musical Wanderer", "Genres change, your taste stays yours."),
    "emoji": "🎵", "colors": ["#1DB954", "#0D47A1"],
}
_PERSONA_NIGHT: dict[str, Any] = {
    "ru": ("Ночной созерцатель", "Тихие текстуры для мыслей и темноты."),
    "en": ("Night Contemplator", "Quiet textures for thoughts and the dark."),
    "emoji": "🌙", "colors": ["#1A237E", "#7986CB"],
}


def _persona(numbers: dict[str, Any], lang: str) -> dict[str, Any]:
    """Детерминированное альтер-эго: прозвище, эмодзи, градиент, описание."""
    ru = not str(lang or "ru").lower().startswith("en")
    genres = [str((g or {}).get("name") or "").lower()
              for g in (numbers.get("top_genres") or []) if isinstance(g, dict)]
    chosen: dict[str, Any] | None = None
    for keys, meta in _PERSONA_GENRES:
        if any(k in g for g in genres for k in keys):
            chosen = meta
            break
    if chosen is None:
        peak = numbers.get("peak_hour")
        if isinstance(peak, int) and (peak >= 22 or peak <= 5):
            chosen = _PERSONA_NIGHT
        else:
            chosen = _PERSONA_DEFAULT
    nickname, description = chosen["ru" if ru else "en"]
    return {
        "nickname": nickname,
        "tagline": "Ваше музыкальное альтер-эго" if ru
        else "Your musical alter ego",
        "description": description,
        "emoji": chosen["emoji"],
        "colors": list(chosen["colors"]),
        "source": "numbers",
    }


def persona_of(numbers: dict[str, Any] | None,
               lang: str | None = None) -> dict[str, Any]:
    """Локализованное альтер-эго из сохранённых цифр (+ LLM-override)."""
    nums = numbers or {}
    code = "en" if str(lang or "ru").lower().startswith("en") else "ru"
    base = dict(nums.get(f"persona_{code}") or nums.get("persona_ru") or {})
    if not base:
        base = _persona(nums, code)
    override = nums.get("persona_llm") or {}
    if (override.get("nickname")
            and str(override.get("lang") or "").lower().startswith(code)):
        base["nickname"] = str(override["nickname"])[:60]
        if override.get("description"):
            base["description"] = str(override["description"])[:160]
        base["source"] = "llm"
    return base


def _parse_json_obj(text: str) -> dict[str, Any]:
    """Достаёт JSON-объект из ответа LLM, даже если он в ```-блоке."""
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.lower().startswith("json"):
            raw = raw[4:].lstrip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        obj = json.loads(raw[start:end + 1])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _llm_persona(numbers: dict[str, Any], year: int,
                 lang: str) -> dict[str, Any] | None:
    """Прозвище от LLM. None — оставляем детерминированное."""
    try:
        from app.services import ai

        if not ai.is_configured():
            return None
        code = "en" if str(lang).lower().startswith("en") else "ru"
        genres = ", ".join(str(g.get("name")) for g in
                           (numbers.get("top_genres") or [])[:5]) or "—"
        artists = ", ".join(str(a.get("name")) for a in
                            (numbers.get("top_artists") or [])[:3]) or "—"
        plays = numbers.get("plays")
        if code == "ru":
            prompt = (
                "Придумай музыкальное альтер-эго слушателя — короткое яркое "
                "прозвище (2–4 слова) и одну фразу-описание. Опирайся только "
                f"на данные: жанры — {genres}; артисты — {artists}; "
                f"прослушиваний за {year} — {plays}. Ответь строго JSON: "
                '{"nickname": "...", "description": "..."} без markdown.'
            )
        else:
            prompt = (
                "Invent a musical alter ego for a listener: a short vivid "
                "(2–4 words) nickname and a one-line description. Use only "
                f"these facts: genres — {genres}; artists — {artists}; plays "
                f"in {year} — {plays}. Reply with strict JSON "
                '{"nickname": "...", "description": "..."} without markdown.'
            )
        answer = str(ai.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.9, max_tokens=160) or "")
        data = _parse_json_obj(answer)
        nickname = str(data.get("nickname") or "").strip()
        if not nickname:
            return None
        return {
            "nickname": nickname[:60],
            "description": str(data.get("description") or "").strip()[:160],
            "lang": code,
        }
    except Exception as e:  # noqa: BLE001
        logger.warning("year persona failed (numbers kept): {}", e)
        return None


def needs_shape_refresh(numbers: dict | None) -> bool:
    """Нужно ли досчитать новые поля для сохранённых ранее итогов."""
    if not numbers:
        return True
    if "summary_text_ru" not in numbers:
        return True
    if "persona_ru" not in numbers:
        return True
    # 0.4.4: цифры переехали на «датированное + агрегаты». Старые сохранённые
    # итоги считались только по PlayHistory (там было «3 прослушивания» при
    # реальных 100+) — такие записи пересчитываем на чтении.
    if "basis" not in numbers or "coverage" not in numbers:
        return True
    if numbers.get("filters") != "bans_v1":
        return True
    arts = numbers.get("top_artists") or []
    if arts and isinstance(arts[0], dict) and "cover_track_id" not in arts[0]:
        return True
    return False


def _prompt(n: dict[str, Any], year: int, lang: str) -> str:
    ru = lang != "en"
    top_artists = ", ".join(f"{a['name']} ({a['plays']})" for a in n["top_artists"][:5]) or "—"
    top_tracks = ", ".join(f"{t['title']} ({t['plays']})" for t in n["top_tracks"][:5]) or "—"
    top_genres = ", ".join(g["name"] for g in n["top_genres"][:5]) or "—"
    facts = (
        f"year={year}; plays={n['plays']}; unique_tracks={n['unique_tracks']}; "
        f"minutes={n['minutes']}; active_days={n['active_days']}; "
        f"peak_hour={n['peak_hour']}; discoveries={n['discoveries']}; "
        f"new_likes={n['new_likes']}; skips={n['skips']}; replays={n['replays']}; "
        f"top_artists={top_artists}; top_tracks={top_tracks}; top_genres={top_genres}"
    )
    if ru:
        return (
            "Ты пишешь короткие «итоги года» для музыкального сервиса. "
            f"Вот точные данные пользователя за {year} год:\n{facts}\n"
            "Напиши 3–4 живых предложения, изображая пересечение этих цифр. "
            "Используй ТОЛЬКО эти факты: не выдумывай названия, числа и события. "
            "Обращайся на «ты», без заголовков и markdown, без эмодзи. "
            "Если данных мало — скажи об этом честно и тепло."
        )
    return (
        "You write a short year-in-review for a music service. "
        f"Here are the exact stats for {year}:\n{facts}\n"
        "Write 3–4 lively sentences connecting these numbers. Use ONLY these "
        "facts: never invent titles, numbers or events. Speak directly to the "
        "reader, no headings, no markdown, no emoji. If data is scarce, say so."
    )


def _story(numbers: dict[str, Any], year: int, lang: str) -> tuple[str, str, str]:
    """(текст, модель, статус). Без LLM — ('', '', 'numbers')."""
    try:
        from app.services import ai

        if not ai.is_configured():
            return "", "", "numbers"
        answer = ai.chat(
            messages=[{"role": "user", "content": _prompt(numbers, year, lang)}],
            temperature=0.7, max_tokens=500,
        )
        text = str(answer or "").strip()[:2000]
        if not text:
            return "", "", "numbers"
        model = ""
        try:
            from app.services.ai_config import effective_ai

            cfg = effective_ai()
            model = str(cfg.get("model") or cfg.get("ollama_model") or "")[:128]
        except Exception:
            pass
        return text, model, "ready"
    except Exception as e:  # noqa: BLE001
        logger.warning("year story failed (numbers kept): {}", e)
        return "", "", "numbers"


def comment_of(numbers: dict[str, Any] | None, row=None,
               lang: str | None = None) -> str:
    """Текст итогов: LLM-история, иначе локальный шаблон на нужном языке."""
    story = str(getattr(row, "story", None) or "") if row is not None else ""
    if story:
        return story
    nums = numbers or {}
    lang = str(lang or getattr(row, "story_lang", None) or "ru")
    if lang.startswith("en"):
        return str(nums.get("summary_text_en") or nums.get("summary_text_ru") or "")
    return str(nums.get("summary_text_ru") or nums.get("summary_text_en") or "")


def serialize(row, lang: str | None = None) -> dict[str, Any]:
    numbers = row.numbers or {}
    return {
        "ok": True, "user_id": str(row.user_id), "year": int(row.year),
        "numbers": numbers, "story": row.story or "",
        "comment": comment_of(numbers, row, lang),
        "persona": persona_of(numbers, lang or row.story_lang or "ru"),
        "comment_source": "llm" if row.story else "numbers",
        "story_lang": row.story_lang or "ru", "model": row.model or "",
        "status": row.status or "ready", "draft": bool(row.draft),
        "generated_at": row.generated_at.isoformat() if row.generated_at else None,
    }


def _notify_once(db, user_id: str, year: int, phase: str, lang: str,
                 persona: dict[str, Any] | None = None) -> None:
    """Одно завлекающее уведомление на (пользователь, год, фаза)."""
    from app.db.models import AppSetting
    from app.services import notify as _notify

    key = f"year_summary:notify:{user_id}:{year}:{phase}"
    try:
        if db.get(AppSetting, key) is not None:
            return
        nickname = str((persona or {}).get("nickname") or "").strip()
        if lang == "en":
            title = f"Your {year} year in review is ready"
            body = (f"Your musical alter ego is “{nickname}”. "
                    f"Take a look at your year." if nickname else
                    "A whole year of music in one page — take a look before "
                    "it slips away.")
        else:
            title = f"Итоги {year} года готовы"
            body = (f"Твоё музыкальное альтер-эго — «{nickname}». "
                    f"Загляни в свои итоги." if nickname else
                    "Целый год музыки на одной странице — загляни, пока не забыл.")
        if _notify.notify(db, "info", title, body, user_id=user_id,
                          link=f"/year?year={year}",
                          meta={"route": "wrapped", "year": int(year)}) is not None:
            db.add(AppSetting(key=key, value={"notified": True}))
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("year notification failed: {}", e)
        try:
            db.rollback()
        except Exception:
            pass


def generate(db, user_id: str, year: int, *, lang: str = "ru",
             draft: bool = False, force: bool = False) -> dict[str, Any]:
    """Посчитать/обновить итоги. Сеть (LLM) не роняет цифры."""
    from app.db.models import YearSummary

    year = int(year)
    uid = str(user_id)
    row = db.query(YearSummary).filter(
        YearSummary.user_id == uid, YearSummary.year == year).first()
    if row is not None and not force:
        # Финал уже есть — черновик не перезаписываем; черновик можно обновить финалом.
        if draft or not row.draft:
            return serialize(row, lang)

    numbers = year_numbers(db, uid, year)
    persona_override = _llm_persona(numbers, year, lang)
    if persona_override:
        numbers["persona_llm"] = persona_override
    story, model, status = _story(numbers, year, lang)
    if row is None:
        row = YearSummary(user_id=uid, year=year)
        db.add(row)
    row.numbers = numbers
    row.story = story or None
    row.story_lang = lang
    row.model = model or None
    row.status = status
    row.draft = bool(draft)
    row.generated_at = utcnow()
    try:
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("year summary save failed: {}", e)
        db.rollback()
        return {"ok": False, "error": str(e)[:200], "year": year, "user_id": uid}
    _notify_once(db, uid, year, "draft" if draft else "final", lang,
                 persona=persona_of(numbers, lang))
    logger.info("year summary {}:{} draft={} status={}", uid, year, draft, status)
    return serialize(row, lang)


def run_cron(db, year: int, draft: bool, lang: str = "ru") -> dict[str, Any]:
    """Фон: пересчитать всех, у кого были прослушивания в этом году."""
    from sqlalchemy import distinct

    from app.db.models import PlayHistory

    start, end = _bounds(int(year))
    users = [str(r[0]) for r in db.query(distinct(PlayHistory.user_id)).filter(
        PlayHistory.played_at >= start, PlayHistory.played_at < end).all() if r[0]]
    out = {"ok": True, "year": int(year), "draft": bool(draft),
           "users": len(users), "done": 0, "failed": 0}
    for uid in users:
        try:
            res = generate(db, uid, int(year), lang=lang, draft=draft)
            out["done" if res.get("ok") else "failed"] += 1
        except Exception as e:  # noqa: BLE001
            out["failed"] += 1
            logger.warning("year cron failed for {}: {}", uid, e)
    return out


def latest_year(db, user_id: str) -> int | None:
    """Год с хоть одним прослушиванием (или None)."""
    from app.db.models import PlayHistory

    row = db.query(PlayHistory.played_at).filter(
        PlayHistory.user_id == str(user_id),
        PlayHistory.played_at.is_not(None),
    ).order_by(PlayHistory.played_at.desc()).first()
    return int(row[0].year) if row and row[0] else None
