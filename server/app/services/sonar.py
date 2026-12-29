"""«Сонар» мозга: аудио-фингерпринтинг библиотеки без внешних API.

Принцип — как у Shazam/Dejavu, имя — своё: пики спектрограммы -> парные
хэши (f1|f2|dt) с оффсетом -> матчинг гистограммой дельт оффсетов.

DSP — чистый numpy (STFT руками), без scipy/librosa в ядре: тесты идут
везде. Загрузка файла: общий load_audio_mono из sonic-анализа
(soundfile -> ffmpeg, без audioread-ворнингов). Аудио берётся как
в sonic-анализе: локальный файл либо Subsonic ``download`` (см. enroll
в workers/tasks).

Признаки/пороги — константами ниже. Хранилище — ``audio_fingerprints``:
~6-7 хэшей на секунду трека (весь трек, до 10 минут), на запрос — 20 секунд.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

SR = 11025          # моно, даунсэмпл — пикам хватает
N_FFT = 1024
HOP = 256           # 23 мс: устойчивее к сдвигу сетки кадров
FREQ_MIN = 60.0     # Гц
FREQ_MAX = 4200.0   # Гц
PEAK_NEIGHBORHOOD = 3       # локальный максимум по частоте ±3 бина (~32 Гц)
PEAK_TIME_NEIGHBORHOOD = 2  # ...и по времени ±2 кадра (~46 мс)
PEAK_AMP_FACTOR = 1.25      # порог над средним уровнем кадра
PEAK_MIN_SEP_SEC = 0.22     # мин. расстояние между якорями: ~4.5 якоря/с
PEAK_LOG_SCALE = 20.0
FANOUT = 3          # пар на один якорный пик (target-zone)
DT_MIN = 0.10       # c — минимальная дельта пары
DT_MAX = 1.00       # c — максимальная дельта пары
MAX_HASHES_PER_SEC = 18   # верхняя граница плотности (контракт теста)
ENROLL_SECONDS = 240.0    # печатаем трек (до 4 минут; 600с — слишком много строк)
QUERY_SECONDS = 15.0      # сколько секунд записи разбираем
# 0.5.20 (Shazam-style): 0.10→8 бит частоты (бин // 2), 8 бит dt (шаг 50 мс).
# Квантование частоты в 2 бина (~21.5 Гц) + допуск ±1 бин в матчинге делают
# отпечаток устойчивее к эквалайзеру/динамику телефона.
FREQ_QUANT = 2
DT_QUANT_SEC = 0.05
MATCH_TOL_FRAMES = 2       # гистограмма дельт: окно ±2 кадра (~±46 мс)
MIN_HITS = 8        # минимум согласованных хитов для матча
CONFIRM_RATIO = 1.35  # лучший должен обойти второго в столько раз...
CONFIRM_STRONG = 20   # ...либо набрать столько хитов и так
DUP_MIN_SHARED = 25  # общих хэшей для пары-дубля
FINGERPRINT_VERSION = "0.5.20"  # несовместим с прежними отпечатками → force-пересборка


# ---------- DSP (чистый numpy) ----------

def stft_mag(y, sr: int = SR) -> tuple[Any, float, float]:
    """Магнитудная спектрограмма. Возвращает (S [bins×frames], df, dt)."""
    import numpy as _np
    y = _np.asarray(y, dtype=float).ravel()
    if y.size < N_FFT:
        y = _np.pad(y, (0, N_FFT - y.size))
    win = _np.hanning(N_FFT)
    n_frames = 1 + (y.size - N_FFT) // HOP
    frames = _np.lib.stride_tricks.as_strided(
        y, shape=(n_frames, N_FFT),
        strides=(y.strides[0] * HOP, y.strides[0])).copy()
    S = _np.abs(_np.fft.rfft(frames * win, axis=1)).T  # bins × frames
    return S, float(sr) / N_FFT, float(HOP) / sr


def find_peaks(S, df: float, dt: float) -> list[tuple[int, float]]:
    """Пики: [(bin, t_sec)]. Обёртка над _select_peaks (устойчивый отбор)."""
    return [(b, round(fi * dt, 3)) for b, fi in _select_peaks(S, df, dt)]


def _pack_hash(f1: int, f2: int, dt_u: int) -> str:
    """24-битный хэш: 8 бит f1 (квант.) | 8 бит f2 | 8 бит dt (50 мс)."""
    h = ((int(f1) & 0xFF) << 16) | ((int(f2) & 0xFF) << 8) | (int(dt_u) & 0xFF)
    return "%06x" % h


def gen_hashes(peaks: list[tuple[int, float]],
               fanout: int = FANOUT) -> list[tuple[str, float]]:
    """Пары пиков -> [(hash_hex, t_sec якоря)] (совместимая обёртка)."""
    out: list[tuple[str, float]] = []
    n = len(peaks)
    for i in range(n):
        f1, t1 = peaks[i]
        for j in range(i + 1, min(i + 1 + fanout, n)):
            f2, t2 = peaks[j]
            d = t2 - t1
            if d < DT_MIN or d > DT_MAX:
                continue
            u = int(round(d / DT_QUANT_SEC))
            if 1 <= u <= 255:
                out.append((_pack_hash(f1 // FREQ_QUANT, f2 // FREQ_QUANT, u), t1))
    return out


def budget_hashes(hashes: list[tuple[str, float]],
                  max_per_sec: int = MAX_HASHES_PER_SEC) -> list[tuple[str, float]]:
    """Равномерный бюджет плотности: не больше N хэшей на каждую секунду."""
    if not hashes:
        return []
    by_sec: dict[int, list] = defaultdict(list)
    for h, t in hashes:
        by_sec[int(t)].append((h, t))
    out = []
    for sec in sorted(by_sec):
        grp = by_sec[sec]
        if len(grp) > max_per_sec:
            step = len(grp) / max_per_sec
            grp = [grp[int(k * step)] for k in range(max_per_sec)]
        out.extend(grp)
    return out


def _select_peaks(S, df: float, dt: float):
    """Пики-«созвездие» как у Shazam: 2D-локальный максимум + жадный отбор.

    Раньше брались 2 сильнейших пика на кадр, а затем глобальный жадный отбор
    с шагом 0.4 с оставлял ~2.5 якоря/с — телефонная запись выбирала другие
    «сильнейшие» пики и почти не совпадала с enroll. Теперь пик — локальный
    максимум в окне ±PEAK_NEIGHBORHOOD бинов по частоте и ±PEAK_TIME_NEIGHBORHOOD
    кадров по времени; отбор по заметности (уровень − средний уровень кадра)
    с шагом PEAK_MIN_SEP_SEC (~4.5 якоря/с), детерминированный.
    Возвращает [(bin, frame)] по возрастанию времени.
    """
    import numpy as _np
    S = _np.asarray(S, dtype=float)
    nb, nfr = S.shape
    if nb == 0 or nfr == 0:
        return []
    L = _np.log1p(S * PEAK_LOG_SCALE)
    lo = max(1, int(FREQ_MIN / df))
    hi = min(nb - 2, int(FREQ_MAX / df) + 1)
    if hi <= lo:
        return []
    B = L[lo:hi]
    mx = B.copy()
    for sh in range(1, PEAK_NEIGHBORHOOD + 1):
        if sh < B.shape[0]:
            mx[sh:, :] = _np.maximum(mx[sh:, :], B[:-sh, :])
            mx[:-sh, :] = _np.maximum(mx[:-sh, :], B[sh:, :])
    for sh in range(1, PEAK_TIME_NEIGHBORHOOD + 1):
        if sh < B.shape[1]:
            mx[:, sh:] = _np.maximum(mx[:, sh:], B[:, :-sh])
            mx[:, :-sh] = _np.maximum(mx[:, :-sh], B[:, sh:])
    col_mean = B.mean(axis=0, keepdims=True)
    thr = col_mean * PEAK_AMP_FACTOR
    mask = (B >= mx) & (B > thr)
    bi_idx, fi_idx = _np.nonzero(mask)
    if fi_idx.size == 0:
        return []
    vals = B[bi_idx, fi_idx]
    sal = vals - col_mean[0][fi_idx]
    # Сортировка по заметности ↓, затем по времени/бину — полностью
    # детерминированная (когда пиков больше лимита, порядок не случайный).
    order = _np.lexsort((bi_idx, fi_idx, -sal))
    sep = max(1, int(round(PEAK_MIN_SEP_SEC / max(dt, 1e-6))))
    taken = _np.zeros(nfr, dtype=bool)
    sel: list[tuple[int, int]] = []
    for k in order:
        fi = int(fi_idx[k])
        a = max(0, fi - sep + 1)
        z = min(nfr, fi + sep)
        if taken[a:z].any():
            continue
        b = int(bi_idx[k]) + lo
        taken[fi] = True
        sel.append((b, fi))
    sel.sort(key=lambda x: x[1])
    return sel


def _gen_hashes_new(peaks: list[tuple[int, int]], dt: float):
    """Target-zone пары: якорь → до FANOUT пиков через 0.10–1.10 с вперёд."""
    out: list[tuple[str, float]] = []
    n = len(peaks)
    if n < 2:
        return out
    ts = [p[1] for p in peaks]
    for i, (f1, t1) in enumerate(peaks):
        j = i + 1
        cands: list[int] = []
        while j < n and (ts[j] - t1) * dt <= DT_MAX:
            if (ts[j] - t1) * dt >= DT_MIN:
                cands.append(j)
            j += 1
        if not cands:
            continue
        # 0.5.20: ближайшие FANOUT пиков по времени (а не равномерная выборка
        # по всему окну): пары короче → ошибка скользящей сетки кадров
        # накапливается меньше, совпадений с записью телефона больше.
        sel = cands[:FANOUT]
        f1q = int(f1) // FREQ_QUANT
        for j in sel:
            f2, t2 = peaks[j]
            dta = (t2 - t1) * dt
            u = int(round(dta / DT_QUANT_SEC))
            if 1 <= u <= 255:
                out.append((_pack_hash(f1q, int(f2) // FREQ_QUANT, u), t1 * dt))
    return out


def fingerprint_samples(y, sr: int = SR,
                        max_seconds: float = ENROLL_SECONDS) -> list[tuple[str, float]]:
    """Сэмплы -> хэши. Чистая функция (тестируется без файлов)."""
    import numpy as _np
    y = _np.asarray(y, dtype=float).ravel()
    if y.size == 0:
        return []
    if sr != SR and sr > 0:
        # линейный ресэмпл (без децимации/алиасинга); основной путь load_mono
        # уже отдаёт SR, это фолбэк для прямых вызовов.
        n_out = max(1, int(round(y.size * SR / float(sr))))
        x_old = _np.arange(y.size, dtype=float)
        x_new = _np.linspace(0, y.size - 1, n_out)
        y = _np.interp(x_new, x_old, y)
    if max_seconds and max_seconds > 0:
        y = y[:int(SR * max_seconds)]
    if y.size < N_FFT:
        return []
    S, df, dt = stft_mag(y, SR)
    peaks = _select_peaks(S, df, dt)
    return budget_hashes(_gen_hashes_new(peaks, dt), MAX_HASHES_PER_SEC)


def load_mono(path, sr: int = SR, duration: float | None = None):
    """Декодировать аудио в моно. Без audioread: soundfile -> ffmpeg."""
    try:
        from app.services.audio_analysis import load_audio_mono as _load

        y, _sr = _load(str(path), sr=sr, offset=0.0, duration=duration)
        import numpy as _np

        return _np.asarray(y, dtype=float), int(_sr)
    except Exception:
        pass
    # legacy-фолбэк (как раньше): librosa, затем soundfile целиком
    try:
        import librosa as _lib
        y, _ = _lib.load(str(path), sr=sr, mono=True,
                         duration=duration)
        return y, sr
    except Exception:
        pass
    import soundfile as _sf
    import numpy as _np
    y, f_sr = _sf.read(str(path), always_2d=False)
    y = _np.asarray(y, dtype=float)
    if y.ndim > 1:
        y = y.mean(axis=1)
    if duration:
        y = y[:int(int(f_sr) * duration)]
    return y, int(f_sr)


def fingerprint_file(path, max_seconds: float = ENROLL_SECONDS) -> list[tuple[str, float]]:
    """Файл -> хэши. Нужен librosa или soundfile (как у sonic-анализа)."""
    y, f_sr = load_mono(path, duration=max_seconds + 5.0)
    return fingerprint_samples(y, f_sr, max_seconds=max_seconds)


# ---------- хранилище ----------

def store(db, track_id: str, hashes: list[tuple[str, float]]) -> int:
    """Перезаписать отпечаток трека. Возвращает число записанных хэшей."""
    from app.db.models import AudioFingerprint as _AF
    tid = str(track_id)
    try:
        db.query(_AF).filter(_AF.track_id == tid).delete()
        db.flush()
        rows = [dict(track_id=tid, h=h, t_off=float(t)) for h, t in hashes]
        for i in range(0, len(rows), 1000):
            db.bulk_insert_mappings(_AF, rows[i:i + 1000])
        db.commit()
        return len(rows)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return 0


def fingerprinted_ids(db) -> set[str]:
    from app.db.models import AudioFingerprint as _AF
    try:
        return {str(r[0]) for r in db.query(_AF.track_id).distinct().all()}
    except Exception:
        return set()


def coverage(db) -> dict:
    from app.db.models import AudioFingerprint as _AF
    from app.db.models import Track as _T
    try:
        from app.services.content_guard import music_only_filter as _music_only

        music = _music_only(_T)
    except Exception:
        music = True
    try:
        total = db.query(_T).filter(music).count()
    except Exception:
        total = 0
    try:
        # Только музыка: книги/подкасты Sonar не печатает, и в знаменателе
        # (sonar_enroll) их тоже нет — иначе покрытие никогда не дойдёт до 100%.
        fp = (db.query(_AF.track_id).join(_T, _T.id == _AF.track_id)
              .filter(music).distinct().count())
        hashes = (db.query(_AF).join(_T, _T.id == _AF.track_id)
                  .filter(music).count())
    except Exception:
        fp, hashes = 0, 0
    return {"tracks_total": total, "fingerprinted": fp,
            "hashes_total": hashes,
            "coverage_pct": round(fp / total * 100.0, 1) if total else 0.0}


# ---------- матчинг ----------

def _expand_query_hash(h: str) -> list[str]:
    """Допуск на запись с телефона: ±1 бин частоты (f1 и f2) и ±1 шаг dt.

    Раньше раскрывался только dt, а f1/f2 должны были совпасть точно — шум
    и эквалайзер микрофона сдвигали пик на соседний бин, и совпадение терялось.
    """
    try:
        v = int(h, 16)
    except (TypeError, ValueError):
        return [h]
    f1 = (v >> 16) & 0xFF
    f2 = (v >> 8) & 0xFF
    dt_u = v & 0xFF
    out: list[str] = []
    for d1 in (-1, 0, 1):
        n1 = f1 + d1
        if not (0 <= n1 <= 255):
            continue
        for d2 in (-1, 0, 1):
            n2 = f2 + d2
            if not (0 <= n2 <= 255):
                continue
            for dd in (-2, -1, 0, 1, 2):
                nd = dt_u + dd
                if 1 <= nd <= 255:
                    out.append("%06x" % ((n1 << 16) | (n2 << 8) | nd))
    return out


def match(db, qhashes: list[tuple[str, float]],
          limit_tracks: int = 5) -> list[dict]:
    """Гистограмма дельт оффсетов (в кадрах, с окном ±MATCH_TOL_FRAMES).

    Раньше дельта округлялась до 0.1 с (`round(...,1)`) — верные попадания у
    границы округления размазывались по двум корзинам и терялись. Теперь
    дельта считается в целых кадрах (шаг HOP/SR ≈ 23 мс), а хиты суммируются
    окном ±2 кадра: сдвиг сетки кадров/джиттер микрофона не рвёт гистограмму.
    """
    from app.db.models import AudioFingerprint as _AF
    if not qhashes:
        return []
    qmap: dict[str, list[float]] = defaultdict(list)
    for h, t in qhashes:
        for h2 in _expand_query_hash(h):
            qmap[h2].append(float(t))
    keys = list(qmap.keys())
    frame_sec = float(HOP) / float(SR)
    per_track: dict[str, Counter] = defaultdict(Counter)
    per_track_total: Counter = Counter()
    try:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            try:
                rows = db.query(_AF.track_id, _AF.h, _AF.t_off).filter(
                    _AF.h.in_(chunk)).all()
            except Exception:
                continue
            for tid, h, toff in rows:
                tid = str(tid)
                for qt in qmap[h]:
                    fr = int(round((float(toff) - qt) / frame_sec))
                    per_track[tid][fr] += 1
                    per_track_total[tid] += 1
    except Exception:
        return []
    tol = max(0, int(MATCH_TOL_FRAMES))
    scored = []
    for tid, hist in per_track.items():
        if not hist:
            continue
        best_frame = 0
        hits = 0
        for fr, hc in hist.items():
            s = sum(hist.get(fr + d, 0) for d in range(-tol, tol + 1))
            if s > hits or (s == hits and hc > hist.get(best_frame, 0)):
                best_frame, hits = fr, s
        scored.append({"track_id": tid, "hits": int(hits),
                       "delta": round(best_frame * frame_sec, 3),
                       "total": int(per_track_total[tid]),
                       "coherence": round(hits / max(per_track_total[tid], 1), 3)})
    scored.sort(key=lambda d: (d["hits"], d["coherence"]), reverse=True)
    return scored[:max(1, int(limit_tracks or 5))]


def recognize(db, qhashes: list[tuple[str, float]]) -> dict | None:
    """Лучший матч или None. Правило: хиты + отрыв от второго."""
    cands = match(db, qhashes, limit_tracks=2)
    if not cands:
        return None
    best = cands[0]
    if best["hits"] < MIN_HITS:
        return None
    if len(cands) > 1:
        second = cands[1]["hits"]
        if best["hits"] < CONFIRM_STRONG and best["hits"] < second * CONFIRM_RATIO:
            return None
    return best


def recognize_track(db, qhashes: list[tuple[str, float]]) -> dict | None:
    """Матч + мета трека (для API/плееров: сразу external_id)."""
    best = recognize(db, qhashes)
    if not best:
        return None
    try:
        from app.db.models import Track as _T
        t = db.get(_T, best["track_id"])
        if t is None:
            return None
        return {"track_id": str(t.id), "external_id": str(t.external_id or ""),
                "title": t.title, "artist_name": t.artist_name,
                "album_name": t.album_name, "genre": t.genre,
                "hits": best["hits"], "coherence": best["coherence"],
                "delta": best["delta"]}
    except Exception:
        return None


def record_failure(db, track_id: str, error: str) -> int:
    """Учесть неудачную попытку отпечатка. Возвращает число попыток."""
    from datetime import datetime

    from app.db.models import SonarFailure as _SF
    tid = str(track_id)
    row = db.get(_SF, tid)
    if row is None:
        row = _SF(track_id=tid, attempts=0)
        db.add(row)
    row.attempts = int(row.attempts or 0) + 1
    row.last_error = str(error or "")[:500]
    row.last_failed_at = datetime.utcnow()
    return row.attempts


def clear_failure(db, track_id: str) -> None:
    from app.db.models import SonarFailure as _SF
    try:
        db.query(_SF).filter(_SF.track_id == str(track_id)).delete()
    except Exception:
        pass


def reset_fingerprints(db) -> bool:
    """Удалить все отпечатки и историю ошибок (полная пересборка Сонара).

    На PostgreSQL — TRUNCATE (быстро даже на десятках миллионов строк),
    иначе (sqlite/тесты) — DELETE. Вызывается только после подтверждения
    админа; после неё обычный enroll заново пройдёт по всей музыке.
    """
    from sqlalchemy import text

    from app.db.models import AudioFingerprint as _AF, SonarFailure as _SF
    dialect = ""
    try:
        dialect = str(db.get_bind().dialect.name or "")
    except Exception:
        pass
    if dialect == "postgresql":
        try:
            db.execute(text("TRUNCATE TABLE audio_fingerprints"))
            db.query(_SF).delete(synchronize_session=False)
            db.commit()
            return True
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    try:
        db.query(_AF).delete(synchronize_session=False)
        db.query(_SF).delete(synchronize_session=False)
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


# ---------- дубли и enrich ----------

DUP_MIN_RATIO = 0.25       # доля общих хэшей от меньшего отпечатка
DUP_MAX_POSTING = 50       # хэш, встречающийся у >N треков, — шумный (шум/тишина)
DUP_MAX_PAIR_CANDIDATES = 250_000


def _duplicates_raw(db, min_shared: int = DUP_MIN_SHARED,
                    max_tracks: int = 2000,
                    min_ratio: float = 0.0,
                    max_posting: int = DUP_MAX_POSTING) -> tuple[list[dict], dict]:
    """Найти пары дублей. Возвращает (все_пары_отсортированные, инфо)."""
    from app.db.models import AudioFingerprint as _AF
    try:
        n_total = int(db.query(_AF.track_id).distinct().count())
    except Exception:
        return [], {"tracks_considered": 0, "tracks_total": 0,
                    "skipped_tracks": 0, "truncated_tracks": False,
                    "skipped_common_hashes": 0, "candidates_capped": False}
    try:
        tids = [str(r[0]) for r in db.query(_AF.track_id).distinct()
                .order_by(_AF.track_id).limit(max_tracks).all()]
    except Exception:
        return [], {"tracks_considered": 0, "tracks_total": n_total,
                    "skipped_tracks": 0, "truncated_tracks": False,
                    "skipped_common_hashes": 0, "candidates_capped": False}
    info = {"tracks_considered": len(tids), "tracks_total": n_total,
            "truncated_tracks": len(tids) < n_total,
            "skipped_common_hashes": 0, "candidates_capped": False}
    if len(tids) < 2:
        return [], info
    counts: dict[str, int] = {}
    # 0.5.20: учитываем кратность хэша, а не только уникальные значения:
    # у повторяющихся/стационарных сигналов один и тот же хэш встречается в
    # треке десятки раз, и «дубль» — это много общих попаданий, а не 10
    # разных строк. h2c: hash -> {track_id: сколько раз встретился}.
    h2c: dict[str, dict[str, int]] = defaultdict(dict)
    try:
        for i in range(0, len(tids), 200):
            chunk = tids[i:i + 200]
            for tid, h in db.query(_AF.track_id, _AF.h).filter(
                    _AF.track_id.in_(chunk)).all():
                tid_s = str(tid)
                counts[tid_s] = counts.get(tid_s, 0) + 1
                slot = h2c[h]
                slot[tid_s] = slot.get(tid_s, 0) + 1
    except Exception:
        return [], info
    pair_shared: Counter = Counter()
    capped = False
    for per_track in h2c.values():
        if len(per_track) < 2:
            continue
        if len(per_track) > max_posting:
            # Общий «мусорный» хэш (тишина/одинаковый сэмпл) иначе рождает
            # квадратичное число пар. Такой хэш не помогает отличить дубль.
            info["skipped_common_hashes"] += 1
            continue
        lst = sorted(per_track)
        for a in range(len(lst)):
            ta = lst[a]
            ca = int(per_track[ta])
            for b in range(a + 1, len(lst)):
                tb = lst[b]
                key = (ta, tb)
                if key not in pair_shared and len(pair_shared) >= DUP_MAX_PAIR_CANDIDATES:
                    capped = True
                    continue
                pair_shared[key] += min(ca, int(per_track[tb]))
    info["candidates_capped"] = capped
    groups = []
    for (a, b), c in pair_shared.items():
        if c < min_shared:
            continue
        denom = max(1, min(counts.get(a, 0), counts.get(b, 0)))
        ratio = c / denom
        if ratio < min_ratio:
            continue
        groups.append({"track_a": a, "track_b": b, "shared": c,
                       "ratio": round(ratio, 3)})
    groups.sort(key=lambda g: (g["shared"], g["ratio"]), reverse=True)
    return groups, info


def _attach_duplicate_meta(db, groups: list[dict]) -> None:
    from app.db.models import Track as _T
    try:
        want = list({g["track_a"] for g in groups} |
                    {g["track_b"] for g in groups})
        meta = {}
        for i in range(0, len(want), 500):
            for t in db.query(_T).filter(_T.id.in_(want[i:i + 500])).all():
                meta[str(t.id)] = t
        for g in groups:
            for k, mk in (("track_a", "meta_a"), ("track_b", "meta_b")):
                t = meta.get(g[k])
                g[mk] = ({"title": t.title, "artist_name": t.artist_name,
                          "album_name": t.album_name,
                          "external_id": str(t.external_id or "")}
                         if t is not None else None)
    except Exception:
        pass


def duplicates(db, min_shared: int = DUP_MIN_SHARED,
               max_tracks: int = 2000, min_ratio: float = 0.0,
               limit: int | None = None, offset: int = 0) -> list[dict]:
    """Пары треков с общими хэшами — кандидаты в дубли (сшивка вручную).

    Обратная совместимость: без `limit` возвращает все пары списком.
    Для API используйте `duplicates_page` (лимит/страница/инфо).
    """
    groups, _info = _duplicates_raw(db, min_shared=min_shared,
                                    max_tracks=max_tracks,
                                    min_ratio=float(min_ratio or 0.0))
    if limit is not None:
        groups = groups[max(0, int(offset)):max(0, int(offset)) + max(0, int(limit))]
    elif offset:
        groups = groups[max(0, int(offset)):]
    _attach_duplicate_meta(db, groups[:200])
    return groups


def duplicates_page(db, min_shared: int = DUP_MIN_SHARED,
                    max_tracks: int = 2000,
                    min_ratio: float = DUP_MIN_RATIO,
                    limit: int = 200, offset: int = 0) -> dict:
    """Страница кандидатов-дублей + диагностика усечения/шума."""
    groups, info = _duplicates_raw(db, min_shared=min_shared,
                                   max_tracks=max_tracks,
                                   min_ratio=float(min_ratio or 0.0))
    total = len(groups)
    page = groups[max(0, int(offset)):max(0, int(offset)) + max(1, int(limit))]
    _attach_duplicate_meta(db, page)
    return {"groups": page, "total": total, "offset": max(0, int(offset)),
            "limit": max(1, int(limit)), **info}


def enrich(db, max_tracks: int = 2000,
           min_shared: int = DUP_MIN_SHARED) -> dict:
    """Добить пустые genre/year/album_name из фингерпринт-двойника.

    Пишем только в пустые поля, ничего не затираем. Возвращает счётчики.
    """
    from app.db.models import Track as _T
    groups = duplicates(db, min_shared=min_shared, max_tracks=max_tracks,
                        min_ratio=0.0)
    filled = {"genre": 0, "year": 0, "album_name": 0, "tracks": 0}
    if not groups:
        return {"ok": True, **filled, "pairs": 0}
    want = list({g["track_a"] for g in groups} | {g["track_b"] for g in groups})
    meta: dict[str, Any] = {}
    try:
        for i in range(0, len(want), 500):
            for t in db.query(_T).filter(_T.id.in_(want[i:i + 500])).all():
                meta[str(t.id)] = t
    except Exception:
        return {"ok": False, **filled, "pairs": 0, "error": "db"}
    touched = 0
    for g in groups:
        a, b = meta.get(g["track_a"]), meta.get(g["track_b"])
        if a is None or b is None:
            continue
        # донор — у кого больше заполнено
        def _full(t):
            return sum(1 for v in (t.genre, t.year, t.album_name) if v)
        donor, recv = (a, b) if _full(a) >= _full(b) else (b, a)
        if _full(donor) == _full(recv):
            continue
        changed = False
        try:
            if not recv.genre and donor.genre:
                recv.genre = donor.genre
                filled["genre"] += 1
                changed = True
            if not recv.year and donor.year:
                recv.year = donor.year
                filled["year"] += 1
                changed = True
            if not recv.album_name and donor.album_name:
                recv.album_name = donor.album_name
                filled["album_name"] += 1
                changed = True
        except Exception:
            continue
        if changed:
            touched += 1
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, **filled, "pairs": len(groups), "error": "commit"}
    filled["tracks"] = touched
    return {"ok": True, **filled, "pairs": len(groups)}
