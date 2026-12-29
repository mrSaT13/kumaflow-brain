"""Тюнинг рекомендаций (R2.1, фундамент — поведение не меняет).

Два уровня (как зафиксировано в роадмапе: per-user значения + глобал):
- глобал `AppSetting(rec_tuning)` — дефолты/лимиты для всех;
- per-user `AppSetting(rec_tuning:user:<user_id>)` — overlay конкретного
  слушателя (его пишет ручная настройка в профиле и авто-мозг R3).

Эффект для юзера = дефолты <- глобал <- per-user. Скоринг всегда зовёт
get_all(db, user_id) — у каждого своя адаптация под его прослушивание,
а глобалом админ держит рамки. Секция auto — только глобальная
(авто-мозг вкл/выкл целиком по группам, значения при этом всё равно
per-user).

Дефолты = текущие константы из wave.py/smart.py/playlist_ai.py, поэтому
чтение через этот модуль вместо констант даёт 1в1 тот же скоринг.

Врезка в скоринг (замена констант на get_group()) — отдельный шаг (R2.2+),
здесь только чтение/запись/валидация. Образец — services/automation.py:
TTL-кэш чтения, set_flags с deep-merge только известных ключей.

Схема групп (см. docs/roadmap.md R2):
- repeats: штрафы повторов артист/жанр/муд, усталость, recency, novelty, cap.
- character: веса холодной/тёплой волны, jitter, skip/clap/key/cluster/lyrics
  и прочие мелкие веса total.
- skips: пороги дрейфа, energy/tempo-сдвиги, бан жанра, behaviorBonus, окно.
- playlists: forgotten_days, night/sport-пороги, пулы, adaptive caps,
  smooth-раскладка, сиды.
- auto: per-group тумблеры авто-мозга (R2.3/R3). False = ручное.
- collab: коллаборация с другими слушателями — ТОЛЬКО явный opt-in
  (по умолчанию выкл). Включённая ограничена коридором min_weight..max_weight,
  остальные веса перенормируются в сумму 1; выключенная полностью убирается
  из весов и каналов волны (личный вкус не смешивается с чужим по умолчанию).
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

KEY = "rec_tuning"
# Per-user overlay: AppSetting.key = UKEY_PREFIX + user_id. Миграций не надо
# (key — строковый PK), лимит 128 символов держим с запасом.
UKEY_PREFIX = "rec_tuning:user:"


def _user_key(user_id: str | None) -> str | None:
    s = str(user_id or "").strip()[:64]
    return (UKEY_PREFIX + s) if s else None

GROUPS = ("collab", "repeats", "character", "skips", "playlists")

DEFAULTS: dict[str, dict[str, Any]] = {
    "collab": {
        # 0.5.16: коллаборация — отдельный явный opt-in, по умолчанию ВЫКЛ.
        # enabled — глобальный дефолт/рамка; per-user overlay может включить
        # лично для себя. Когда выкл — чужие сигналы не участвуют ни в
        # скоринге, ни в пуле, ни в co-occurrence; веса перенормируются.
        "enabled": False,
        # Сколько пользователей с сигналами (лайки/плейлисты) нужно, чтобы
        # коллаборация реально включилась. 3 = «я + хотя бы два соседа».
        "min_users": 3,
        # Коридор веса collab, когда он включён. Остальные веса нормируются
        # в сумму 1; холодная/тёплая волна используют один и тот же коридор.
        "min_weight": 0.10,
        "max_weight": 0.25,
    },
    "repeats": {
        # diversityPenalty за 1/2/3+ повтора в выдаче (wave.py score_candidates)
        "artist_penalty": [0.05, 0.10, 0.15],
        "genre_penalty": [0.03, 0.07, 0.12],
        "mood_penalty": [0.03, 0.06, 0.10],
        # усталость артиста: окно дней + пороги повторов + штрафы
        "fatigue_days": 7,
        "fatigue_thresholds": [3, 6, 10],
        "fatigue_penalty": [0.05, 0.10, 0.15],
        # recency-затухание новизны: окна (часы) + множители
        "recency_windows_h": [3, 24, 168],
        "recency_factors": [0.3, 0.6, 0.85],
        # добавка novelty сверх веса (0.08 * novelty в total)
        "novelty_extra": 0.08,
        # diversity cap AI/weekly: макс треков одного артиста
        "artist_cap": 2,
    },
    "character": {
        # порог "прогретости" (лайков) для переключения пресетов весов.
        # 0.5.17: переключение плавное — от cold к warm по мере набора
        # реальных лайков (ramp = effective_likes / likes_threshold).
        "likes_threshold": 50,
        # 0.5.17: вес лайков мастера холодного старта (source='onboarding')
        # в прогрессе прогрева. Онбординг помогает стартовать, но не заменяет
        # реальные сигналы: 20 стартовых лайков = 5 «реальных» при 0.25.
        "onboarding_like_weight": 0.25,
        "weights_cold": {"audio": 0.20, "genre": 0.30, "artist": 0.10,
                         "behavior": 0.10, "collab": 0.25, "novelty": 0.05},
        # 0.5.16: тёплая тоже даёт коллабу осмысленные 10% (было 5% — вклад
        # терялся в джиттере). При выключенной коллаборации этот вес
        # выкидывается и остальные перенормируются в сумму 1.
        "weights_warm": {"audio": 0.38, "genre": 0.19, "artist": 0.10,
                         "behavior": 0.18, "collab": 0.10, "novelty": 0.05},
        "jitter": 0.12,
        "skip_weight": 0.25,
        "clap_weight": 0.08,
        "clap_max": 0.3,
        "key_weight": 0.06,
        "cluster_weight": 0.06,
        "lyrics_weight": 0.05,
        "time_max": 0.2,
        "arm_min": -0.16,
        "arm_max": 0.16,
        "assoc_weight": 0.08,
        "srv_starred": 0.05,
        "srv_rating": 0.10,
        "mood_arm_min": -0.08,
        "mood_arm_max": 0.12,
        "neg_weight": 0.15,
        # ПОТОК (этап 3, часть 2): тембр (chroma+MFCC) и k-NN по эмбеддингам
        "timbre_weight": 0.05,
        "knn_weight": 0.08,
        # Mood-профиль (services/mood_profile): близость трека к звуку,
        # в котором живёт юзер за 30 дней. Пилюля побеждает всегда.
        "mood_profile_weight": 0.04,
        # Эпоха: бонус за любимое десятилетие (decade-affinity из профиля).
        "era_weight": 0.05,
        # Хиты vs дип-каты: +1 тянет к заигранному (высокий play_count),
        # −1 — к нераскрученному. 0 = нейтрально.
        "depth": 0.0,
    },
    "skips": {
        # session_drift: N скипов подряд -> mild/moderate/strong
        "drift_counts": [3, 5, 7],
        "drift_energy": [0.1, 0.2, 0.3],
        "drift_tempo": [10, 20, 30],
        # временный бан жанра: столько скипов жанра за сессию
        "genre_ban_skips": 3,
        # behaviorBonus: окно последних событий + таблица
        "behavior_window": 10,
        "bonus_like": 0.2,
        # якорь свежего лайка: тот же артист/жанр в следующей пачке вверх;
        # окно часов, в котором Favorite считается свежим
        "bonus_like_artist": 0.15,
        "bonus_like_genre": 0.1,
        "bonus_like_vibe": 0.2,
        "like_anchor_hours": 24,
        # ранний скип: тот же жанр сразу вниз (не ждать 3 скипов под бан)
        "penalty_skip_genre": 0.1,
        "bonus_replay": 0.25,
        "bonus_complete": 0.2,
        "bonus_play_long": 0.1,
        "play_long_sec": 180,
        "penalty_abandon": -0.15,
        "penalty_skip_early": -0.3,
        "skip_early_sec": 30,
        "penalty_skip_late": -0.1,
        "skip_late_sec": 120,
    },
    "playlists": {
        "forgotten_days": 90,
        "night_energy_max": 0.4,
        "sport_bpm_min": 110,
        "sport_energy_min": 0.7,
        # пул кандидатов / скор-окно / добор коллаборативных сверх лимита
        "pool_limit": 2000,
        "score_window": 800,
        "collab_extra": 200,
        # adaptive_count: капы пачки при дрейфе/морфинге + пол
        "adaptive_strong": 4,
        "adaptive_moderate": 5,
        "adaptive_mild": 6,
        "adaptive_morphing": 6,
        "adaptive_floor": 4,
        # плавная раскладка энергии + key-сглаживание
        "smooth_max_step": 0.18,
        "smooth_passes": 8,
        "key_energy_max": 0.15,
        "key_passes": 3,
        # попарное ограничение потока: темп и тембр соседей
        "flow_passes": 3,
        "flow_energy_max": 0.15,
        "flow_tempo_weight": 0.3,
        "flow_timbre_weight": 0.3,
        "flow_tempo_window": 40,
        # форма волны: разгон -> вершина -> спад (0 = выключить, старая
        # монотонная раскладка по энергии)
        "arc_on": 1,
        "arc_peak_pos": 0.68,
        "arc_release": 0.78,
        # сиды вкуса: лимит + доли топ/recent по characteristic
        "seed_limit": 5,        "seed_top_favorite": 0.7,
        "seed_recent_favorite": 0.2,
        "seed_top_unfamiliar": 0.3,
        "seed_recent_unfamiliar": 0.2,
        "seed_top_popular": 0.6,
        "seed_recent_popular": 0.3,
        "seed_top_default": 0.5,
        "seed_recent_default": 0.25,
        # 0.5.12: adaptive session seeds + скользящий якорь (0 = legacy 0.5.11).
        # seed_session_max — сколько позитивных треков сессии добавлять tie-breaker'ом.
        # seed_anchor_decay_min / _tracks — когда якорь «Волны по треку» плавно
        # уступает окну последних дослушанных треков.
        "seed_session_adaptive": 0,
        "seed_session_max": 1,
        "seed_anchor_decay_min": 45,
        "seed_anchor_decay_tracks": 8,
        # радио по артисту: похожих артистов / треков с каждого / серверных
        "radio_similar": 6,
        "radio_per_similar": 15,
        "radio_server": 20,
        # 2-й хоп: похожие на похожих (FFDP → Slipknot → его соседи).
        # radio_second_hop_artists: сколько артистов 1-го хопа раскрывать,
        # radio_second_hop: сколько похожих брать с каждого из них.
        # 0 = выключено, поведение 1в1 как раньше.
        "radio_second_hop_artists": 3,
        "radio_second_hop": 2,
        # мост: похожие из Last.fm как ДОБАВКА после локальных (0 = выключить).
        "radio_bridge_similar": 3,
        # векторный добор: соседи сидов по звуку (тембр + 9-D + CLAP),
        # а не только по имени жанра. 0 = выключено.
        "radio_vector": 60,
        # 0.5.17: единый anchor-движок. radio_clap — сколько соседей якоря
        # брать k-NN по CLAP-матрице (0 = выключить CLAP-пул); anchor_weight —
        # вес сходства с якорем в скоре радио (главный сигнал, вкус — добором).
        "radio_clap": 120,
        "anchor_weight": 0.35,
        # радио-якорь в волне: сколько соседей сида добирать в пул
        "radio_cluster_pool": 300,
        # MMR-финал отбора пачки: 0 = выключен (только капы), выше —
        # сильнее торг «скор vs непохожесть на выбранные». Дефолт мягкий.
        "mmr_lambda": 0.1,
        # Капы разнообразия пачки: артист/жанр/настроение. 0 у жанра/настроения
        # = авто (половина пачки / выключен). wave_cross_batch_cap=1 значит
        # «артист из хвоста очереди не возвращается в следующей дозаправке».
        "wave_artist_cap": 2,
        "wave_genre_cap": 0,
        "wave_mood_cap": 0,
        "wave_cross_batch_cap": 1,
    },
    "auto": {
        "repeats": False,
        "character": False,
        "skips": False,
        "playlists": False,
    },
}

# (группа, ключ) -> (тип, min, max). Списки проверяются поэлементно.
# Тип weights — dict весов 0..1 (сумму не требуем: скоринг нормирует сам).
_SCHEMA: dict[tuple[str, str], tuple[str, float | None, float | None]] = {}

for _k in ("artist_penalty", "genre_penalty", "mood_penalty",
           "fatigue_penalty", "recency_factors", "drift_energy"):
    _SCHEMA[("repeats" if _k in ("artist_penalty", "genre_penalty", "mood_penalty",
                                 "fatigue_penalty", "recency_factors")
             else "skips", _k)] = ("float_list", 0.0, 1.0)
for _k in ("fatigue_thresholds", "recency_windows_h", "drift_counts",
           "drift_tempo"):
    _g = "repeats" if _k in ("fatigue_thresholds", "recency_windows_h") else "skips"
    _SCHEMA[(_g, _k)] = ("int_list", 1, 100000)
for _k, _lo, _hi in (
        ("fatigue_days", 1, 90), ("artist_cap", 1, 20),
        ("likes_threshold", 1, 10000), ("behavior_window", 1, 100),
        ("play_long_sec", 10, 3600), ("skip_early_sec", 5, 300),
        ("like_anchor_hours", 0, 720),
        ("skip_late_sec", 30, 3600), ("forgotten_days", 1, 3650),
        ("sport_bpm_min", 60, 220), ("pool_limit", 100, 10000),
        ("score_window", 50, 2000), ("collab_extra", 0, 1000),
        ("adaptive_strong", 1, 100), ("adaptive_moderate", 1, 100),
        ("adaptive_mild", 1, 100), ("adaptive_morphing", 1, 100),
        ("adaptive_floor", 1, 20), ("smooth_passes", 0, 50),
        ("key_passes", 0, 20), ("seed_limit", 1, 20),
        ("arc_on", 0, 1),
        ("flow_passes", 0, 50), ("flow_tempo_window", 5, 200),
        ("radio_similar", 1, 20), ("radio_per_similar", 1, 100),
        ("radio_server", 0, 100), ("radio_cluster_pool", 0, 2000),
        ("radio_second_hop_artists", 0, 10), ("radio_second_hop", 0, 10),
        ("radio_bridge_similar", 0, 10),
        ("radio_vector", 0, 500), ("radio_clap", 0, 500),
        ("mmr_lambda", 0.0, 1.0),
        ("wave_artist_cap", 1, 20), ("wave_genre_cap", 0, 50),
        ("wave_mood_cap", 0, 50), ("wave_cross_batch_cap", 0, 1)):
    _g2 = ("repeats" if _k in ("fatigue_days", "artist_cap")
           else "character" if _k in ("likes_threshold",) or _k.startswith("wave_")
           else "skips" if _k in ("behavior_window", "play_long_sec",
                                  "skip_early_sec", "skip_late_sec",
                                  "like_anchor_hours")
           else "playlists")
    _SCHEMA[(_g2, _k)] = ("int", _lo, _hi)
for _k, _lo, _hi in (
        ("novelty_extra", 0.0, 1.0), ("jitter", 0.0, 1.0),
        ("skip_weight", 0.0, 2.0), ("clap_weight", 0.0, 1.0),
        ("clap_max", 0.0, 1.0), ("key_weight", 0.0, 1.0),
        ("cluster_weight", 0.0, 1.0), ("lyrics_weight", 0.0, 1.0),
        ("time_max", 0.0, 1.0), ("arm_min", -1.0, 1.0),
        ("arm_max", -1.0, 1.0), ("assoc_weight", 0.0, 1.0),
        ("srv_starred", 0.0, 1.0), ("srv_rating", 0.0, 1.0),
        ("mood_arm_min", -1.0, 1.0), ("mood_arm_max", -1.0, 1.0),
        ("neg_weight", 0.0, 1.0), ("bonus_like", -1.0, 1.0),
        ("timbre_weight", 0.0, 1.0), ("knn_weight", 0.0, 1.0),
        ("anchor_weight", 0.0, 1.0), ("onboarding_like_weight", 0.0, 1.0),
        ("mood_profile_weight", 0.0, 1.0),
        ("era_weight", 0.0, 1.0), ("depth", -1.0, 1.0),
        ("bonus_replay", -1.0, 1.0), ("bonus_complete", -1.0, 1.0),
        ("bonus_play_long", -1.0, 1.0), ("penalty_abandon", -1.0, 1.0),
        ("penalty_skip_early", -1.0, 1.0), ("penalty_skip_late", -1.0, 1.0),
        ("bonus_like_artist", -1.0, 1.0), ("bonus_like_genre", -1.0, 1.0),
        ("bonus_like_vibe", -1.0, 1.0), ("penalty_skip_genre", -1.0, 1.0),
        ("genre_ban_skips", 1, 20), ("night_energy_max", 0.0, 1.0),
        ("sport_energy_min", 0.0, 1.0),         ("smooth_max_step", 0.01, 1.0),
        ("key_energy_max", 0.01, 1.0),
        ("flow_energy_max", 0.01, 1.0),
        ("flow_tempo_weight", 0.0, 1.0),
        ("flow_timbre_weight", 0.0, 1.0),
 ("arc_peak_pos", 0.05, 0.95),
        ("arc_release", 0.2, 1.0), ("seed_top_favorite", 0.0, 1.0),
        ("seed_recent_favorite", 0.0, 1.0), ("seed_top_unfamiliar", 0.0, 1.0),
        ("seed_recent_unfamiliar", 0.0, 1.0), ("seed_top_popular", 0.0, 1.0),
        ("seed_recent_popular", 0.0, 1.0), ("seed_top_default", 0.0, 1.0),
        ("seed_recent_default", 0.0, 1.0),
        ("seed_session_adaptive", 0.0, 1.0), ("seed_session_max", 0.0, 3.0),
        ("seed_anchor_decay_min", 5.0, 720.0),
        ("seed_anchor_decay_tracks", 2.0, 50.0)):
    if _k in ("bonus_like", "bonus_replay", "bonus_complete",
              "bonus_play_long", "penalty_abandon", "penalty_skip_early",
              "penalty_skip_late", "genre_ban_skips", "bonus_like_artist",
              "bonus_like_genre", "bonus_like_vibe", "penalty_skip_genre"):
        _g3 = "skips"
        _t3 = "int" if _k == "genre_ban_skips" else "float"
    elif _k in ("night_energy_max", "sport_energy_min", "smooth_max_step",
                "key_energy_max", "arc_peak_pos", "arc_release",
                "flow_energy_max", "flow_tempo_weight",
                "flow_timbre_weight") \
            or _k.startswith(("seed_", "adaptive")) \
            or _k in ("forgotten_days", "sport_bpm_min"):
        _g3 = "playlists"
        _t3 = "float"
    else:
        _g3 = "repeats" if _k == "novelty_extra" else "character"
        _t3 = "float"
    _SCHEMA[(_g3, _k)] = (_t3, _lo, _hi)
del _k, _g, _g2, _g3, _t3, _lo, _hi

# 0.5.16: группа collab (opt-in). bool/enum отдельно: _coerce понимает "bool".
_SCHEMA[("collab", "enabled")] = ("bool", None, None)
_SCHEMA[("collab", "min_users")] = ("int", 2, 50)
_SCHEMA[("collab", "min_weight")] = ("float", 0.0, 0.5)
_SCHEMA[("collab", "max_weight")] = ("float", 0.0, 0.5)

_WEIGHT_KEYS = ("audio", "genre", "artist", "behavior", "collab", "novelty")

# Кэш чтения (образец automation.py): скоринг дёргает тюнинг на каждый
# запрос волны, сессия к БД на каждый трек — дорого. Ключ кэша — user_id
# ("" = глобал), кап — чтобы память не росла на сотнях юзеров.
_TTL_SEC = 20.0
_CACHE_MAX = 200
_cache: dict[str, Any] = {"at": {}, "flags": {}}


def _coerce(kind: str, v: Any, lo: float | None, hi: float | None) -> Any:
    if kind == "bool":
        # Строки из JSON/формы не должны превращать "false"/"0" в True.
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "вкл")
        return bool(v)
    if kind == "int":
        iv = int(v)
        if lo is not None:
            iv = max(int(lo), iv)
        if hi is not None:
            iv = min(int(hi), iv)
        return iv
    if kind == "float":
        fv = float(v)
        if lo is not None:
            fv = max(float(lo), fv)
        if hi is not None:
            fv = min(float(hi), fv)
        return fv
    if kind in ("int_list", "float_list"):
        out = []
        for x in (v if isinstance(v, (list, tuple)) else []):
            try:
                n = int(x) if kind == "int_list" else float(x)
            except (TypeError, ValueError):
                continue
            if lo is not None:
                n = max(lo, n)
            if hi is not None:
                n = min(hi, n)
            out.append(n)
        return out
    return v


def _coerce_weights(v: Any) -> dict[str, float]:
    base = {"audio": 0.2, "genre": 0.2, "artist": 0.1,
            "behavior": 0.1, "collab": 0.2, "novelty": 0.1}
    if isinstance(v, dict):
        for k in _WEIGHT_KEYS:
            if k in v:
                try:
                    base[k] = min(1.0, max(0.0, float(v[k])))
                except (TypeError, ValueError):
                    pass
    return base


def invalidate_cache(user_id: str | None = None) -> None:
    """Сбросить кэш после записи — читатели увидят значения сразу.

    user_id=None = сбросить всё (глобал поменялся — инвалидируем всех,
    т.к. эффект каждого включает глобал).
    """
    if user_id is None:
        _cache["flags"] = {}
        _cache["at"] = {}
        return
    ck = _cache_key(user_id)
    _cache["flags"].pop(ck, None)
    _cache["at"].pop(ck, None)


def _apply_row(flags: dict[str, dict[str, Any]], value: Any,
               allow_auto: bool) -> None:
    """Влить одну строку БД поверх flags (только схема, с валидацией)."""
    if not isinstance(value, dict):
        return
    for group in list(flags):
        patch = value.get(group)
        if not isinstance(patch, dict):
            continue
        if group == "auto":
            if not allow_auto:
                continue
            for k in patch:
                if k in flags["auto"]:
                    flags["auto"][k] = bool(patch[k])
            continue
        for k, v in patch.items():
            spec = _SCHEMA.get((group, k))
            if spec is None:
                continue
            kind, lo, hi = spec
            if k in ("weights_cold", "weights_warm"):
                flags[group][k] = _coerce_weights(v)
                continue
            try:
                nv = _coerce(kind, v, lo, hi)
            except (TypeError, ValueError):
                continue
            # пустой список = мусор, а не значение — дефолт целее
            if isinstance(nv, list) and not nv:
                continue
            flags[group][k] = nv


def _read_row(db, key: str) -> Any:
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, key)
        return row.value if row is not None else None
    except Exception:
        return None


def _cache_key(user_id: str | None) -> str:
    return str(user_id or "").strip() or "-"


def _cached_get(user_id: str | None) -> dict[str, dict[str, Any]] | None:
    """Живой кэш тюнинга (None = протух/нет)."""
    import time as _time

    now = _time.time()
    ck = _cache_key(user_id)
    at = _cache["at"].get(ck, 0.0)
    if ck in _cache["flags"] and (now - float(at)) < _TTL_SEC:
        return _cache["flags"][ck]
    return None


def _cached_put(user_id: str | None, flags: dict[str, dict[str, Any]]) -> None:
    import time as _time

    now = _time.time()
    ck = _cache_key(user_id)
    _cache["flags"][ck] = flags
    _cache["at"][ck] = now
    if len(_cache["flags"]) > _CACHE_MAX:
        oldest = min(_cache["at"], key=lambda k: _cache["at"].get(k, 0.0))
        _cache["flags"].pop(oldest, None)
        _cache["at"].pop(oldest, None)


def get_all(db=None, user_id: str | None = None,
            use_cache: bool = True) -> dict[str, dict[str, Any]]:
    """Эффект для юзера: дефолты <- глобал <- per-user overlay.

    user_id=None = только глобал. Любая ошибка чтения -> дефолты
    (скоринг не должен падать из-за настроек).

    Чтение кэшируется на _TTL_SEC: тюнинг читается на КАЖДЫЙ запрос волны
    (и в API, и в авто-тюнере), а без кэша это были два чтения AppSetting
    на запрос. Кэш живёт 20 секунд, запись (set_flags/reset_flags) его
    сбрасывает — поэтому подкрутка видна сразу.
    """
    if use_cache:
        hit = _cached_get(user_id)
        if hit is not None:
            return deepcopy(hit)
    flags: dict[str, dict[str, Any]] = deepcopy(DEFAULTS)
    try:
        if db is None:
            from app.db.database import session_scope

            with session_scope() as _db:
                return get_all(_db, user_id, use_cache=use_cache)
        _apply_row(flags, _read_row(db, KEY), allow_auto=True)
        uk = _user_key(user_id)
        if uk:
            # auto-секция — только глобальная, из per-user её игнорим,
            # чтобы личный оверлей не включал/выключал мозг за всех.
            _apply_row(flags, _read_row(db, uk), allow_auto=False)
    except Exception:
        pass
    if use_cache:
        _cached_put(user_id, flags)
    return deepcopy(flags)


def get_group(group: str, db=None,
              user_id: str | None = None) -> dict[str, Any]:
    """Одна группа (repeats/character/skips/playlists/auto) для юзера."""
    if group not in DEFAULTS:
        return {}
    return get_all(db, user_id).get(group, {})


def warm_progress(real_likes: int | float, onboarding_likes: int | float,
                  character: dict[str, Any] | None = None,
                  db=None, user_id: str | None = None) -> dict[str, Any]:
    """0.5.17: плавный прогрев слушателя вместо ступеньки на likes_threshold.

    effective_likes = реальные лайки + onboarding_like_weight * лайки мастера;
    ramp = effective_likes / likes_threshold (0..1). На ramp=0 веса точно
    холодные, на ramp=1 — точно тёплые, между ними линейная смесь (wave._weights).
    character=None + db -> читает актуальный тюнинг из БД.
    """
    ch = character
    if ch is None:
        try:
            ch = (get_all(db, user_id).get("character") or {}) if db is not None else {}
        except Exception:
            ch = {}
    ch = ch if isinstance(ch, dict) else {}
    try:
        th = float(ch.get("likes_threshold", 50) or 50)
    except (TypeError, ValueError):
        th = 50.0
    th = max(1.0, th)
    try:
        ow = float(ch.get("onboarding_like_weight", 0.25))
    except (TypeError, ValueError):
        ow = 0.25
    ow = max(0.0, min(1.0, ow))
    try:
        real = max(0.0, float(real_likes or 0))
    except (TypeError, ValueError):
        real = 0.0
    try:
        onb = max(0.0, float(onboarding_likes or 0))
    except (TypeError, ValueError):
        onb = 0.0
    eff = real + ow * onb
    ramp = max(0.0, min(1.0, eff / th))
    stage = "cold" if ramp <= 0.05 else ("warm" if ramp >= 0.95 else "warming")
    return {
        "ramp": round(ramp, 4),
        "effective_likes": round(eff, 2),
        "real_likes": int(round(real)),
        "onboarding_likes": int(round(onb)),
        "threshold": int(round(th)),
        "onboarding_weight": round(ow, 3),
        "stage": stage,
    }


def is_auto(group: str, db=None) -> bool:
    """Включён ли авто-мозг на группу (R2.3/R3). Глобально. Дефолт False."""
    try:
        return bool(get_group("auto", db).get(group, False))
    except Exception:
        return False


def _clean_patch(patch: dict[str, Any], for_user: bool) -> dict[str, dict[str, Any]]:
    clean: dict[str, dict[str, Any]] = {}
    for group, sub in (patch or {}).items():
        if group not in DEFAULTS or not isinstance(sub, dict):
            continue
        if group == "auto":
            if for_user:
                continue
            for k, v in sub.items():
                if k in DEFAULTS["auto"]:
                    clean.setdefault(group, {})[k] = bool(v)
            continue
        for k, v in sub.items():
            spec = _SCHEMA.get((group, k))
            if spec is None:
                continue
            kind, lo, hi = spec
            try:
                if k in ("weights_cold", "weights_warm"):
                    clean.setdefault(group, {})[k] = _coerce_weights(v)
                else:
                    nv = _coerce(kind, v, lo, hi)
                    if isinstance(nv, list) and not nv:
                        continue
                    clean.setdefault(group, {})[k] = nv
            except (TypeError, ValueError):
                continue
    return clean


def set_flags(patch: dict[str, Any], db=None,
              user_id: str | None = None) -> dict[str, dict[str, Any]]:
    """Сохранить патч {group: {key: value}}.

    user_id=None -> глобал; иначе — per-user overlay (auto-секцию туда
    не пишем: она глобальная). В строке хранится только патч, не весь
    эффект — глобал и оверлей не смешиваются. Возвращает эффект для scope.
    """
    uk = _user_key(user_id)
    clean = _clean_patch(patch, for_user=bool(uk))
    if db is None:
        from app.db.database import session_scope

        with session_scope() as _db:
            return set_flags(clean, _db, user_id)
    from app.db.models import AppSetting

    row_key = uk or KEY
    row = db.get(AppSetting, row_key)
    if row is None:
        db.add(AppSetting(key=row_key, value=clean))
    else:
        base = dict(row.value) if isinstance(row.value, dict) else {}
        for group, sub in clean.items():
            prev = base.get(group)
            if isinstance(prev, dict):
                merged_sub = dict(prev)
                merged_sub.update(sub)
                base[group] = merged_sub
            else:
                base[group] = dict(sub)
        row.value = base
    db.commit()
    # Глобал входит в эффект каждого — при его смене сбрасываем весь кэш.
    invalidate_cache(None if not uk else user_id)
    return get_all(db, user_id)


def reset_flags(db=None, user_id: str | None = None,
                global_too: bool = False) -> dict[str, dict[str, Any]]:
    """Сброс к дефолтам: per-user overlay удаляется всегда; глобал —
    только при global_too=True. Возвращает эффект."""
    if db is None:
        from app.db.database import session_scope

        with session_scope() as _db:
            return reset_flags(_db, user_id, global_too)
    from app.db.models import AppSetting

    try:
        uk = _user_key(user_id)
        if uk:
            db.query(AppSetting).filter(AppSetting.key == uk).delete()
        if global_too or not uk:
            db.query(AppSetting).filter(AppSetting.key == KEY).delete()
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    invalidate_cache(None if global_too or not uk else user_id)
    return get_all(db, user_id)
