"""0.5.17: zero-shot CLAP-теги треков — «слух» без нового аудио-анализа.

Идея: у трека уже есть 512-мерный аудио-эмбеддинг (`track_embeddings`,
model='clap_audio'). Берём заранее посчитанные текстовые эмбеддинги
~100 промптов (жанр, настроение, инструменты, вокал, энергия, эпоха) и
скалярным произведением получаем оценку каждого тега. Ноль декодирования
аудио, ноль новых тяжёлых моделей: 88k треков размечаются матмулом за
секунды.

Где используются теги:
  * чипы «почему» на треках/якоре в вебе (жанр, настроение, инструменты);
  * запасной пул для радио по якорю, когда матрицы CLAP ещё нет в RAM
    (tag_similar по пересечению тегов);
  * zero-shot пул для mood/activity/decade радио (в паре с recall.text_knn).

Флаг `clap_tags` (AppSetting) по умолчанию включён: без собранных тегов
сервис просто ничего не отдаёт. Тяжёлая часть (backfill) запускается вручную
из веб-панели «Тяжёлые функции» или CLI `python -m app.backfill_clap_tags`.
Любая ошибка → пустые значения, волна работает как раньше.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import datetime
from typing import Any

from app.core.logging import get_logger

logger = get_logger("clap_tags")

MODEL = "clap_audio"
_FLAGS_KEY = "clap_tags"
_FLAGS_TTL_SEC = 30.0
_flags_cache: dict = {"at": 0.0, "val": None}

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "min_score": 0.10,     # порог косинуса для тега
    "max_per_cat": 2,      # не больше N тегов одной категории
    "max_tags": 10,        # всего тегов на трек
    "index_ttl_sec": 1800,  # TTL tag-индекса в RAM
}

# ---------------------------------------------------------------------------
# Таксономия промптов: (key, категория, русская подпись, английский промпт)
# Промпты короткие и «музыкальные» — CLAP обучен на таких описаниях.
# ---------------------------------------------------------------------------

TAGS: list[tuple[str, str, str, str]] = [
    # ---- жанры -----------------------------------------------------------
    ("genre:rock", "genre", "рок", "rock music with electric guitars and drums"),
    ("genre:pop", "genre", "поп", "pop music catchy melody vocals"),
    ("genre:hiphop", "genre", "хип-хоп", "hip-hop rap music with beats and rhymes"),
    ("genre:electronic", "genre", "электроника", "electronic music synthesizers beats"),
    ("genre:dance", "genre", "танцевальная", "dance music four on the floor beat"),
    ("genre:jazz", "genre", "джаз", "jazz music saxophone piano improvisation"),
    ("genre:classical", "genre", "классика", "classical orchestral symphony music"),
    ("genre:metal", "genre", "метал", "heavy metal music distorted guitars and drums"),
    ("genre:punk", "genre", "панк", "punk rock fast loud energetic guitars"),
    ("genre:folk", "genre", "фолк", "folk music acoustic guitar traditional"),
    ("genre:country", "genre", "кантри", "country music acoustic guitar and vocals"),
    ("genre:blues", "genre", "блюз", "blues music guitar slow groove"),
    ("genre:reggae", "genre", "регги", "reggae music offbeat rhythm and bass"),
    ("genre:funk", "genre", "фанк", "funk music groovy bass and brass"),
    ("genre:soul", "genre", "соул", "soul music emotional vocals and rhythm section"),
    ("genre:rnb", "genre", "R&B", "rhythm and blues r&b smooth vocals"),
    ("genre:indie", "genre", "инди", "indie music alternative guitar band"),
    ("genre:alternative", "genre", "альтернатива", "alternative rock music guitars"),
    ("genre:disco", "genre", "диско", "disco music dance strings and groove"),
    ("genre:house", "genre", "хаус", "house music electronic dance groove"),
    ("genre:techno", "genre", "техно", "techno music repetitive electronic beats"),
    ("genre:trance", "genre", "транс", "trance music uplifting electronic melodies"),
    ("genre:ambient", "genre", "эмбиент", "ambient music calm atmospheric soundscapes"),
    ("genre:soundtrack", "genre", "саундтрек", "film score cinematic soundtrack music"),
    ("genre:chanson", "genre", "шансон", "russian chanson music acoustic guitar vocals"),
    ("genre:lofi", "genre", "лоу-фай", "lofi hip hop chill beats relaxed"),
    ("genre:synthwave", "genre", "синтвейв", "synthwave retro 80s synthesizers"),
    ("genre:latin", "genre", "латина", "latin music percussion and dance rhythm"),
    ("genre:afro", "genre", "афро", "afrobeat music drums and percussion groove"),
    ("genre:gospel", "genre", "госпел", "gospel music choir and piano uplifting"),
    # ---- настроения ------------------------------------------------------
    ("mood:happy", "mood", "радостное", "happy joyful cheerful upbeat music"),
    ("mood:sad", "mood", "грустное", "sad emotional melancholic music"),
    ("mood:calm", "mood", "спокойное", "calm relaxing peaceful quiet music"),
    ("mood:aggressive", "mood", "агрессивное", "aggressive angry intense heavy music"),
    ("mood:energetic", "mood", "энергичное", "energetic driving powerful music"),
    ("mood:romantic", "mood", "романтичное", "romantic love tender ballad music"),
    ("mood:dark", "mood", "мрачное", "dark moody atmospheric mysterious music"),
    ("mood:dreamy", "mood", "мечтательное", "dreamy ethereal floating music"),
    ("mood:uplifting", "mood", "вдохновляющее", "uplifting inspiring hopeful music"),
    ("mood:epic", "mood", "эпичное", "epic cinematic dramatic powerful music"),
    ("mood:scary", "mood", "тревожное", "scary horror tense suspenseful music"),
    ("mood:funny", "mood", "весёлое", "funny playful comedic quirky music"),
    ("mood:relaxing", "mood", "расслабляющее", "soft relaxing chill calm background music"),
    ("mood:tense", "mood", "напряжённое", "tense nervous urgent suspense music"),
    ("mood:nostalgic", "mood", "ностальгическое", "nostalgic wistful retro memories music"),
    ("mood:hopeful", "mood", "с надеждой", "hopeful optimistic warm music"),
    ("mood:lonely", "mood", "одинокое", "lonely solitary introspective music"),
    ("mood:confident", "mood", "уверенное", "confident bold swagger music"),
    ("mood:peaceful", "mood", "умиротворённое", "peaceful serene gentle acoustic music"),
    ("mood:angry", "mood", "злое", "angry furious raging music"),
    ("mood:sensual", "mood", "чувственное", "sensual smooth seductive music"),
    ("mood:mysterious", "mood", "загадочное", "mysterious enigmatic atmospheric music"),
    ("mood:motivating", "mood", "мотивирующее", "motivating uplifting workout anthem music"),
    # ---- инструменты -----------------------------------------------------
    ("instrument:guitar", "instrument", "гитара", "acoustic guitar strumming music"),
    ("instrument:electric_guitar", "instrument", "электрогитара", "electric guitar riffs and solos"),
    ("instrument:piano", "instrument", "пианино", "solo piano keys music"),
    ("instrument:synth", "instrument", "синтезатор", "synthesizer melodies electronic keys"),
    ("instrument:drums", "instrument", "ударные", "prominent drums and percussion beat"),
    ("instrument:bass", "instrument", "бас", "prominent bass guitar groove"),
    ("instrument:violin", "instrument", "скрипка", "violin strings melody music"),
    ("instrument:saxophone", "instrument", "саксофон", "saxophone jazz solo music"),
    ("instrument:trumpet", "instrument", "труба", "trumpet brass melody music"),
    ("instrument:flute", "instrument", "флейта", "flute woodwind melody music"),
    ("instrument:organ", "instrument", "орган", "church organ pipe music"),
    ("instrument:strings", "instrument", "струнные", "string section orchestral music"),
    ("instrument:orchestra", "instrument", "оркестр", "full orchestra symphonic music"),
    ("instrument:harmonica", "instrument", "гармоника", "harmonica blues melody music"),
    ("instrument:banjo", "instrument", "банджо", "banjo folk music"),
    ("instrument:ukulele", "instrument", "укулеле", "ukulele light cheerful music"),
    ("instrument:choir", "instrument", "хор", "choir voices singing together"),
    ("instrument:accordion", "instrument", "аккордеон", "accordion folk music melody"),
    ("instrument:percussion", "instrument", "перкуссия", "hand percussion drums rhythm"),
    # ---- вокал -----------------------------------------------------------
    ("vocal:male", "vocal", "мужской вокал", "male singer voice with music"),
    ("vocal:female", "vocal", "женский вокал", "female singer voice with music"),
    ("vocal:instrumental", "vocal", "без вокала", "instrumental music without singing"),
    ("vocal:choir", "vocal", "хор", "choir singing vocals"),
    ("vocal:rap", "vocal", "рэп", "rapping male vocals over beats"),
    ("vocal:scream", "vocal", "крик/скрим", "screaming harsh vocals metal"),
    ("vocal:whisper", "vocal", "шёпот", "whispering soft intimate vocals"),
    ("vocal:duet", "vocal", "дуэт", "duet male and female voices singing"),
    # ---- энергия / темп ---------------------------------------------------
    ("energy:high", "energy", "высокая энергия", "high energy loud powerful fast music"),
    ("energy:low", "energy", "низкая энергия", "low energy quiet gentle slow music"),
    ("energy:fast", "energy", "быстрый темп", "fast tempo quick rhythm music"),
    ("energy:slow", "energy", "медленный темп", "slow tempo ballad music"),
    ("energy:danceable", "energy", "танцевальное", "danceable groovy rhythm music"),
    ("energy:heavy", "energy", "тяжёлое", "heavy distorted loud intense music"),
    ("energy:soft", "energy", "мягкое", "soft delicate mellow music"),
    ("energy:loud", "energy", "громкое", "loud explosive dynamic music"),
    ("energy:quiet", "energy", "тихое", "quiet subtle sparse music"),
    # ---- эпоха -----------------------------------------------------------
    ("era:1960s", "era", "1960-е", "music from the 1960s classic oldies"),
    ("era:1970s", "era", "1970-е", "music from the 1970s disco and rock"),
    ("era:1980s", "era", "1980-е", "music from the 1980s retro synths"),
    ("era:1990s", "era", "1990-е", "music from the 1990s"),
    ("era:2000s", "era", "2000-е", "music from the 2000s"),
    ("era:2010s", "era", "2010-е", "music from the 2010s"),
    ("era:2020s", "era", "2020-е", "music from the 2020s modern"),
    # ---- дополнительные жанры / настроения / инструменты (0.5.17) --------
    ("genre:psychedelic", "genre", "психоделика", "psychedelic rock music spacey effects"),
    ("genre:bluegrass", "genre", "блюграсс", "bluegrass banjo fiddle acoustic music"),
    ("genre:edm", "genre", "EDM", "edm electronic dance festival music drop"),
    ("genre:dnb", "genre", "драм-н-бейс", "drum and bass fast breakbeats bass music"),
    ("genre:shoegaze", "genre", "шугейз", "shoegaze wall of distorted guitars dreamy vocals"),
    ("genre:triphop", "genre", "трип-хоп", "trip hop downtempo dark beats"),
    ("genre:ska", "genre", "ска", "ska music brass upbeat offbeat"),
    ("mood:chill", "mood", "чилловое", "chill laid back relaxing groove music"),
    ("mood:focused", "mood", "собранное", "focused concentrated steady instrumental music"),
    ("mood:sleepy", "mood", "сонное", "sleepy drowsy slow soft music"),
    ("instrument:cello", "instrument", "виолончель", "cello solo deep strings music"),
    ("instrument:clarinet", "instrument", "кларнет", "clarinet woodwind melody music"),
    ("instrument:harp", "instrument", "арфа", "harp gentle plucked strings music"),
    ("instrument:acoustic", "instrument", "акустика", "acoustic unplugged music with acoustic guitar and soft vocals"),
]

KEYS: list[str] = [t[0] for t in TAGS]
CATS: list[str] = [t[1] for t in TAGS]
LABELS: list[str] = [t[2] for t in TAGS]
PROMPTS: list[str] = [t[3] for t in TAGS]
KEY_INDEX: dict[str, int] = {k: i for i, k in enumerate(KEYS)}
CATEGORY_LABELS: dict[str, str] = {
    "genre": "жанр", "mood": "настроение", "instrument": "инструменты",
    "vocal": "вокал", "energy": "энергия", "era": "эпоха",
}


# ---------------------------------------------------------------------------
# Флаги (AppSetting + TTL-кэш, как recall/automation)
# ---------------------------------------------------------------------------

def get_flags(db=None) -> dict:
    now = time.monotonic()
    if _flags_cache["val"] is not None and now - _flags_cache["at"] < _FLAGS_TTL_SEC:
        return _flags_cache["val"]
    val = dict(DEFAULTS)
    try:
        from app.db.models import AppSetting

        row = None
        if db is not None:
            row = db.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
        else:
            from app.db.database import session_scope

            with session_scope() as s:
                row = s.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
        if row is not None and isinstance(row.value, dict):
            for k in DEFAULTS:
                if k in row.value:
                    val[k] = row.value[k]
    except Exception:
        pass
    try:
        val["enabled"] = bool(val.get("enabled"))
        val["min_score"] = min(max(float(val.get("min_score") or 0.10), 0.0), 0.9)
        val["max_per_cat"] = min(max(int(val.get("max_per_cat") or 2), 1), 10)
        val["max_tags"] = min(max(int(val.get("max_tags") or 10), 1), 40)
        val["index_ttl_sec"] = min(max(int(val.get("index_ttl_sec") or 1800), 60), 86400)
    except Exception:
        pass
    _flags_cache["at"] = now
    _flags_cache["val"] = val
    return val


def enabled(db=None) -> bool:
    try:
        return bool(get_flags(db).get("enabled"))
    except Exception:
        return False


def set_flags(db, patch: dict) -> dict:
    from app.db.models import AppSetting

    cur = dict(DEFAULTS)
    row = db.query(AppSetting).filter(AppSetting.key == _FLAGS_KEY).first()
    if row is not None and isinstance(row.value, dict):
        cur.update({k: v for k, v in row.value.items() if k in DEFAULTS})
    for k, v in (patch or {}).items():
        if k in DEFAULTS:
            cur[k] = v
    if row is None:
        db.add(AppSetting(key=_FLAGS_KEY, value=cur))
    else:
        row.value = cur
    db.commit()
    _flags_cache["val"] = None
    return cur


# ---------------------------------------------------------------------------
# Матрица промптов (текстовые эмбеддинги CLAP) — считается один раз на процесс
# ---------------------------------------------------------------------------

_OWN_TABLE = True  # для тестов: подменять матрицу промптов без ONNX
_P: dict = {"matrix": None, "at": 0.0, "err": "", "building": False}
_P_LOCK = threading.Lock()


def _np():
    try:
        import numpy as np  # type: ignore
        return np
    except Exception:
        return None


def _norm_rows(arr):
    np = _np()
    if np is None:
        return arr
    arr = np.asarray(arr, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[None, :]
    n = np.linalg.norm(arr, axis=1, keepdims=True)
    n = np.where(n > 0, n, 1.0)
    return arr / n


def _build_prompt_matrix() -> Any:
    """Текстовые эмбеддинги всех промптов → (P, 512) float32 (нормированные).

    Только НАСТОЯЩИЙ CLAP-текст (ONNX + токенизатор): хеш-фолбэк get_text_embedding
    не несёт семантики, и теги по нему были бы случайными. Нет модели → None.
    """
    np = _np()
    if np is None:
        return None
    try:
        from app.services import clap as _clap

        if not _clap.text_semantic_available():
            return None
        vecs = []
        for prompt in PROMPTS:
            v = _clap.get_text_embedding(prompt, dim=512)
            if not v:
                return None
            vecs.append([float(x) for x in v])
        M = np.asarray(vecs, dtype=np.float32)
        if M.ndim != 2 or M.shape[0] != len(PROMPTS):
            return None
        return _norm_rows(M)
    except Exception as e:  # noqa: BLE001
        logger.warning("clap_tags: prompt matrix failed: {}", e)
        return None


def get_prompt_matrix(*, build: bool = False):
    """(P, D) матрица промптов из памяти; build=True — посчитать синхронно."""
    with _P_LOCK:
        if _P["matrix"] is not None:
            return _P["matrix"]
        if not build or _P["building"]:
            return None
        _P["building"] = True
    try:
        M = _build_prompt_matrix()
        with _P_LOCK:
            if M is not None:
                _P["matrix"] = M
                _P["at"] = time.monotonic()
                _P["err"] = ""
            else:
                _P["err"] = "CLAP text (ONNX+токенизатор) недоступен"
        return M
    finally:
        with _P_LOCK:
            _P["building"] = False


def set_prompt_matrix(matrix) -> None:
    """Тестовый/диагностический хук: подменить матрицу промптов."""
    with _P_LOCK:
        _P["matrix"] = None if matrix is None else _norm_rows(matrix)
        _P["at"] = time.monotonic()


# ---------------------------------------------------------------------------
# Скоринг векторов → теги
# ---------------------------------------------------------------------------

def score_vectors(vectors, matrix=None, flags: dict | None = None) -> list[list[list]]:
    """(N, D) аудио-векторы → N списков компактных тегов [[key, cat, label, score], ...]."""
    np = _np()
    if np is None:
        return []
    M = matrix if matrix is not None else get_prompt_matrix()
    if M is None:
        return []
    try:
        V = _norm_rows(vectors)
        if V.ndim != 2 or V.shape[1] != M.shape[1]:
            return []
        sims = V @ M.T  # (N, P)
    except Exception:
        return []
    fl = dict(DEFAULTS)
    if flags:
        fl.update({k: flags[k] for k in DEFAULTS if k in flags})
    min_score = float(fl.get("min_score") or 0.10)
    max_per_cat = int(fl.get("max_per_cat") or 2)
    max_tags = int(fl.get("max_tags") or 10)
    out: list[list[list]] = []
    for row in sims:
        order = np.argsort(-row)
        picked: list[list] = []
        per_cat: dict[str, int] = defaultdict(int)
        for idx in order:
            s = float(row[int(idx)])
            if s < min_score:
                break
            cat = CATS[int(idx)]
            if per_cat[cat] >= max_per_cat:
                continue
            per_cat[cat] += 1
            picked.append([KEYS[int(idx)], cat, LABELS[int(idx)], round(s, 3)])
            if len(picked) >= max_tags:
                break
        out.append(picked)
    return out


# ---------------------------------------------------------------------------
# Backfill: TrackEmbedding(clap_audio) → TrackTag
# ---------------------------------------------------------------------------

_BF: dict = {"running": False, "started_at": 0.0, "last": None, "error": ""}
_BF_LOCK = threading.Lock()


def backfill(db, *, limit: int = 0, batch: int = 1000, force: bool = False,
             matrix=None) -> dict:
    """Разметить треки, у которых есть clap_audio-эмбеддинг, но ещё нет тегов.

    Идёт keyset-пагинацией по track_id: память O(batch), никаких OFFSET.
    Ошибка на конкретном треке/батче не валит остальные. Возвращает сводку.
    """
    t0 = time.monotonic()
    np = _np()
    if np is None:
        return {"ok": False, "error": "numpy недоступен", "processed": 0, "created": 0}
    M = matrix if matrix is not None else get_prompt_matrix(build=True)
    if M is None:
        return {"ok": False, "processed": 0, "created": 0,
                "error": _P.get("err") or "CLAP text недоступен (нужен ONNX + токенизатор)"}
    from app.db.models import TrackEmbedding, TrackTag

    fl = get_flags(db)
    keyset = ""
    seen = 0
    processed = 0
    created = 0
    skipped_existing = 0
    batch = max(50, min(int(batch or 1000), 5000))
    limit = max(0, int(limit or 0))
    error = ""
    try:
        while True:
            # keyset-пагинация: на Postgres track_id — нативный UUID, и
            # сравнение с пустой строкой ('') падает с invalid input syntax
            # for type uuid. Первый батч идёт без фильтра, дальше keyset —
            # уже настоящий UUID из последней строки предыдущего батча.
            q = db.query(TrackEmbedding.track_id, TrackEmbedding.vector,
                         TrackEmbedding.dim).filter(
                TrackEmbedding.model == MODEL)
            if keyset:
                q = q.filter(TrackEmbedding.track_id > keyset)
            rows = q.order_by(TrackEmbedding.track_id.asc()).limit(batch).all()
            if not rows:
                break
            keyset = str(rows[-1][0])
            ids: list[str] = []
            vecs = []
            for tid, blob, dim in rows:
                try:
                    v = np.frombuffer(blob, dtype=np.float32).astype(np.float32)
                    if v.shape[0] != M.shape[1] or not np.all(np.isfinite(v)):
                        continue
                    nv = float(np.linalg.norm(v))
                    if nv <= 0:
                        continue
                    ids.append(str(tid))
                    vecs.append(v / nv)
                except Exception:
                    continue
            seen += len(ids)
            if not ids:
                continue
            existing: set[str] = set()
            if not force:
                for i in range(0, len(ids), 500):
                    existing.update(
                        str(r[0]) for r in db.query(TrackTag.track_id).filter(
                            TrackTag.model == MODEL,
                            TrackTag.track_id.in_(ids[i:i + 500])).all())
            skipped_existing += len(ids) - sum(1 for tid in ids if tid not in existing)
            by_id = {tid: v for tid, v in zip(ids, vecs)}
            todo = [tid for tid in ids if tid not in existing]
            if limit:
                todo = todo[:max(0, limit - created)]
            if todo:
                tag_lists = score_vectors(np.vstack([by_id[t] for t in todo]),
                                          matrix=M, flags=fl)
                for tid, tags in zip(todo, tag_lists):
                    row = db.get(TrackTag, (tid, MODEL))
                    if row is None:
                        db.add(TrackTag(track_id=tid, model=MODEL, tags=tags))
                    else:
                        row.tags = tags
                        row.created_at = datetime.utcnow()
                    created += 1
                    processed += 1
                db.commit()
                logger.info("clap_tags backfill: +{} (всего {})", len(todo), created)
            if limit and created >= limit:
                break
        try:
            invalidate()
            if created:
                _TAGS_EXIST["at"] = time.monotonic()
                _TAGS_EXIST["val"] = True
                _refresh_index_bg()
        except Exception:
            pass
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"[:300]
        logger.warning("clap_tags backfill error: {}", error)
        try:
            db.rollback()
        except Exception:
            pass
    res = {"ok": not error, "processed": processed, "created": created,
           "skipped_existing": skipped_existing,
           "ms": int((time.monotonic() - t0) * 1000)}
    if error:
        res["error"] = error
    return res


def run_backfill_bg(*, limit: int = 0, force: bool = False) -> bool:
    """Запустить backfill в фоне. True — стартовали, False — уже идёт."""
    with _BF_LOCK:
        if _BF["running"]:
            return False
        _BF["running"] = True
        _BF["started_at"] = time.time()
        _BF["error"] = ""

    def _run():
        try:
            from app.db.database import session_scope

            with session_scope() as db:
                res = backfill(db, limit=limit, force=force)
            with _BF_LOCK:
                _BF["last"] = res
                _BF["error"] = str(res.get("error") or "")
        except Exception as e:  # noqa: BLE001
            with _BF_LOCK:
                _BF["error"] = f"{type(e).__name__}: {e}"[:300]
        finally:
            with _BF_LOCK:
                _BF["running"] = False

    threading.Thread(target=_run, daemon=True, name="clap-tags-backfill").start()
    return True


# ---------------------------------------------------------------------------
# Чтение тегов треков
# ---------------------------------------------------------------------------

def _as_dicts(tags: Any) -> list[dict]:
    out: list[dict] = []
    for t in (tags or []):
        try:
            if isinstance(t, dict):
                out.append({"key": str(t.get("k") or t.get("key") or ""),
                            "cat": str(t.get("c") or t.get("cat") or ""),
                            "label": str(t.get("l") or t.get("label") or ""),
                            "score": float(t.get("s") or t.get("score") or 0.0)})
            elif isinstance(t, (list, tuple)) and len(t) >= 4:
                out.append({"key": str(t[0]), "cat": str(t[1]),
                            "label": str(t[2]), "score": float(t[3])})
        except Exception:
            continue
    return out


def tags_for(db, track_ids: list[str], limit: int = 6) -> dict[str, list[dict]]:
    """{track_id: [{key, cat, label, score}]} — только для запрошенных id."""
    if not track_ids:
        return {}
    try:
        from app.db.models import TrackTag

        ids = list(dict.fromkeys(str(t) for t in track_ids if t))
        out: dict[str, list[dict]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = db.query(TrackTag.track_id, TrackTag.tags).filter(
                TrackTag.model == MODEL, TrackTag.track_id.in_(chunk)).all()
            for tid, tags in rows:
                out[str(tid)] = _as_dicts(tags)[:max(1, int(limit))]
        return out
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Tag-индекс в RAM: (N, K) матрица оценок тегов для быстрого tag_similar
# ---------------------------------------------------------------------------

_TI: dict = {"ids": None, "matrix": None, "row_of": None, "at": 0.0,
             "loading": False, "rows": 0}
_TI_LOCK = threading.Lock()


def _load_index_sync(model: str = MODEL):
    np = _np()
    if np is None:
        return None
    from app.db.database import session_scope
    from app.db.models import TrackTag

    K = len(KEYS)
    with session_scope() as db:
        rows = db.query(TrackTag.track_id, TrackTag.tags).filter(
            TrackTag.model == model).all()
    ids: list[str] = []
    vecs = []
    for tid, tags in rows:
        v = np.zeros(K, dtype=np.float32)
        any_ = False
        for d in _as_dicts(tags):
            idx = KEY_INDEX.get(d["key"])
            if idx is not None and d["score"] > 0:
                v[idx] = float(d["score"])
                any_ = True
        if not any_:
            continue
        n = float(np.linalg.norm(v))
        if n <= 0:
            continue
        ids.append(str(tid))
        vecs.append(v / n)
    if not vecs:
        return None
    return ids, np.ascontiguousarray(np.vstack(vecs), dtype=np.float32)


def _refresh_index_bg(model: str = MODEL):
    def _run():
        try:
            res = _load_index_sync(model)
            with _TI_LOCK:
                if res is not None:
                    _TI["ids"], _TI["matrix"], _TI["row_of"] = res[0], res[1], {
                        t: i for i, t in enumerate(res[0])}
                    _TI["rows"] = len(res[0])
                _TI["at"] = time.monotonic()
        except Exception:
            with _TI_LOCK:
                _TI["at"] = time.monotonic()
        finally:
            with _TI_LOCK:
                _TI["loading"] = False
    threading.Thread(target=_run, daemon=True, name="clap-tags-index").start()


def get_index(db=None):
    """(ids, matrix, row_of) или None (ещё грузится/нет тегов). Не блокирует."""
    np = _np()
    if np is None:
        return None
    ttl = float(get_flags(db).get("index_ttl_sec") or 1800)
    now = time.monotonic()
    with _TI_LOCK:
        if _TI["matrix"] is not None and now - _TI["at"] < ttl:
            return _TI["ids"], _TI["matrix"], _TI["row_of"]
        if _TI["loading"]:
            return ((_TI["ids"], _TI["matrix"], _TI["row_of"])
                    if _TI["matrix"] is not None else None)
        _TI["loading"] = True
        stale = ((_TI["ids"], _TI["matrix"], _TI["row_of"])
                 if _TI["matrix"] is not None else None)
    _refresh_index_bg()
    return stale


def tag_similar(db, query_tags: dict[str, float] | list[str], k: int = 120,
                exclude: set[str] | None = None) -> list[tuple[str, float]]:
    """Треки с похожим набором CLAP-тегов. query_tags — {key: weight} или [key].

    Возвращает [(track_id, sim)] по убыванию (sim — косинус по вектору тегов,
    0..1), без exclude. Нет индекса (ещё грузится) → [] — вызывающий откатится
    на векторный/жанровый пул.
    """
    np = _np()
    if np is None or not query_tags:
        return []
    got = get_index(db)
    if got is None:
        return []
    ids, M, row_of = got
    q = np.zeros(len(KEYS), dtype=np.float32)
    if isinstance(query_tags, dict):
        items = query_tags.items()
    else:
        items = ((t, 1.0) for t in query_tags)
    for key, w in items:
        idx = KEY_INDEX.get(str(key))
        if idx is not None:
            try:
                q[idx] = max(0.0, float(w))
            except (TypeError, ValueError):
                q[idx] = 1.0
    nq = float(np.linalg.norm(q))
    if nq <= 0:
        return []
    q = q / nq
    sims = M @ q
    ex = {str(x) for x in (exclude or set())}
    k = max(1, min(int(k or 120), 2000))
    kk = min(k + len([1 for x in ex if x in row_of]), sims.shape[0])
    if kk <= 0:
        return []
    top = np.argpartition(-sims, min(kk - 1, sims.shape[0] - 1))[:kk]
    top = sorted((int(i) for i in top), key=lambda i: float(sims[i]), reverse=True)
    out: list[tuple[str, float]] = []
    for i in top:
        if float(sims[i]) <= 0.05:
            break
        tid = ids[i]
        if tid in ex:
            continue
        out.append((tid, float(sims[i])))
        if len(out) >= k:
            break
    return out


def invalidate() -> None:
    """Сбросить tag-индекс (после backfill/перескана)."""
    with _TI_LOCK:
        _TI["at"] = 0.0
    _flags_cache["val"] = None
    _TAGS_EXIST["at"] = 0.0
    _TAGS_EXIST["val"] = None


def status(db=None) -> dict:
    """Состояние для веб-панели «Тяжёлые функции»: без тяжёлых сканов."""
    out: dict[str, Any] = {
        "flags": get_flags(db),
        "model": MODEL,
        "prompt_count": len(TAGS),
        "categories": {k: sum(1 for c in CATS if c == k)
                       for k in CATEGORY_LABELS},
        "prompt_ready": _P["matrix"] is not None,
        "prompt_error": _P.get("err") or "",
        "embeddings": 0, "tagged": 0, "coverage_pct": 0.0,
        "avg_tags": 0.0,
        "running": bool(_BF["running"]),
        "last": _BF.get("last"),
        "error": _BF.get("error") or "",
        "index_rows": int(_TI.get("rows") or 0),
    }
    try:
        from sqlalchemy import func as _func

        from app.db.models import TrackEmbedding, TrackTag

        if db is None:
            from app.db.database import session_scope

            with session_scope() as s:
                return status(s)
        emb = int(db.query(_func.count()).select_from(TrackEmbedding).filter(
            TrackEmbedding.model == MODEL).scalar() or 0)
        tagged = int(db.query(_func.count()).select_from(TrackTag).filter(
            TrackTag.model == MODEL).scalar() or 0)
        out["embeddings"] = emb
        out["tagged"] = tagged
        out["coverage_pct"] = round(100.0 * tagged / emb, 1) if emb else 0.0
        if tagged:
            rows = db.query(TrackTag.tags).filter(
                TrackTag.model == MODEL).limit(400).all()
            lens = [len(r[0] or []) for r in rows]
            if lens:
                out["avg_tags"] = round(sum(lens) / len(lens), 1)
    except Exception as e:  # noqa: BLE001
        out["error"] = out.get("error") or str(e)[:200]
    return out


# ---------------------------------------------------------------------------
# Текстовые запросы для радио по якорю (mood / activity / decade)
# ---------------------------------------------------------------------------

MOOD_PROMPTS: dict[str, str] = {
    # «Спокойное» — это не только эмбиент: намеренно тянем акустику/фолк
    # (гитара, мягкий вокал), чтобы запрос включал акустические треки.
    "calm": "calm relaxing peaceful quiet acoustic music with soft vocals and acoustic guitar",
    "energetic": "energetic driving powerful upbeat music",
    "aggressive": "aggressive angry intense heavy music",
    "happy": "happy joyful cheerful upbeat music",
    "sad": "sad emotional melancholic music",
    "romantic": "romantic love tender ballad music",
    "dark": "dark moody atmospheric mysterious music",
    "epic": "epic cinematic dramatic powerful music",
    "party": "party dance energetic fun music",
    "dreamy": "dreamy ethereal floating music",
    "warm": "warm cozy nostalgic music",
    "nostalgic": "nostalgic wistful retro memories music",
    "relaxed": "relaxed soft chill gentle music",
    "uplifting": "uplifting inspiring hopeful music",
    "tense": "tense nervous urgent suspense music",
    # Все пилюли настроения из /api/wave/options (0.5.17): без «дыр» в
    # семантическом пуле — иначе часть режимов осталась бы на старом фильтре.
    "chill": "chill laid back relaxing groove music with soft beats",
    "melancholic": "sad emotional melancholic music",
    "dance": "dance music energetic club four on the floor beat",
}

ACTIVITY_PROMPTS: dict[str, str] = {
    "work": "calm background music for focused work",
    "study": "focused instrumental music for deep study",
    "workout": "energetic workout gym training music",
    "sport": "energetic workout gym training music",
    "rest": "relaxing meditation ambient calm music",
    "sleep": "quiet slow sleep ambient music",
    "walk": "pleasant upbeat walking music",
    "commute": "driving road trip music",
    "party": "party dance energetic fun music",
}



# ---------------------------------------------------------------------------
# Единый anchor-движок: соседи якоря по CLAP kNN / тегам / тексту
# ---------------------------------------------------------------------------

_TAGS_EXIST: dict = {"at": 0.0, "val": None}


def has_tags(db=None) -> bool:
    """Есть ли в БД вообще размеченные треки (кэш 60с; без тяжёлого count)."""
    now = time.monotonic()
    if _TAGS_EXIST["val"] is not None and now - _TAGS_EXIST["at"] < 60.0:
        return bool(_TAGS_EXIST["val"])
    val = False
    try:
        from app.db.models import TrackTag
        if db is not None:
            val = db.query(TrackTag.track_id).filter(
                TrackTag.model == MODEL).first() is not None
        else:
            from app.db.database import session_scope
            with session_scope() as s_:
                val = s_.query(TrackTag.track_id).filter(
                    TrackTag.model == MODEL).first() is not None
    except Exception:
        val = False
    _TAGS_EXIST["at"] = now
    _TAGS_EXIST["val"] = bool(val)
    return bool(val)


_ACTIVITY_TAGS: dict[str, list[str]] = {
    "work": ["mood:calm", "energy:soft", "vocal:instrumental"],
    "study": ["mood:calm", "energy:soft", "vocal:instrumental", "genre:lofi"],
    "workout": ["energy:high", "energy:fast", "mood:energetic"],
    "sport": ["energy:high", "energy:fast", "mood:energetic"],
    "rest": ["mood:calm", "energy:soft", "mood:peaceful"],
    "sleep": ["mood:calm", "energy:quiet", "energy:slow", "energy:soft"],
    "walk": ["mood:uplifting", "energy:danceable", "mood:happy"],
    "commute": ["energy:danceable", "mood:energetic", "genre:pop"],
    "party": ["mood:energetic", "energy:danceable", "genre:dance"],
}


# Расширение тег-запроса настроения: «спокойное» должно находить не только
# эмбиент, но и акустику/фолк/мягкий вокал — сходство по тегам тогда тянет
# акустические треки даже без CLAP-текстовой модели.
_MOOD_TAG_EXPAND: dict[str, list[str]] = {
    "calm": ["mood:calm", "mood:relaxing", "mood:peaceful", "energy:soft",
             "energy:quiet", "instrument:acoustic", "instrument:guitar"],
    "relaxed": ["mood:relaxing", "mood:calm", "energy:soft",
                "instrument:acoustic"],
    "warm": ["mood:calm", "mood:relaxing", "instrument:acoustic",
             "mood:romantic"],
    "dreamy": ["mood:dreamy", "mood:calm", "energy:soft"],
    "energetic": ["mood:energetic", "energy:high", "energy:fast",
                  "energy:danceable"],
    "happy": ["mood:happy", "mood:uplifting", "energy:high", "mood:funny"],
    "chill": ["mood:chill", "mood:relaxing", "mood:calm", "energy:soft"],
    "sad": ["mood:sad", "mood:lonely", "energy:slow", "energy:soft"],
    "melancholic": ["mood:sad", "mood:lonely", "energy:slow", "mood:dreamy"],
    "dark": ["mood:dark", "mood:mysterious", "mood:tense"],
    "aggressive": ["mood:aggressive", "mood:angry", "energy:heavy",
                   "energy:loud", "mood:tense"],
    "dance": ["mood:energetic", "energy:danceable", "genre:dance",
              "genre:electronic", "mood:happy"],
    "tense": ["mood:tense", "mood:scary", "mood:mysterious"],
    "romantic": ["mood:romantic", "mood:sensual", "energy:soft"],
    "epic": ["mood:epic", "genre:soundtrack", "energy:high", "mood:uplifting"],
}


def query_tags(kind: str, ref: str) -> list[str]:
    """Теги-ключи для zero-shot запроса mood / activity / decade."""
    k = str(kind or "").strip().lower()
    r = str(ref or "").strip()
    if k == "mood":
        try:
            from app.services import wave as _wave

            code = _wave.norm_mood(r) or r.lower()
        except Exception:
            code = r.lower()
        out: list[str] = []
        for key in [f"mood:{code}"] + list(_MOOD_TAG_EXPAND.get(code, [])):
            if key in KEY_INDEX and key not in out:
                out.append(key)
        alias = {
            "chill": "calm", "melancholic": "sad", "dance": "energetic",
            "focus": "calm", "party": "energetic", "relaxed": "calm",
        }.get(code)
        if alias and f"mood:{alias}" in KEY_INDEX and f"mood:{alias}" not in out:
            out.append(f"mood:{alias}")
        return out
    if k == "activity":
        return [t for t in _ACTIVITY_TAGS.get(r.lower(), [])
                if t in KEY_INDEX]
    if k == "decade":
        try:
            d = (int(float(r)) // 10) * 10
        except (TypeError, ValueError):
            d = 2000
        key = f"era:{d}s"
        return [key] if key in KEY_INDEX else []
    return []


def anchor_neighbors(db, seed_ids: list[str] | None = None, *,
                     kind: str | None = None, ref: str | None = None,
                     k: int = 120, exclude: set[str] | None = None,
                     wait: float = 1.0) -> tuple[list[tuple[str, float]], str]:
    """Соседи якоря для радио: [(track_id, sim 0..1)], источник.

    Приоритет:
      1) kNN по CLAP-матрице в RAM от сидов (точный звуковой сосед);
      2) zero-shot текстовая близость к настроению/занятию/эпохе (CLAP);
      3) пересечение CLAP-тегов (дешёвый запасной путь без матрицы).
    Никогда не бросает; пусто -> вызывающий откатывается на старый добор.
    """
    try:
        from app.services import recall as _rc
    except Exception:
        return [], ""
    ex = {str(x) for x in (exclude or set())}
    kk = max(1, min(int(k or 120), 1500))
    seeds = [str(x) for x in (seed_ids or []) if x]
    pairs: list[tuple[str, float]] = []
    src = ""
    # 1) kNN по CLAP-матрице от конкретных треков
    if seeds:
        try:
            pairs, model = _rc.anchor_knn(seeds, k=kk, exclude=ex, db=db,
                                          wait=wait)
            if pairs:
                src = f"clap:{model or 'knn'}"
        except Exception:
            pairs = []
    # 2) теги — быстрый путь без загрузки CLAP-текстовой модели в запросе.
    # Для mood/activity/decade это главный источник (индекс 110 тегов уже в
    # RAM после прогрева/бэкфилла); для сидов без kind — теги самих сидов.
    if not pairs:
        try:
            tags: dict[str, float] = {}
            for key in query_tags(kind or "", ref or ""):
                tags[key] = 1.0
            if not tags and seeds:
                got = tags_for(db, seeds[:8], limit=10)
                for _tid, ts in got.items():
                    for t in ts:
                        key = str(t.get("key") or "")
                        if key:
                            tags[key] = max(tags.get(key, 0.0),
                                            float(t.get("score") or 0.0))
            if tags:
                pairs = tag_similar(db, tags, k=kk, exclude=ex)
                if pairs:
                    src = "tags"
        except Exception:
            pairs = []
    # 3) текст → аудио-эмбеддинги CLAP: только если тегов в базе нет или
    # индекс тегов реально не смог ответить (не «ещё грузится» — иначе первый
    # запрос после рестарта блокировался бы на загрузке текстовой ONNX-модели).
    if not pairs and kind and ref:
        _tags_waiting = False
        try:
            with _TI_LOCK:
                _tags_waiting = bool(_TI.get("loading")) and _TI.get("matrix") is None
        except Exception:
            _tags_waiting = False
        if not (_tags_waiting or has_tags(db)):
            try:
                text = semantic_prompt(kind, str(ref))
                pairs, model = _rc.text_knn(db, text, k=kk, exclude=ex, wait=wait)
                if pairs:
                    src = f"text:{model or 'knn'}"
            except Exception:
                pairs = []
    if not pairs:
        return [], ""
    out: list[tuple[str, float]] = []
    for tid, sim in pairs:
        try:
            out.append((str(tid), max(0.0, min(1.0, float(sim)))))
        except (TypeError, ValueError):
            continue
    return out, src

def semantic_prompt(kind: str, ref: str) -> str:
    """Текст запроса для zero-shot CLAP-поиска по якорю mood/activity/decade."""
    k = str(kind or "").strip().lower()
    r = str(ref or "").strip()
    if k == "mood":
        try:
            from app.services import wave as _wave

            code = _wave.norm_mood(r) or r.lower()
        except Exception:
            code = r.lower()
        return MOOD_PROMPTS.get(code, f"{r} music")
    if k == "activity":
        code = r.lower()
        return ACTIVITY_PROMPTS.get(code, f"music for {r}")
    if k == "decade":
        try:
            d = (int(float(r)) // 10) * 10
        except (TypeError, ValueError):
            d = 2000
        return f"music from the {d}s"
    return f"{r} music"
