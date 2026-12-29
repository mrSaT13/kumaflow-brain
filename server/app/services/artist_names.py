"""Нормализация имён артистов для банов/дизлайков.

Проблема: в библиотеке артисты часто составные
(«Dark Polo Gang/GASHI/Capo Plaza», «Yxng Bane/Fredo»),
а в ArtistBan лежит то, что юзер забанил в UI — один токен
(«GASHI») или строка целиком. Точное сравнение `in` пропускает
такие треки мимо фильтра. Плюс расхождения регистра/пробелов.

Правило: забанен, если нормализованный бан совпадает с полным
именем ИЛИ с любым токеном (по разделителям / & , ; + |,
feat/ft-части отрезаем). Сравнение — lowercase + strip.
"""
from __future__ import annotations

import re

_SEP_RE = re.compile(r"\s*[/&;,+|]\s*")
_FEAT_RE = re.compile(r"\s+(feat\.?|ft\.?|featuring|with|vs\.?|versus|x)\s+.*$", re.IGNORECASE)


def norm_name(s: str | None) -> str:
    return (s or "").strip().lower()


def split_artists(artist_name: str | None) -> list[str]:
    """Токены артиста: «A/B feat. C» → [a, b, c]. Пустое → []."""
    text = norm_name(artist_name)
    if not text:
        return []
    # feat-часть — тоже артисты, режем отдельно и добавляем токенами
    m = _FEAT_RE.search(text)
    extra = m.group(0) if m else ""
    base = _FEAT_RE.sub("", text)
    parts = [p.strip() for p in _SEP_RE.split(base) if p.strip()]
    if extra:
        tail = re.sub(r"^\s*(feat\.?|ft\.?|featuring|with|vs\.?|versus|x)\s+", "", extra.strip(), flags=re.IGNORECASE)
        parts += [p.strip() for p in _SEP_RE.split(tail) if p.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def ban_token_set(bans) -> set[str]:
    """Нормализованные баны + их токены (симметрично split_artists).

    29.12: раньше баны НЕ разбивались на токены, только имя трека. Из-за этого
    старый бан составного артиста («Elvis Presley/Johnny Cash/Jerry Lee
    Lewis/Carl Perkins» из mobile) не ловил ни «Elvis Presley», ни
    «Elvis Presley/Frank Sinatra» — артист «был забанен», но попадал в волну
    и подборки. Теперь «A/B» в бане банит и A, и B (токены короче 3 букв не
    добавляем, чтобы «AC/DC» не банил случайных «AC»/«DC»).
    """
    out: set[str] = set()
    for b in bans or ():
        s = norm_name(str(b or ""))
        if not s:
            continue
        out.add(s)
        for tok in split_artists(s):
            if len(tok) >= 3:
                out.add(tok)
    return out


def is_banned(artist_name: str | None, bans: set[str] | frozenset | list[str]) -> bool:
    """True, если артист (или любой его токен) пересекается с банами/их токенами."""
    if not artist_name or not bans:
        return False
    full = norm_name(artist_name)
    normed = ban_token_set(bans)
    if not normed:
        return False
    if full in normed:
        return True
    return any(t in normed for t in split_artists(artist_name))


def is_banned_either(artist_name: str | None, artist_external_id: str | None,
                     ban_names: set[str] | frozenset | list[str],
                     ban_ids: set[str] | frozenset | list[str]) -> bool:
    """Двойной матч бана: имя (с токенами, как раньше) ИЛИ Navidrome-ID.

    Чисто аддитивно к is_banned: всё, что ловилось по имени, ловится так же;
    сверху — точные попадания по ID (десктоп шлёт пары {id, name}, у треков
    с диска ID нет — их по-прежнему крыет только имя).
    """
    if artist_external_id and ban_ids:
        try:
            if str(artist_external_id) in set(map(str, ban_ids)):
                return True
        except Exception:
            pass
    return is_banned(artist_name, ban_names)


def load_bans(db, user_id: str) -> tuple[set[str], set[str]]:
    """Баны юзера парой (имена, external_ids). Не падает никогда.

    Имена — как раньше (для is_banned с токенами), ids — для точного матча
    Navidrome-треков. Пустые значения отбрасываются с обеих сторон.
    """
    names: set[str] = set()
    ids: set[str] = set()
    try:
        from datetime import datetime

        from app.db.models import ArtistBan as _AB

        now = datetime.utcnow()
        rows = (
            db.query(_AB)
            .filter_by(user_id=user_id)
            .filter((_AB.expires_at.is_(None)) | (_AB.expires_at > now))
            .all()
        )
    except Exception:
        return names, ids
    for r in rows or []:
        try:
            n = str(getattr(r, "artist_name", "") or "")
            if n:
                names.add(n)
            i = str(getattr(r, "artist_external_id", "") or "")
            if i:
                ids.add(i)
        except Exception:
            continue
    return names, ids


_ID_LIKE_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")


def looks_like_artist_id(s: str | None) -> bool:
    """Похоже ли значение на сырой Navidrome-ID (а не на имя артиста).

    Старые версии плеера/мобилы присылали голые ID (иногда с префиксом
    «name:»), и Brain сохранял их в artist_name. Настоящее имя почти всегда
    содержит пробел/кириллицу/разделитель; ID — длинная base62-строка.
    """
    t = str(s or "").strip()
    if not t or not _ID_LIKE_RE.match(t):
        return False
    # Чисто буквенные слова вроде «SomethingSomething» именем-ID не считаем:
    # у Navidrome-ID обычно есть цифры или регистр вперемешку.
    return any(c.isdigit() for c in t) or (any(c.islower() for c in t) and any(c.isupper() for c in t))


def _artist_maps(db) -> tuple[dict[str, str], dict[str, str]]:
    """Карты библиотеки: Navidrome artist_id -> имя и имя(lower) -> artist_id.

    Для ID, встречающегося у нескольких треков с разными строками артиста
    (сольники и составные «A/B»), выбираем самое частое НЕсоставное имя
    (без / , ; &), при равенстве — более короткое. Так голый ID бана
    превращается в «Elvis Presley», а не в «Elvis Presley/Frank Sinatra».
    """
    from collections import Counter

    from app.db.models import Track as _T

    counts: dict[str, Counter] = {}
    name_to_id: dict[str, str] = {}
    try:
        q = db.query(_T.artist_external_id, _T.artist_name, _T.external_id)
        for aid, aname, ext in q.all():
            aid_s, aname_s = str(aid or "").strip(), str(aname or "").strip()
            if aid_s and aname_s:
                counts.setdefault(aid_s, Counter())[aname_s] += 1
            if aname_s and ext and not str(ext).startswith(
                    ("disk:", "demo-", "dartist:", "dalbum:")):
                k = aname_s.lower()
                if k and k not in name_to_id and aid_s:
                    name_to_id[k] = aid_s
    except Exception:
        pass
    id_to_name: dict[str, str] = {}
    for aid_s, cnt in counts.items():
        simple = [(n, c) for n, c in cnt.items() if not any(ch in n for ch in "/,&;")]
        pool = simple or list(cnt.items())
        # частота ↓, затем длина ↑, затем алфавит (детерминированно)
        pool.sort(key=lambda nc: (-nc[1], len(nc[0]), nc[0].lower()))
        if pool:
            id_to_name[aid_s] = pool[0][0]
    return id_to_name, name_to_id


def resolve_artist_name_by_id(db, artist_id: str | None) -> str:
    """Настоящее имя артиста по Navidrome-ID (по трекам библиотеки). Пусто — нет."""
    aid = str(artist_id or "").strip()
    if not aid:
        return ""
    try:
        from sqlalchemy import func

        from app.db.models import Track as _T

        rows = (
            db.query(_T.artist_name, func.count(_T.id))
            .filter(_T.artist_external_id == aid)
            .group_by(_T.artist_name)
            .all()
        )
        cands = [(str(n or "").strip(), int(c or 0)) for n, c in rows if str(n or "").strip()]
        if not cands:
            return ""
        simple = [nc for nc in cands if not any(ch in nc[0] for ch in "/,&;")]
        pool = simple or cands
        pool.sort(key=lambda nc: (-nc[1], len(nc[0]), nc[0].lower()))
        return pool[0][0]
    except Exception:
        return ""


def _repair_ban_rows(db, rows, id_to_name: dict[str, str],
                     name_to_id: dict[str, str]) -> int:
    """Починить строки банов на месте (в т.ч. имя=сырой ID). Возвращает счётчик."""
    changed = 0
    if not rows:
        return 0
    existing = {str(getattr(r, "artist_name", "") or "").strip().lower()
                for r in rows}
    # external_id всех НЕ-ID-банов: если ID-бан дублирует уже существующий
    # именной бан того же артиста, удаляем его даже без карты треков (бывает,
    # что в Brain у треков этого артиста нет artist_external_id).
    named_ext: set[str] = set()
    for r in rows:
        nm = str(getattr(r, "artist_name", "") or "").strip()
        if not nm or nm.lower().startswith("name:") or looks_like_artist_id(nm):
            continue
        ext0 = str(getattr(r, "artist_external_id", "") or "").strip()
        if ext0:
            named_ext.add(ext0)
    for r in list(rows):
        try:
            cur = str(r.artist_name or "").strip()
            if not cur:
                continue
            if cur.lower().startswith("name:") and looks_like_artist_id(cur[5:]):
                cur = cur[5:].strip()
            ext = str(getattr(r, "artist_external_id", "") or "").strip()
            low = cur.lower()
            if looks_like_artist_id(cur):
                if (ext or cur) in named_ext:
                    # Именной дубль уже есть — сырую ID-строку убираем.
                    try:
                        db.delete(r)
                        existing.discard(low)
                        changed += 1
                    except Exception:
                        pass
                    continue
            if cur in id_to_name or (looks_like_artist_id(cur) and ext and cur == ext and cur in id_to_name):
                real = id_to_name.get(cur) or ""
                if real:
                    r.artist_external_id = (ext or cur)[:128]
                    if real.strip().lower() != low:
                        real_key = real[:512]
                        if real_key.strip().lower() in existing:
                            # Уже есть бан с настоящим именем — дубль-ID удаляем.
                            try:
                                db.delete(r)
                                changed += 1
                            except Exception:
                                pass
                        else:
                            r.artist_name = real_key
                            existing.add(real_key.strip().lower())
                            changed += 1
                    continue
            if not ext and cur:
                hit = name_to_id.get(low)
                if hit:
                    r.artist_external_id = hit[:128]
                    changed += 1
            elif ext and looks_like_artist_id(cur) and cur == ext:
                # ID-имя, но в библиотеке такого артиста пока нет: оставляем
                # как есть (матч по ID работает), починится при появлении треков.
                pass
        except Exception:
            continue
    return changed


def backfill_ban_ids(db, user_id: str) -> int:
    """Дозаполнить ID и исправить баны-«сырые ID» у пользователя. Best-effort.

    Раньше старые клиенты слали голые Navidrome-ID, и Brain сохранял ID
    в artist_name (27 таких строк у одного пользователя, включая Elvis
    Presley!). backfill лишь дописывал artist_external_id, а имя оставалось
    ID — такой бан не ловил ни сольные треки по имени, ни составные
    («Elvis Presley/Frank Sinatra») по ID. Теперь имя заменяется настоящим
    именем артиста из библиотеки (или ID-дубль удаляется, если именной бан
    уже есть).

    Возвращает число исправленных строк. Не коммитит — коммитит вызывающий.
    """
    changed = 0
    try:
        from app.db.models import ArtistBan as _AB

        try:
            # Сессия sync_from_mobile — autoflush=False: без flush только что
            # добавленная строка не видна SELECT. Flush сбрасывает pending
            # INSERT, коммитит по-прежнему вызывающий.
            db.flush()
        except Exception:
            pass
        rows = db.query(_AB).filter_by(user_id=user_id).all()
        if not rows:
            return 0
        need = False
        for r in rows:
            cur = str(getattr(r, "artist_name", "") or "").strip()
            ext = str(getattr(r, "artist_external_id", "") or "").strip()
            if not ext or looks_like_artist_id(cur):
                need = True
                break
        if not need:
            return 0
        id_to_name, name_to_id = _artist_maps(db)
        changed = _repair_ban_rows(db, rows, id_to_name, name_to_id)
        if changed:
            try:
                db.flush()
            except Exception:
                pass
    except Exception:
        pass
    return changed


def repair_all_id_named_bans(db) -> int:
    """Одноразовая починка банов-«сырых ID» у ВСЕХ пользователей (старт Brain).

    Один проход по трекам на всех, затем правка строк artist_bans. Коммитит.
    """
    try:
        from app.db.models import ArtistBan as _AB

        rows = db.query(_AB).all()
        if not rows:
            return 0
        def _cand(r) -> bool:
            nm = str(getattr(r, "artist_name", "") or "").strip()
            if looks_like_artist_id(nm):
                return True
            return nm.lower().startswith("name:") and looks_like_artist_id(nm[5:])

        candidates = [r for r in rows if _cand(r)]
        if not candidates:
            return 0
        id_to_name, name_to_id = _artist_maps(db)
        user_ids = {str(r.user_id) for r in candidates}
        # Берём ВСЕ баны затронутых пользователей, чтобы видеть именные дубли.
        all_rows = db.query(_AB).filter(_AB.user_id.in_(user_ids)).all()
        total = _repair_ban_rows(db, all_rows, id_to_name, name_to_id)
        if total:
            db.commit()
        return total
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return 0
