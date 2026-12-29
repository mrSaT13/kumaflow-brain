"""Дедупликация треков: две библиотеки в одной таблице, один канонический трек.

Пары «локальный файл ↔ трек Navidrome» ищутся по нормализованным
артисту и названию (БЕЗ длительности в ключе — mutagen и сканер Navidrome
считают длину по-разному, бакет разводил пары). Длительность решает
«склеивать или показать человеку» внутри match_tier.
Уровни exact_meta/norm_meta сливаются автоматически, остальное —
в needs_review. Каноническим всегда становится трек Navidrome
(только у него есть id, который понимает плеер).
"""
from __future__ import annotations

import os
import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from typing import Callable

from app.core.logging import get_logger
from app.db.models import (
    Album,
    Artist,
    Favorite,
    Lyrics,
    LocalFileLink,
    PlayEvent,
    PlayHistory,
    PlaylistTrack,
    RecommendationFeedback,
    Track,
    TrackCluster,
    TrackDislike,
    TrackEmbedding,
    TrackFeatures,
    TrackMetadataEnrich,
    TrackStat,
    TrackTimeStat,
)

logger = get_logger("dedup")

# маркеры версий — такие треки дублями НЕ считаем
_VERSION_RE = re.compile(
    r"\b(live|remix|remaster|edit|extended|instrumental|acoustic|demo|version|mix|cover|karaoke|sped up|slowed|rework|remake)\b",
    re.IGNORECASE,
)

_DURATION_TOLERANCE = 2  # секунды

# Префиксы external_id, которые НЕ играют в плеере — единый источник
# services/playable.py (там же SQL-фильтр и has_navidrome).
from app.services.playable import is_local_source


def _source_rank(external_id: str | None) -> int:
    """Приоритет источника при выборе канонического трека.

    Navidrome важнее локального файла, и это не вопрос вкуса, а вопрос того,
    что происходит с результатом. `services/playlist_push.py:42` выкидывает из
    выгрузки всё с префиксом disk:/demo-, потому что плеер таких треков не
    знает. Если каноническим станет локальный трек, то трек уедет в Navidrome
    уже без физического id — и из плейлиста выпадет навсегда, а не на один
    раз. Раньше приоритета источника не было вовсе: при равных play_count и
    starred (а у дисковых они всегда 0/False, см. _scan_disk_music) выбор
    решал created_at, а `library_scan` сканирует диск ПЕРВЫМ
    (`workers/tasks/__init__.py:422`) — то есть каноническим становился именно
    локальный дубль. Отсюда «создал плейлист на 30, плеер получил 23».
    """
    return 1 if is_local_source(external_id) else 0


@lru_cache(maxsize=131072)
def norm_text(s: str | None) -> str:
    # Кэш: на 150k треков артисты/названия/альбомы многократно повторяются,
    # а norm_text вызывается и при построении ключей, и в match_tier для
    # каждой пары. Без кэша план/разбор источников тратили десятки секунд
    # CPU на одни и те же regex-нормализации.
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"[\u200b-\u200f\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _has_version_marker(title: str) -> bool:
    m = re.search(r"[\(\[]([^\)\]]+)[\)\]]", title or "")
    return bool(m and _VERSION_RE.search(m.group(1)))


def exact_key(artist: str | None, title: str | None, duration: int | None) -> tuple | None:
    """Ключ точного дубля. None — не кандидат (нет данных / версия)."""
    a, t = norm_text(artist), norm_text(title)
    if not a or not t:
        return None
    if _has_version_marker(title or ""):
        return None
    if duration is None:
        return ("notime", a, t)
    return ("dur", a, t, int(duration // 5))  # бакет 5с, точная проверка — по ±2с


def _path_exists(path: str | None) -> bool:
    """Файл реально лежит по этому пути на машине, где работает воркер.

    Нужна, чтобы при слиянии перенести ПРАВИЛЬНЫЙ путь. У строки Navidrome
    путь от имени чужой машины (Subsonic отдаёт путь сервера, а не воркера),
    и воркер такого пути не видел. Критерий «какой путь непустой» был бы
    неверным: импорт Navidrome заполняет path всегда, и выигрывал бы именно
    чужой путь.

    Одна проверка на трек и только в момент слияния — не горячий путь.
    """
    if not path or not str(path).strip():
        return False
    try:
        return os.path.isfile(str(path))
    except (OSError, ValueError):
        return False


def _dur_delta(a, b) -> float | None:
    """Модуль расхождения длительностей, либо None если сравнивать нечем."""
    try:
        if a is None or b is None:
            return None
        return abs(float(a) - float(b))
    except (TypeError, ValueError):
        return None


def _dur_tight(a, b, tol: float = 2.0) -> bool:
    """Строгий допуск: для одного и того же файла, прочитанного однимTools."""
    d = _dur_delta(a, b)
    return d is not None and d <= tol


def _dur_loose(a, b) -> bool:
    """Мягкий допуск для СРАВНЕНИЯ РАЗНЫХ ИНСТРУМЕНТОВ.

    Длительность локального файла считает mutagen из тегов, а у трека
    Navidrome — его собственный сканер. На живой библиотеке это расходится
    на секунды: один и тот же файл попадает в разные 5-секундные бакеты, и
    строгий ±2с отсекал почти всё в «требует решения». Отсюда относительный
    допуск: 5 секунд ИЛИ 1% длительности, что для трёхминутной песни
    терпит ~1.8с, а для часовой — 36с.

    Две РАЗНЫЕ песни с одинаковым названием и артистом различаются длиной
    гораздо сильнее, чем на 1%, поэтому относительный допуск не открывает
    дверь к неверной склейке — а вот абсолютные 2 секунды её открывали бы
    слишком часто.
    """
    d = _dur_delta(a, b)
    if d is None:
        return False
    try:
        base = max(abs(float(a)), abs(float(b)), 1.0)
    except (TypeError, ValueError):
        return False
    return d <= max(5.0, base * 0.01)


def match_tier(a: dict, b: dict) -> str | None:
    """Насколько уверенно две строки — одна и та же песня. None = не уверены.

    Идея взята из AudioMuse-AI (`tasks/mediaserver/registry.py`,
    `match_tier_rank_sql`): уверенность записывается в данные, а не
    подразумевается. Там же у них слой «название + артист» есть, но
    ВЫКЛЮЧЕН по умолчанию — и это правильно: два разных трека с одинаковым
    названием склеиваются в один навсегда, и это необратимо.

    Здесь та же логика, но под нашу пару «файл с диска ↔ трек Navidrome»:

      exact_meta     — название + артист + альбом совпали И длительность ±2с.
                       Это наш основной случай: теги одного файла против
                       метаданных того же файла из Navidrome.
      norm_meta      — название + артист совпали, длительность в мягком
                       допуске (5с или 1%), альбом не учитываем (Navidrome
                       мог назвать сборку иначе). Без длительности — только
                       если и альбом сошёлся, иначе это склейка вслепую.
      title_duration — совпало только название и длительность. НЕ
                       склеиваем автоматически: артиста нет, а значит
                       «Yellow» двух разных групп склеился бы в один.
      None           — не уверены, в отчёт как «требует решения».

    Чего тут нет и появится позже: уровня `fingerprint` (совпадение по
    звуковому отпечатку). Он сильнее всех, но требует, чтобы ОБА трека были
    проанализированы. Пока покрытие анализа неполное, его рано применять
    автоматически — сначала он должен просто показывать кандидатов.
    """
    # Ключи в данных find_duplicate_groups — artist_name/album_name, но
    # match_tier берётся и из других вызывающих мест, где может быть
    # artist/album. Раньше читался только короткий вариант, и артист всегда
    # выходил пустым: ЛЮБАЯ пара падала в title_duration, то есть в review,
    # и автоматическое слияние не работало бы вообще. Тест это показал.
    def _f(row: dict, *keys) -> str:
        for k in keys:
            v = row.get(k)
            if v is not None and str(v).strip():
                return str(v)
        return ""

    t1, a1 = norm_text(a.get("title")), norm_text(_f(a, "artist_name", "artist"))
    al1 = norm_text(_f(a, "album_name", "album"))
    t2, a2 = norm_text(b.get("title")), norm_text(_f(b, "artist_name", "artist"))
    al2 = norm_text(_f(b, "album_name", "album"))
    if not t1 or not t2 or t1 != t2:
        return None
    d1 = a.get("duration_sec")
    d2 = b.get("duration_sec")
    d_tight = _dur_tight(d1, d2)
    d_loose = _dur_loose(d1, d2)
    # Длительности нет — это НЕ доказательство различия. Раньше здесь
    # получалось False, и файл уезжал в «требует решения»: на живой
    # библиотеке это уводило в отчёт около 65 тысяч пар из 76 тысяч, то
    # есть отчёт показывал 10 тысяч и молчал про остальные. Отсутствие
    # данных должно понижать уверенность на ступень, а не отправлять
    # человека разбирать каждую песню.
    d_missing = _dur_delta(d1, d2) is None
    if a1 and a1 == a2:
        if al1 and al1 == al2 and d_tight:
            return "exact_meta"
        if d_loose:
            return "norm_meta"
        if d_missing:
            # Длительности нет — вслепую клеим только если и альбом сошёлся
            # (теги одного файла против метаданных того же файла). Разные
            # альбомы без длительности — в review: это могут быть разные
            # записи с одним названием.
            if al1 and al1 == al2:
                return "norm_meta"
            return "title_duration"
        return None
    if d_loose:
        return "title_duration"
    if d_missing:
        return "title_duration"
    return None


# Уровни, которые сливаются автоматически. title_duration и None — никогда.
AUTO_MERGE_TIERS = ("exact_meta", "norm_meta")
# Ранг уверенности (меньше — сильнее). Отдельно от кортежа, чтобы неизвестный
# уровень давал ValueError ещё на чтении ранга, а не падал в сравнении
# посреди перебора пар на живой библиотеке.
_TIER_RANK = {"exact_meta": 0, "norm_meta": 1}


def _pair_key(artist: str | None, title: str | None) -> tuple[str, str] | None:
    """Ключ для поиска пары «локальный файл ↔ трек Navidrome».

    ТОЛЬКО артист и название, БЕЗ длительности. Это и было причиной, почему
    на живых данных нашлось 204 совпадения из ~76 тысяч файлов: exact_key
    кладёт в ключ бакет длительности по 5 секунд, а длительность локального
    файла читает mutagen, а у трека Navidrome её считает собственный сканер.
    Они расходятся на секунды почти всегда, и стоит разойтись по разные
    стороны границы бакета — ключи становятся разными, и пара не находится
    ВООБЩЕ. До match_tier дело не доходит: он не получает кандидатов.

    Длительность никуда не делась — она проверяется в match_tier, где решает
    «склеивать или показать человеку», а не «найти или не найти».

    Версии в скобках НЕ вырезаются. Раньше `_has_version_marker` отбрасывала
    «Stupider (Remix)» целиком, и такие файлы автоматически попадали в
    «сироты» независимо от того, есть ли близнец в Navidrome. Теперь строки
    сравниваются как есть: «X (Remix)» совпадёт с «X (Remix)» и НЕ совпадёт
    с «X» — то есть защита от склейки ремикса с оригиналом сохраняется
    самим фактом неравенства строк, а возможность найти пару появляется.
    """
    a, t = norm_text(artist), norm_text(title)
    if not a or not t:
        return None
    return (a, t)


def find_cross_source_candidates(db, per_key_cap: int = 8) -> dict:
    """Пары «локальный файл ↔ трек Navidrome» + честный список сирот.

    Полный проход колонками (без ORM-нагрузки) — на 150k+ треков это
    единицы секунд. Возвращает:

      pairs            — пары, у каждой tier (см. match_tier);
      locals_with_pair — id локальных файлов, у которых нашлась хоть одна пара;
      local_orphans    — локальные файлы, у которых пары НЕТ вообще.

    per_key_cap ограничивает комбинаторный взрыв: у популярной песни бывает
    по 10-20 записей на источник, и 20×20 пар впустую. Больше 8 от каждого
    источника в группе не рассматриваем — сверх этого это всё равно не наши
    песни, а сборки одной и той же композиции.
    """
    from app.db.models import Track

    rows = db.query(
        Track.id, Track.external_id, Track.title, Track.artist_name,
        Track.album_name, Track.duration_sec,
    ).all()

    by_key: dict[tuple[str, str], dict] = {}
    for r in rows:
        k = _pair_key(r.artist_name, r.title)
        if k is None:
            continue
        slot = by_key.get(k)
        if slot is None:
            slot = by_key[k] = {"nav": [], "loc": []}
        bucket = "loc" if is_local_source(r.external_id) else "nav"
        if len(slot[bucket]) < per_key_cap:
            slot[bucket].append({
                "id": str(r.id), "title": r.title, "artist_name": r.artist_name,
                "album_name": r.album_name, "duration_sec": r.duration_sec,
                "source": "local" if bucket == "loc" else "navidrome",
            })

    pairs: list[dict] = []
    locals_with_pair: set[str] = set()
    for slot in by_key.values():
        if not slot["nav"] or not slot["loc"]:
            continue
        for lv in slot["loc"]:
            best_tier: str | None = None
            best_nav: dict | None = None
            for nv in slot["nav"]:
                got = match_tier(lv, nv)
                if got is None:
                    continue
                if got not in _TIER_RANK:
                    # title_duration внутри слота невозможен (ключ уже
                    # зафиксировал равенство артистов), но молча пропускаем,
                    # а не роняем весь проход ValueError из .index().
                    continue
                if best_tier is None or _TIER_RANK[got] < _TIER_RANK[best_tier]:
                    best_tier, best_nav = got, nv
            if best_tier is None:
                # Артист+название совпали, но длительность не сошлась даже
                # мягко. Не склеиваем и НЕ считаем сиротой: пара существует,
            # просто требует решения человека.
                locals_with_pair.add(lv["id"])
                pairs.append({**lv, "nav_id": None, "tier": None,
                              "reason": "совпали артист и название, но длительность "
                                        "расходится сильнее мягкого допуска (5с или 1%)"})
                continue
            locals_with_pair.add(lv["id"])
            pairs.append({**lv, "nav_id": best_nav["id"], "tier": best_tier,
                          "nav_title": best_nav["title"],
                          "nav_album": best_nav["album_name"],
                          "nav_dur": best_nav["duration_sec"]})

    # Сирота — строго то, у чего пары не нашлось ВООБЩЕ. Отдельно считаем
    # файлы, которые нельзя сопоставить В ПРИНЦИПЕ: нет артиста или названия,
    # значит нет ключа, значит пробовать нечего. Раньше они тонули в сиротах,
    # и было непонятно: файла нет в Navidrome или у файла битые теги.
    # Это разные действия: первое чинится сканированием Navidrome, второе —
    # правкой тегов. Поэтому два разных числа.
    local_rows = [r for r in rows if is_local_source(r.external_id)]
    unmatchable_ids = {str(r.id) for r in local_rows
                       if _pair_key(r.artist_name, r.title) is None}
    orphans = [{
        "id": str(r.id), "title": r.title, "artist_name": r.artist_name,
    } for r in local_rows
        if str(r.id) not in locals_with_pair and str(r.id) not in unmatchable_ids]
    unmatchable = [{
        "id": str(r.id), "title": r.title, "artist_name": r.artist_name,
    } for r in local_rows if str(r.id) in unmatchable_ids]

    return {
        "pairs": pairs,
        "locals_with_pair": locals_with_pair,
        "local_orphans": orphans,
        "unmatchable": unmatchable,
        "local_total": len(local_rows),
        "nav_total": len(rows) - len(local_rows),
    }


def find_duplicate_groups(db, limit_groups: int = 500) -> list[dict]:
    """Группы точных дублей. Лёгкий проход колонками (без ORM-нагрузки)."""
    rows = db.query(
        Track.id, Track.title, Track.artist_name, Track.album_name,
        Track.genre, Track.duration_sec, Track.play_count, Track.starred,
        Track.external_id, Track.created_at,
    ).all()
    buckets: dict[tuple, list] = defaultdict(list)
    for r in rows:
        k = exact_key(r.artist_name, r.title, r.duration_sec)
        if k:
            buckets[k].append(r)
    groups = []
    for k, members in buckets.items():
        if len(members) < 2:
            continue
        # точная проверка длительности внутри бакета (для "dur")
        if k[0] == "dur":
            durs = [m.duration_sec for m in members if m.duration_sec is not None]
            if durs and (max(durs) - min(durs) > _DURATION_TOLERANCE):
                continue
        members = sorted(members, key=lambda m: (
            # Сначала источник: Navidrome должен выигрывать всегда, независимо
            # от статистики. Иначе каноническим станет disk:-трек, который
            # плеер не воспроизведёт (см. _source_rank).
            _source_rank(m.external_id),
            -(m.play_count or 0), not bool(m.starred), str(m.created_at or "")))
        groups.append({
            "key": f"{k[1]} — {k[2]}",
            "keep_id": str(members[0].id),
            "tracks": [
                {"id": str(m.id), "title": m.title, "artist_name": m.artist_name,
                 "album_name": m.album_name, "genre": m.genre,
                 "duration_sec": m.duration_sec, "play_count": m.play_count or 0,
                 "starred": bool(m.starred),
                 "source": ("disk" if (m.external_id or "").startswith("disk:")
                            else "demo" if (m.external_id or "").startswith("demo-")
                            else "navidrome")}
                for m in members
            ],
        })
        if len(groups) >= limit_groups:
            break
    groups.sort(key=lambda g: len(g["tracks"]), reverse=True)
    return groups


def _move_fk(db, model, col: str, drop_ids: list[str], keep_id: str,
             extra_skip_check=None) -> int:
    """Перенести ссылки drop→keep. Возвращает число перенесённых строк."""
    moved = 0
    q = db.query(model).filter(getattr(model, col).in_(drop_ids))
    for row in q.all():
        if extra_skip_check is not None and extra_skip_check(row):
            db.delete(row)
            continue
        setattr(row, col, keep_id)
        moved += 1
    return moved


def merge_tracks(db, keep_id: str, drop_ids: list[str]) -> dict:
    """Сшить дубли в канонический: статистика суммируется, ссылки переносятся.

    Защита от дублей PK (Favorite/Dislike/Lyrics/...): если у keep уже есть
    такая же строка — строка дубля удаляется. Счётчики TrackStat/TrackTimeStat
    суммируются (user[,hour]), показы RecommendationFeedback переносятся.
    """
    drop_ids = [d for d in drop_ids if d != keep_id]
    if not drop_ids:
        return {"ok": False, "error": "nothing to merge"}
    keep = db.get(Track, keep_id)
    drops = [db.get(Track, d) for d in drop_ids]
    drops = [d for d in drops if d is not None]
    if not keep or not drops:
        return {"ok": False, "error": "track not found"}

    # --- Защита от необратимой потери -------------------------------------
    # external_id — это то, чем Navidrome-строка связана с плеером, и
    # merge_tracks его НЕ переносит: строка просто удаляется. Значит если
    # канонической окажется локальная копия, номер Navidrome исчезнет из базы
    # навсегда, трек станет неиграбельным, и восстановить его можно будет
    # только повторным импортом библиотеки. Раньше выбор канонического
    # решался сортировкой (см. _source_rank), но на живых базах с уже
    # слитыми неправильно строками и при автослиянии по чекбоксу повтор —
    # это тихая и необратимая потеря. Поэтому проверяем здесь, независимо от
    # того, кто вызвал слияние.
    if is_local_source(keep.external_id):
        _adopt = next((d for d in drops if not is_local_source(d.external_id)), None)
        if _adopt is not None:
            # Кто-то отдал слияние «не тем». Не спорим: меняем канонического
            # местами. Все ссылки переедут на нового keep, а локальная строка
            # станет дублем — ровно то, что нужно.
            drops.append(keep)
            keep = _adopt
            # ВАЖНО: ниже весь код работает со строкой keep_id (FK-переносы,
            # LocalFileLink, return). Без пересборки они уехали бы на старую
            # локальную строку, которую в конце удаляем. drop_ids тоже
            # пересобираем из объектов: в нём ещё лежит id нового keep.
            keep_id = str(keep.id)
            drop_ids = [str(d.id) for d in drops]
            logger.info("merge: каноническим сделан трек Navidrome {} вместо "
                        "локальной копии", str(keep.id)[:8])
        else:
            # Локальных и играбельных в группе нет — сливать нечего опасного.
            pass

    # Страховка второго уровня: если канонической всё же осталась строка без
    # номера Navidrome, а среди дублей номер есть —adoptим его. Тогда трек
    # останется играбельным независимо от того, в каком порядке пришли id.
    if is_local_source(keep.external_id) or not str(keep.external_id or "").strip():
        _ext = next((str(d.external_id or "") for d in drops
                     if not is_local_source(d.external_id)), None)
        if _ext:
            logger.info("merge {}: подставляем external_id Navidrome из дубля",
                        str(keep.id)[:8])
            keep.external_id = _ext[:128]

    total_plays = keep.play_count or 0
    # Помечаем файлы с диска, чьи строки сейчас исчезнут, как «уже учтённые».
    # Без этого стройка не держится: external_id локального трека — хэш пути, и
    # сканер создаёт строку заново, если её нет в tracks (tasks/__init__.py,
    # _scan_disk_music). Слил дубли — крон ночью вернул их, и через неделю всё
    # выглядело бы так, будто чинить бесполезно. Здесь факт живёт на строке
    # Navidrome и переживает удаление локальной копии.
    _linked = 0
    try:
        for d in drops:
            _ph = str(d.external_id or "")
            if not is_local_source(_ph):
                continue
            try:
                db.merge(LocalFileLink(path_hash=_ph, track_id=keep_id))
                _linked += 1
            except Exception:
                continue
    except Exception as e:  # noqa: BLE001 — слияние важнее пометки
        logger.warning("merge {}: не удалось пометить файлы учтёнными: {}",
                       keep_id[:8], e)
    for d in drops:
        total_plays += d.play_count or 0
        if d.starred:
            keep.starred = True
        if d.rating and (not keep.rating or d.rating > keep.rating):
            keep.rating = d.rating
        if d.last_played_at and (not keep.last_played_at or d.last_played_at > keep.last_played_at):
            keep.last_played_at = d.last_played_at
        # обложка: добираем если у keep нет
        if not keep.cover_art_id and d.cover_art_id:
            keep.cover_art_id = d.cover_art_id
        # Путь к файлу. У Navidrome-строки он ЧУЖОЙ: Subsonic отдаёт путь от
        # имени своей машины, воркер такого пути не видел. Локальная строка —
        # единственная, кто знает реальный путь на смонтированной папке, и без
        # переноса мозг его терял. Нужно для пересчёта анализа (force) и для
        # CLAP-эмбеддинга по аудио; при отсутствии файла их спасёт скачивание
        # из Navidrome, но это медленно.
        #
        # Критерий — «какой путь существует», а не «какой непустой»: правило
        # «если у keep пусто» почти не срабатывало, потому что импорт
        # Navidrome заполняет path всегда, и выигрывал бы как раз чужой путь.
        # Проверка одноразовая на трек при слиянии, не в горячем пути.
        if d.path and not _path_exists(keep.path):
            if _path_exists(d.path):
                keep.path = d.path
            elif not str(keep.path or "").strip():
                keep.path = d.path
        if not keep.genre and d.genre:
            keep.genre = d.genre
        if not keep.year and d.year:
            keep.year = d.year
    keep.play_count = total_plays

    moved: dict[str, int] = {}

    def _pk_skip(model, extra_cols: tuple):
        def check(row):
            filt = [getattr(model, c) == getattr(row, c) for c in extra_cols]
            filt.append(getattr(model, [c for c in ("track_id",) if hasattr(model, c)][0]) == keep_id)
            return db.query(model).filter(*filt).first() is not None
        return check

    # Favorite(user,track), TrackDislike(user,track): скип если у keep уже есть
    for model in (Favorite, TrackDislike):
        n = 0
        for row in db.query(model).filter(model.track_id.in_(drop_ids)).all():
            if db.query(model).filter_by(user_id=row.user_id, track_id=keep_id).first():
                db.delete(row)
            else:
                row.track_id = keep_id
                n += 1
        moved[model.__tablename__] = n
    # PlayHistory / PlayEvent: просто переносим (PK по id)
    for model in (PlayHistory, PlayEvent):
        moved[model.__tablename__] = _move_fk(db, model, "track_id", drop_ids, keep_id)
    # PlaylistTrack(playlist,track): скип-дубли позиций
    n = 0
    for row in db.query(PlaylistTrack).filter(PlaylistTrack.track_id.in_(drop_ids)).all():
        if db.query(PlaylistTrack).filter_by(playlist_id=row.playlist_id, track_id=keep_id).first():
            db.delete(row)
        else:
            row.track_id = keep_id
            n += 1
    moved["playlist_tracks"] = n
    # Lyrics / Enrich / Features / Embedding / Cluster (PK track_id[+...]): перенос или удаление
    for model in (Lyrics, TrackMetadataEnrich, TrackFeatures, TrackEmbedding, TrackCluster):
        n = 0
        for row in db.query(model).filter(model.track_id.in_(drop_ids)).all():
            exists_q = db.query(model).filter(model.track_id == keep_id)
            if hasattr(model, "provider"):
                exists_q = exists_q.filter(model.provider == row.provider)
            if hasattr(model, "source"):
                exists_q = exists_q.filter(model.source == row.source)
            if hasattr(model, "model"):
                exists_q = exists_q.filter(model.model == row.model)
            if hasattr(model, "algorithm"):
                exists_q = exists_q.filter(model.algorithm == row.algorithm)
            if exists_q.first() is not None:
                db.delete(row)
            else:
                row.track_id = keep_id
                n += 1
        moved[model.__tablename__] = n
    # TrackStat / TrackTimeStat (PK user[,hour],track): счётчики СУММИРУЕМ,
    # иначе статистика волны («часто в этот час», скоры вкуса) теряется вместе
    # с удалённым дублем. last_played — максимум из двух.
    for model, _sum_cols in (
        (TrackStat, ("plays", "skips", "early_skips", "replays",
                     "seek_backs", "abandons", "completes", "mobile_score")),
        (TrackTimeStat, ("plays", "likes", "skips")),
    ):
        n = 0
        for row in db.query(model).filter(model.track_id.in_(drop_ids)).all():
            filt = [model.user_id == row.user_id, model.track_id == keep_id]
            if hasattr(model, "hour"):
                filt.append(model.hour == row.hour)
            keep_row = db.query(model).filter(*filt).first()
            if keep_row is None:
                row.track_id = keep_id
            else:
                for c in _sum_cols:
                    setattr(keep_row, c, (getattr(keep_row, c) or 0) + (getattr(row, c) or 0))
                if getattr(row, "last_played", None) and (
                        not getattr(keep_row, "last_played", None)
                        or row.last_played > keep_row.last_played):
                    keep_row.last_played = row.last_played
                db.delete(row)
            n += 1
        moved[model.__tablename__] = n
    # RecommendationFeedback (PK id): просто переносим показы на keep —
    # иначе метрики волны повиснут на удалённом track_id.
    moved[RecommendationFeedback.__tablename__] = _move_fk(
        db, RecommendationFeedback, "track_id", drop_ids, keep_id)

    for d in drops:
        db.delete(d)
    db.commit()
    logger.info("merged {} dupes into {}: {}, files_marked={}", len(drops),
                keep_id[:8], moved, _linked)
    return {"ok": True, "keep_id": keep_id, "merged": len(drops), "moved": moved,
            "files_marked": _linked}


def auto_merge_exact(db, limit_groups: int = 2000) -> dict:
    """Автослияние для чекбокса «автоматом после сканирования» и кнопки
    «Сшить все точные».

    Раньше шло своим путём через find_duplicate_groups — бакет длительности
    по 5 секунд в ключе, и на живой библиотеке это находило ~200 пар из
    десятков тысяч. То есть галочка, которую мы советуем включить, чинила
    почти ничего, а её цифры расходились с планом «Перелить».

    Теперь делегирует единственному массовому пути — recannonicalize:
    поиск пар по артисту и названию, склейка только exact_meta/norm_meta.
    Ключи groups/merged сохранены: их читают лог сканирования
    (tasks/__init__.py) и тост кнопки. limit_groups больше не ограничивает
    (поиск пар идёт полным проходом), параметр оставлен для совместимости.
    """
    _ = limit_groups
    res = recannonicalize(db, dry_run=False)
    return {
        "groups": res.get("groups", 0),
        "merged": res.get("tracks_merged", 0),
        "features_moved": res.get("features_moved", 0),
        "needs_review": res.get("needs_review", 0),
        "unmatchable": res.get("unmatchable", 0),
    }


def source_report(db) -> dict:
    """Разбор библиотеки по источнику. Только чтение — ничего не меняет.

    Нужен, чтобы перед любым массовым слиянием понимать масштаб: сколько
    треков реально играет в плеере (Navidrome), сколько существует только как
    локальный файл, и сколько локальных копий можно безопасно убрать, потому
    что у них есть Navidrome-двойник.
    """
    from app.db.models import TrackFeatures

    # Один полный проход вместо двух: раньше здесь отдельно грузились все
    # треки для подсчёта nav/loc, а find_cross_source_candidates грузил их
    # ещё раз. Счётчики nav/loc/orphan_samples нигде не использовались —
    # в return идут итоги из cands (та же логика is_local_source).
    # --- Новый поиск пар: ТОЛЬКО артист + название, без бакета длительности ---
    # Старый путь (find_duplicate_groups + exact_key) на живых данных дал
    # 204 совпадения из ~76 тысяч файлов: бакет длительности по 5 секунд
    # разводил ключи, потому что mutagen и сканер Navidrome считают длину
    # по-разному. Длительность остаётся проверкой в match_tier, но больше
    # не участвует в ПОИСКЕ.
    cands = find_cross_source_candidates(db)
    pairs = cands["pairs"]
    # Один проход вместо двух: было `weak = [p for p in pairs if p not in safe]` —
    # O(n²) сравнений dict'ов, на ~10к парах висело заметно.
    safe: list[dict] = []
    weak: list[dict] = []
    for p in pairs:
        if p.get("tier") in AUTO_MERGE_TIERS and p.get("nav_id"):
            safe.append(p)
        else:
            weak.append(p)
    by_tier: dict[str, int] = {}
    for p in safe:
        by_tier[p["tier"]] = by_tier.get(p["tier"], 0) + 1

    with_features = db.query(TrackFeatures.track_id).count()
    no_dur = sum(1 for p in safe if p.get("nav_dur") is None)
    # САМОПРОВЕРКА ОТЧЁТА. Первый прогон на живой библиотеке дал 204 «слить
    # можно» и 1 519 «сирот» — а локальных файлов было 77 912. То есть 76
    # тысяч молча не попали ни в одну категорию, и это выглядело как правда,
    # потому что невязавшиеся просто не показывались. Такую арифметику обязан
    # считать сам отчёт, а не человек глазами.
    accounted = (len(safe) + len(weak) + len(cands["local_orphans"])
                 + len(cands["unmatchable"]))
    unaccounted = cands["local_total"] - accounted
    if unaccounted:
        logger.warning("source_report: не учтено {} локальных файлов из {} — "
                       "вероятно, пустой артист или название", unaccounted,
                       cands["local_total"])
    return {
        "total": cands["local_total"] + cands["nav_total"],
        "navidrome": cands["nav_total"],
        "local": cands["local_total"],
        "local_with_navidrome_twin": len(safe),
        "local_orphans_no_twin": len(cands["local_orphans"]),
        "orphan_samples": cands["local_orphans"][:20],
        "unmatchable": len(cands["unmatchable"]),
        "unmatchable_samples": cands["unmatchable"][:10],
        "cross_source_groups": len(pairs),
        "by_tier": by_tier,
        "needs_review": len(weak),
        "pairs_without_duration": no_dur,
        # Четыре числа обязаны дать local. Если не дают — отчёт врёт, и это
        # должно быть видно сразу, а не через месяц на живых данных.
        "accounted": accounted,
        "unaccounted": unaccounted,
        "balances": unaccounted == 0,
        "review_samples": [
            {"title": p.get("title"), "artist_name": p.get("artist_name"),
             "local_dur": p.get("duration_sec"), "nav_dur": p.get("nav_dur"),
             "tier": p.get("tier"), "reason": p.get("reason")}
            for p in weak[:20]
        ],
        "with_features": with_features,
        "note": ("Локальные копии с двойником в Navidrome можно слить в пользу "
                 "Navidrome — фичи переедут, плеер получит id. Без двойника "
                 "трогать нельзя: это единственные носители файла. Слабые "
                 "совпадения — в needs_review, автоматом не сливаются."),
    }


@lru_cache(maxsize=1)
def _music_path_roots() -> tuple[str, ...]:
    """Нормализованные известные корни музыки (считаются один раз на процесс)."""
    raw_roots = ["/music", os.getenv("MUSIC_DIR", "")]
    try:
        from app.core.config import get_settings

        raw_roots.append(get_settings().music_dir or "")
    except Exception:
        pass
    out: list[str] = []
    for root in raw_roots:
        if not root:
            continue
        root = root.strip().replace("\\", "/")
        try:
            root = os.path.normpath(root).replace("\\", "/").rstrip("/")
        except (OSError, ValueError):
            root = root.rstrip("/")
        if root and root not in out:
            out.append(root)
    return tuple(out)


def _norm_file_path(value: str | None) -> str:
    """Stable comparison key for a file path, independent of tag metadata."""
    if not value:
        return ""
    s = str(value).strip().replace("\\", "/")
    try:
        s = os.path.normpath(s).replace("\\", "/")
    except (OSError, ValueError):
        pass
    s = s.rstrip("/")

    # Navidrome reports paths relative to its music root, while _scan_disk_music
    # stores absolute paths inside the shared mount. Canonicalize both to the
    # library-relative path only when an *actual known root* is a prefix.
    for root in _music_path_roots():
        prefix = root + "/"
        if s.casefold().startswith(prefix.casefold()):
            s = s[len(prefix):].lstrip("/")
            break

    # Navidrome/Windows and mounted disks may differ in case. Matching is
    # bounded to the same server_id + identical normalized file path.
    return s.casefold()


def _path_keep_rank(member, preferred_ids: set[str] | None = None) -> tuple:
    member_id = str(getattr(member, "id", ""))
    external_id = str(getattr(member, "external_id", "") or "")
    preferred = member_id in (preferred_ids or set())
    stamp = getattr(member, "updated_at", None) or getattr(member, "created_at", None)
    try:
        recency = -(stamp.timestamp() if stamp else 0.0)
    except (AttributeError, ValueError, OSError):
        recency = 0.0
    return (
        0 if preferred else 1,
        _source_rank(external_id),
        recency,
        -(getattr(member, "play_count", None) or 0),
        not bool(getattr(member, "starred", False)),
        str(getattr(member, "created_at", "") or ""),
    )


def find_path_duplicate_groups(
    db,
    preferred_ids: set[str] | None = None,
    server_id: str | None = None,
) -> list[dict]:
    """Find duplicates proven to be the same file, independent of changed tags.

    A match requires the same normalized file path *and* the same server.
    Navidrome library-relative and disk absolute paths under a known shared
    music root are canonicalized. Artist/title is never sufficient.
    """
    # Колонки, а не ORM-объекты Track: на 150k строк гидратация 150k ORM-
    # объектов занимала десятки секунд и сотни мегабайт, из-за чего план
    # перелива упирался в statement_timeout/память. Для сравнения путей и
    # выбора keep нужны только эти поля.
    query = db.query(
        Track.id,
        Track.server_id,
        Track.external_id,
        Track.path,
        Track.title,
        Track.artist_name,
        Track.album_name,
        Track.duration_sec,
        Track.play_count,
        Track.starred,
        Track.created_at,
        Track.updated_at,
    ).filter(Track.path.isnot(None), Track.path != "")
    if server_id:
        query = query.filter(Track.server_id == server_id)

    buckets: dict[tuple[str, str], list] = defaultdict(list)
    for member in query.all():
        path_key = _norm_file_path(getattr(member, "path", None))
        if not path_key:
            continue
        member_server = str(getattr(member, "server_id", "") or "")
        buckets[(member_server, path_key)].append(member)

    preferred = {str(item) for item in (preferred_ids or set())}
    groups: list[dict] = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda member: _path_keep_rank(member, preferred))
        keep = members[0]
        drops = members[1:]
        keep_id = str(getattr(keep, "id"))
        drop_ids = [str(getattr(member, "id")) for member in drops]
        title = str(getattr(keep, "title", "") or "")
        artist = str(getattr(keep, "artist_name", "") or "")
        groups.append({
            "key": f"{artist} — {title}",
            "title": title,
            "artist_name": artist,
            "keep_id": keep_id,
            "drop_ids": drop_ids,
            "drop_count": len(drop_ids),
            "tier": "same_file",
            "action": "merge_same_file",
            "reason": "identical file path; metadata or external id may have changed",
        })
    return groups


def _track_match_dict(track) -> dict:
    return {
        "id": str(getattr(track, "id", "") or ""),
        "title": getattr(track, "title", None),
        "artist_name": getattr(track, "artist_name", None),
        "album_name": getattr(track, "album_name", None),
        "duration_sec": getattr(track, "duration_sec", None),
    }


def _prune_stale_catalog_rows(
    db,
    server_id: str,
    current_album_ids: set[str] | None,
    current_artist_ids: set[str] | None,
    *,
    dry_run: bool,
) -> dict:
    """Remove album/artist rows no longer returned by Navidrome and unreferenced."""
    result = {"albums": 0, "artists": 0}
    if not current_album_ids and not current_artist_ids:
        return result

    album_refs = {
        str(row[0]) for row in db.query(Track.album_external_id)
        .filter(Track.server_id == server_id).all() if row[0]
    }
    artist_refs = {
        str(row[0]) for row in db.query(Track.artist_external_id)
        .filter(Track.server_id == server_id).all() if row[0]
    }
    artist_refs.update(
        str(row[0]) for row in db.query(Album.artist_external_id)
        .filter(Album.server_id == server_id).all() if row[0]
    )

    stale_albums: list = []
    if current_album_ids:
        for row in db.query(Album).filter(Album.server_id == server_id).all():
            ext = str(getattr(row, "external_id", "") or "")
            if ext and ext not in current_album_ids and ext not in album_refs:
                stale_albums.append(row)

    stale_artists: list = []
    if current_artist_ids:
        for row in db.query(Artist).filter(Artist.server_id == server_id).all():
            ext = str(getattr(row, "external_id", "") or "")
            if (ext and ext not in current_artist_ids and ext not in artist_refs
                    and not getattr(row, "starred_at", None)):
                stale_artists.append(row)

    if dry_run:
        result["albums"] = len(stale_albums)
        result["artists"] = len(stale_artists)
        return result

    for row in stale_albums:
        db.delete(row)
    for row in stale_artists:
        db.delete(row)
    db.commit()
    result["albums"] = len(stale_albums)
    result["artists"] = len(stale_artists)
    return result


def mark_missing_tracks(
    db,
    server_id: str,
    current_external_ids: set[str] | list[str] | tuple[str, ...],
    *,
    album_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    exclude_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """0.5.20: пометить ``missing_since`` треки Navidrome, которых нет в снимке.

    ``current_external_ids`` — актуальные ID из Navidrome («Сверка ID» / скан
    библиотеки). Строки с external_id из снимка — снимаем пометку (трек
    вернулся); строки Navidrome (не disk:/demo-) вне снимка — помечаем датой;
    локальные disk:-строки не трогаем. Если передан ``album_ids``, треки
    текущих альбомов не помечаем: их мог не отдать getAlbum при частичном
    сбое (альбом в снимке, песен нет). Пустой снимок = ничего не делаем
    (защита от «пометить всё»).

    Возвращает ``{marked, restored, missing_total, present}``.
    """
    current = {str(x) for x in (current_external_ids or []) if x}
    if not current:
        return {"marked": 0, "restored": 0, "missing_total": 0, "present": 0,
                "skipped": "empty_snapshot"}
    albums = {str(x) for x in (album_ids or []) if x}
    excluded = {str(x) for x in (exclude_ids or []) if x}
    rows = (
        db.query(Track.id, Track.external_id, Track.album_external_id, Track.missing_since)
        .filter(Track.server_id == server_id)
        .all()
    )
    to_mark: list[str] = []
    to_restore: list[str] = []
    missing_total = 0
    present = 0
    stamp = now or datetime.utcnow()
    for rid, ext, alb, ms in rows:
        if is_local_source(str(ext or "")):
            continue
        ext_s = str(ext or "")
        if ext_s in current:
            present += 1
            if ms is not None:
                to_restore.append(str(rid))
        elif str(rid) in excluded:
            # dry-run превью: строка будет слита с актуальной — не «пропавшая»
            continue
        elif albums and str(alb or "") in albums:
            # Альбом есть в снимке, а трек не пришёл — вероятно, getAlbum не
            # ответил; не прячем трек, оставляем как было.
            if ms is not None:
                missing_total += 1
        elif ms is None:
            to_mark.append(str(rid))
            missing_total += 1
        else:
            missing_total += 1
    if dry_run:
        return {"marked": len(to_mark), "restored": len(to_restore),
                "missing_total": missing_total, "present": present}
    for i in range(0, len(to_mark), 500):
        chunk = to_mark[i:i + 500]
        db.query(Track).filter(Track.id.in_(chunk)).update(
            {"missing_since": stamp}, synchronize_session="fetch")
    for i in range(0, len(to_restore), 500):
        chunk = to_restore[i:i + 500]
        db.query(Track).filter(Track.id.in_(chunk)).update(
            {"missing_since": None}, synchronize_session="fetch")
    return {"marked": len(to_mark), "restored": len(to_restore),
            "missing_total": missing_total, "present": present}


def reconcile_navidrome_snapshot(
    db,
    server_id: str,
    current_external_ids: set[str] | list[str] | tuple[str, ...],
    *,
    current_album_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    current_artist_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    dry_run: bool = True,
    progress: Callable[[str, int, int], None] | None = None,
    mark_missing: bool = True,
    mark_guard_albums: bool = False,
) -> dict:
    """Merge stale KumaFlow rows into the IDs returned by the current Navidrome scan.

    The snapshot is trusted only for the supplied server. Stale Navidrome rows
    are never deleted outright: they are merged into the current row so
    features, history, likes, ratings, stats and playlists survive.
    Remaining unmatched Navidrome rows (без пары) получают ``missing_since``
    (0.5.20) и перестают попадать в волну/плейлисты, пока не вернутся в
    снимок.
    """
    current_ids = {str(item) for item in (current_external_ids or []) if item}
    album_ids = {str(item) for item in (current_album_ids or []) if item}
    artist_ids = {str(item) for item in (current_artist_ids or []) if item}
    if not current_ids:
        return {"ok": False, "error": "empty_snapshot", "merged": 0, "unmatched": 0}

    rows = db.query(Track).filter(Track.server_id == server_id).all()

    def _is_navidrome(track) -> bool:
        return not is_local_source(str(getattr(track, "external_id", "") or ""))

    current_rows = [
        row for row in rows
        if _is_navidrome(row) and str(getattr(row, "external_id", "") or "") in current_ids
    ]
    current_track_ids = {str(getattr(row, "id")) for row in current_rows}
    stale_rows = [
        row for row in rows
        if _is_navidrome(row) and str(getattr(row, "external_id", "") or "") not in current_ids
    ]

    plan: list[dict] = []
    scheduled_drops: set[str] = set()

    # Same file path wins even when tags and external ids changed.
    for group in find_path_duplicate_groups(
        db,
        preferred_ids=current_track_ids,
        server_id=server_id,
    ):
        plan.append(group)
        scheduled_drops.update(str(drop) for drop in group["drop_ids"])

    if progress:
        progress("path", len(plan), max(1, len(plan)))

    # Fallback for stale rows without a usable path: conservative metadata only.
    # Index by normalized artist+title instead of comparing every stale row with
    # every current row (that was O(n*m) and could stall the worker).
    current_by_name: dict[tuple[str, str], list[tuple[dict, str]]] = defaultdict(list)
    for row in current_rows:
        item = _track_match_dict(row)
        key = (norm_text(item.get("artist_name")), norm_text(item.get("title")))
        if not all(key):
            continue
        candidates = current_by_name[key]
        if len(candidates) < 50:  # bounded: common titles must not explode scoring
            candidates.append((item, str(row.id)))

    for stale in stale_rows:
        stale_id = str(getattr(stale, "id"))
        if stale_id in scheduled_drops:
            continue
        want = _track_match_dict(stale)
        key = (norm_text(want.get("artist_name")), norm_text(want.get("title")))
        best_tier: str | None = None
        best_keep: str | None = None
        for candidate, keep_id in current_by_name.get(key, []):
            tier = match_tier(want, candidate)
            if tier not in AUTO_MERGE_TIERS:
                continue
            if best_tier is None or _TIER_RANK[tier] < _TIER_RANK[best_tier]:
                best_tier, best_keep = tier, keep_id
        if best_keep is None or best_tier is None:
            continue
        plan.append({
            "key": f"{want.get('artist_name') or ''} — {want.get('title') or ''}",
            "title": want.get("title"),
            "artist_name": want.get("artist_name"),
            "tier": best_tier,
            "action": "merge_stale_external_id",
            "keep_id": best_keep,
            "drop_ids": [stale_id],
            "drop_count": 1,
        })
        scheduled_drops.add(stale_id)

    if progress:
        progress("plan", len(plan), max(1, len(plan)))

    if dry_run:
        stale_catalog = _prune_stale_catalog_rows(
            db, server_id, album_ids, artist_ids, dry_run=True,
        )
        missing_preview = {"marked": 0, "restored": 0, "missing_total": 0}
        if mark_missing:
            try:
                missing_preview = mark_missing_tracks(
                    db, server_id, current_ids,
                    album_ids=(album_ids if mark_guard_albums else None),
                    exclude_ids=scheduled_drops,
                    dry_run=True,
                )
            except Exception as exc:  # noqa: BLE001 — превью не должно ронять план
                logger.warning("navidrome missing preview failed: {}", exc)
        return {
            "ok": True,
            "dry_run": True,
            "server_id": str(server_id),
            "current": len(current_rows),
            "stale": len(stale_rows),
            "groups": len(plan),
            "tracks_to_merge": sum(int(item.get("drop_count", 0)) for item in plan),
            "unmatched": max(0, len(stale_rows) - len(scheduled_drops & {str(row.id) for row in stale_rows})),
            "stale_albums": stale_catalog["albums"],
            "stale_artists": stale_catalog["artists"],
            "missing_to_mark": missing_preview.get("marked", 0),
            "missing_to_restore": missing_preview.get("restored", 0),
            "plan": plan,
        }

    merged = 0
    failed = 0
    for idx, item in enumerate(plan, 1):
        try:
            res = merge_tracks(db, str(item["keep_id"]), [str(x) for x in item["drop_ids"]])
            if res.get("ok"):
                merged += int(res.get("merged", 0))
        except Exception as exc:  # noqa: BLE001 — one bad pair must not kill the scan
            failed += 1
            logger.warning("navidrome snapshot merge {} failed: {}", item.get("key"), exc)
            db.rollback()
        if progress and (idx % 100 == 0 or idx == len(plan)):
            progress("merge", idx, len(plan))

    remaining = 0
    try:
        for row in db.query(Track).filter(Track.server_id == server_id).all():
            if _is_navidrome(row) and str(getattr(row, "external_id", "") or "") not in current_ids:
                remaining += 1
    except Exception as exc:  # noqa: BLE001 — reconcile is best-effort
        logger.warning("navidrome stale count failed: {}", exc)

    stale_catalog = _prune_stale_catalog_rows(
        db, server_id, album_ids, artist_ids, dry_run=False,
    )

    # 0.5.20: оставшиеся без пары stale-строки помечаем missing_since, чтобы
    # волна/плейлисты их не отдавали (раньше sEDB5…/OfX8W…/z66hS… висели в
    # выдаче и станция получала «Song not found»/JSON вместо аудио).
    mark_res = {"marked": 0, "restored": 0, "missing_total": 0}
    if mark_missing:
        try:
            mark_res = mark_missing_tracks(
                db, server_id, current_ids,
                album_ids=(album_ids if mark_guard_albums else None),
                dry_run=False,
            )
        except Exception as exc:  # noqa: BLE001 — пометка не должна ронять сверку
            logger.warning("navidrome missing mark failed: {}", exc)
            db.rollback()

    return {
        "ok": True,
        "dry_run": False,
        "server_id": str(server_id),
        "current": len(current_rows),
        "stale": len(stale_rows),
        "groups": len(plan),
        "merged": merged,
        "failed": failed,
        "remaining_stale": remaining,
        "marked_missing": mark_res.get("marked", 0),
        "restored_present": mark_res.get("restored", 0),
        "missing_total": mark_res.get("missing_total", 0),
        "deleted_albums": stale_catalog["albums"],
        "deleted_artists": stale_catalog["artists"],
    }


def prune_orphan_local_catalog(db, server_id: str | None = None) -> dict:
    """0.5.17: подчистить осиротевшие строки локального каталога после перелива.

    `merge_tracks` сливает только Track и переносит ссылки на канонический
    трек Navidrome. Но при сканировании диска создаются ещё и строки
    artists/albums с external_id `dartist:...` / `dalbum:...`. После перелива
    на них никто не ссылается, и они остаются в каталоге (счётчики
    «артистов/альбомов» в библиотеке выглядят задублированными), пока не
    пройдёт следующий reconcile со снимком Navidrome.

    Здесь удаляем ТОЛЬКО локальные (`dartist:`/`dalbum:`) записи без ссылок
    из треков/альбомов; строки Navidrome и всё, на что есть ссылка, не
    трогаем. Подписанные (starred) артисты остаются. Возвращает счётчики.
    """
    from app.db.models import Album, Artist, Track

    out = {"albums": 0, "artists": 0}
    try:
        album_refs = {str(r[0]) for r in db.query(Track.album_external_id)
                      .filter(Track.album_external_id.isnot(None)).distinct().all()
                      if r[0]}
        artist_refs = {str(r[0]) for r in db.query(Track.artist_external_id)
                       .filter(Track.artist_external_id.isnot(None)).distinct().all()
                       if r[0]}
        aq = db.query(Album.external_id, Album.artist_external_id).filter(
            Album.external_id.like("dalbum:%"))
        if server_id:
            aq = aq.filter(Album.server_id == server_id)
        stale_albums: list[str] = []
        for aext, aartist in aq.all():
            aext_s = str(aext or "")
            if not aext_s.startswith("dalbum:"):
                continue
            if aartist:
                artist_refs.add(str(aartist))
            if aext_s not in album_refs:
                stale_albums.append(aext_s)
        if stale_albums:
            for i in range(0, len(stale_albums), 500):
                chunk = stale_albums[i:i + 500]
                dq = db.query(Album).filter(Album.external_id.in_(chunk))
                if server_id:
                    dq = dq.filter(Album.server_id == server_id)
                out["albums"] += dq.delete(synchronize_session=False)
        # После удаления альбомов их artist-ссылки больше не держат артиста.
        still_artist_refs = {str(r[0]) for r in db.query(Album.artist_external_id)
                             .filter(Album.artist_external_id.isnot(None)).distinct().all()
                             if r[0]}
        artist_refs = {r for r in artist_refs
                       if r in still_artist_refs
                       or r in {str(x[0]) for x in db.query(Track.artist_external_id)
                                .filter(Track.artist_external_id.isnot(None)).distinct().all()
                                if x[0]}}
        rq = db.query(Artist.id, Artist.external_id, Artist.starred_at).filter(
            Artist.external_id.like("dartist:%"))
        if server_id:
            rq = rq.filter(Artist.server_id == server_id)
        stale_artist_ids: list[str] = []
        for aid, aext, starred in rq.all():
            aext_s = str(aext or "")
            if not aext_s.startswith("dartist:"):
                continue
            if aext_s in artist_refs or starred:
                continue
            stale_artist_ids.append(str(aid))
        if stale_artist_ids:
            for i in range(0, len(stale_artist_ids), 500):
                chunk = stale_artist_ids[i:i + 500]
                out["artists"] += db.query(Artist).filter(
                    Artist.id.in_(chunk)).delete(synchronize_session=False)
        if out["albums"] or out["artists"]:
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("prune_orphan_local_catalog failed: {}", e)
        try:
            db.rollback()
        except Exception:
            pass
    return out


def recannonicalize(
    db,
    dry_run: bool = True,
    limit_groups: int = 10000,
    progress: Callable[[str, int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Пересобрать канонические треки в пользу Navidrome (repair, не только plan).

    Что делает. Находит группы, где смешаны оба источника, и если каноническим
    сейчас локальный (disk:/demo-) трек — переливает всё в Navidrome-член
    группы: TrackFeatures, эмбеддинги, лайки, история, плейлисты. Отдельно
    сливает записи с одинаковым путём одного файла, даже если теги или
    external id изменились после rescan.

    Зачем. `library_scan` historically сканировал диск ПЕРВЫМ, поэтому у
    никогда неигранных треков канонической строкой становилась локальная копия
    (у disk-строк play_count всегда 0 и starred False, так что статистика не
    могла перевесить). Плейлист из таких треков при выгрузке в Navidrome терял
    их: `playlist_push` пропускает disk:-префиксы, потому что плеер такого id
    не знает. Слить их «правильно» — значит сделать Navidrome-строку
    канонической, и тогда трек уедет в плеер, а его аудио-фичи (единственная
    причина вообще сканировать диск) переедут на неё.

    dry_run=True (по умолчанию) — только план, ничего не меняет.

    ``progress(stage, done, total)`` вызывается для фоновой задачи:
    stage="plan" — план готов (total = сколько треков слить),
    stage="merge" — обработано done треков из total (каждые 25 групп).
    ``should_stop()`` проверяется перед началом и каждые 20 групп; при True
    цикл останавливается, уже слитые пары сохранены (commit на каждую пару).
    """
    # Поиск пар идёт через find_cross_source_candidates: артист + название,
    # длительность — мягкая проверка. Старый путь через find_duplicate_groups
    # искал бакетом длительности по 5 секунд и на живых данных нашёл 204
    # совпадения из ~76 тысяч локальных файлов, то есть практически ничего.
    if progress is not None:
        progress("candidates", 0, 1)
    cands = find_cross_source_candidates(db)
    feat_ids: set[str] = set()
    try:
        from app.db.models import TrackFeatures

        feat_ids = {str(r[0]) for r in db.query(TrackFeatures.track_id).all()}
    except Exception:  # noqa: BLE001 — отчёт не должен падать из-за этого
        pass

    plan: list[dict] = []
    review: list[dict] = []
    _pairs_total = max(1, len(cands["pairs"]))
    if progress is not None:
        progress("plan", 0, _pairs_total)

    def _dry_stopped() -> dict:
        # Отмена/стоп фонового «Показать план»: частичный план не отдаём.
        return {
            "dry_run": True, "stopped": True, "groups": 0, "recannonicalize": 0,
            "drop_local": 0, "same_file": 0, "tracks_to_merge": 0,
            "features_to_move": 0, "by_tier": {}, "needs_review": 0,
            "review_sample": [], "local_orphans": 0, "unmatchable": 0,
            "unmatchable_samples": [], "plan": [],
        }

    for idx, p in enumerate(cands["pairs"], 1):
        if should_stop is not None and idx % 2000 == 0 and should_stop():
            return _dry_stopped()
        if progress is not None and idx % 2000 == 0:
            progress("plan", idx, _pairs_total)
        # Мягкие и пустые уровни — в отчёт, НЕ сливаются: склейка необратима.
        if p.get("tier") not in AUTO_MERGE_TIERS or not p.get("nav_id"):
            review.append({
                "title": p.get("title"),
                "artist_name": p.get("artist_name"),
                "local_dur": p.get("duration_sec"),
                "nav_dur": p.get("nav_dur"),
                "tier": p.get("tier"),
                "reason": p.get("reason") or "уровень ниже автоматического",
            })
            continue
        local_id, nav_id = p["id"], p["nav_id"]
        plan.append({
            "key": "%s — %s" % (p.get("artist_name") or "", p.get("title") or ""),
            "title": p.get("title"),
            "artist_name": p.get("artist_name"),
            "tier": p["tier"],
            # Каноническим всегда становится трек Navidrome: только у него
            # есть номер, который понимает плеер. Если сейчас каноническим
            # числится локальная копия (старые базы, где диск сканировался
            # первым) — это тот же состав, просто с обратным выбором.
            "keep_id": nav_id,
            "drop_ids": [local_id],
            "drop_count": 1,
            "features_moving": 1 if local_id in feat_ids else 0,
            "action": "drop_local",
        })

    if should_stop is not None and should_stop():
        return _dry_stopped()
    if progress is not None:
        progress("paths", 0, 1)
    # Stable file identity is a separate, stronger signal than mutable tags.
    # It recovers local + Navidrome copies and old + new Navidrome ids after a
    # rescan even when artist/title changed. File path + server must match.
    already_dropped = {str(drop) for p in plan for drop in p["drop_ids"]}
    already_kept = {str(p["keep_id"]) for p in plan}
    for p in find_path_duplicate_groups(db):
        keep_id = str(p["keep_id"])
        if keep_id in already_dropped:
            continue
        drop_ids = [
            str(drop) for drop in p["drop_ids"]
            if str(drop) != keep_id
            and str(drop) not in already_dropped
            and str(drop) not in already_kept
        ]
        if not drop_ids:
            continue
        plan.append({
            **p,
            "drop_ids": drop_ids,
            "drop_count": len(drop_ids),
            "features_moving": sum(1 for drop in drop_ids if drop in feat_ids),
        })
        already_dropped.update(drop_ids)
        already_kept.add(keep_id)

    if dry_run:
        if progress is not None:
            progress("done", len(plan), max(1, len(plan)))
        return {
            "dry_run": True,
            "groups": len(plan),
            "recannonicalize": 0,
            "drop_local": sum(1 for p in plan if p.get("action") == "drop_local"),
            "same_file": sum(1 for p in plan if p.get("action") == "merge_same_file"),
            "tracks_to_merge": sum(p["drop_count"] for p in plan),
            "features_to_move": sum(p.get("features_moving", 0) for p in plan),
            "by_tier": {t: sum(1 for p in plan if p.get("tier") == t)
                        for t in (*AUTO_MERGE_TIERS, "same_file")},
            "needs_review": len(review),
            "review_sample": review[:50],
            "local_orphans": len(cands["local_orphans"]),
            "unmatchable": len(cands["unmatchable"]),
            "unmatchable_samples": cands["unmatchable"][:10],
            "plan": plan[:200],
            "note": ("Сливаются только exact_meta (название+артист+альбом, "
                     "длительность ±2с), norm_meta (название+артист, "
                     "длительность в мягком допуске 5с или 1%) и записи "
                     "с одинаковым путём одного файла. Остальное — в "
                     "needs_review и не трогается. Каждая песня отдельным "
                     "commit: можно остановить, состояние останется целым."),
        }

    total_tracks = sum(int(p.get("drop_count", 0) or 0) for p in plan)
    if progress is not None:
        progress("plan", 0, total_tracks)

    merged = feats = failed = groups_done = 0
    stopped = False
    for idx, p in enumerate(plan, 1):
        # Проверка отмены — раз в 20 групп, чтобы не открывать сессию БД на
        # каждую пару (65k пар = 65k лишних SELECT'ов).
        if idx % 20 == 1 and should_stop is not None and should_stop():
            stopped = True
            break
        try:
            res = merge_tracks(db, p["keep_id"], p["drop_ids"])
            if res.get("ok"):
                merged += int(res.get("merged", 0) or 0)
                feats += int(p.get("features_moving", 0) or 0)
            else:
                failed += 1
        except Exception as e:  # noqa: BLE001 — одна битая пара не валит всё
            failed += 1
            logger.warning("recannonicalize {} failed: {}", p["key"], e)
            db.rollback()
        groups_done = idx
        if progress is not None and (idx % 25 == 0 or idx == len(plan)):
            progress("merge", merged, total_tracks)
    if progress is not None and (groups_done == 0 or groups_done % 25 != 0):
        progress("merge", merged, total_tracks)
    # 0.5.17: после перелива подчищаем осиротевшие локальные artists/albums
    # (dalbum:/dartist:), иначе каталог выглядит задублированным до
    # следующего reconcile со снимком Navidrome.
    catalog_pruned = {"albums": 0, "artists": 0}
    # Чистим даже при merged == 0: повторный запуск после уже завершённого
    # перелива (или после обновления до 0.5.17) должен убрать осиротевшие
    # локальные artists/albums, оставшиеся от прошлых слияний.
    try:
        catalog_pruned = prune_orphan_local_catalog(db)
    except Exception as e:  # noqa: BLE001
        logger.warning("recannonicalize: prune local catalog failed: {}", e)
    logger.info(
        "recannonicalize: {} pairs, {} tracks merged, {} features moved, {} failed, stopped={}, catalog_pruned={}",
        len(plan), merged, feats, failed, stopped, catalog_pruned,
    )
    return {
        "dry_run": False,
        "groups": len(plan),
        "recannonicalize": 0,
        "drop_local": sum(1 for p in plan if p.get("action") == "drop_local"),
        "same_file": sum(1 for p in plan if p.get("action") == "merge_same_file"),
        "tracks_to_merge": total_tracks,
        "tracks_merged": merged,
        "features_moved": feats,
        "failed": failed,
        "groups_done": groups_done,
        "stopped": stopped,
        "needs_review": len(review),
        "unmatchable": len(cands["unmatchable"]),
        "catalog_pruned": catalog_pruned,
    }
