"""Обученный ранкер поверх эвристического скора волны (GBDT на rec_feedback).

Данные УЖЕ собираются: RecommendationFeedback хранит показ (score = сырой
скор, score_breakdown = 26 компонентов скора, settings_snapshot) и исход
(outcome: early_skip / completed / liked / ...). Это готовые обучающие пары —
не хватает только модели, которая на них учится.

Модель: HistGradientBoostingClassifier из scikit-learn (УЖЕ в requirements,
новых зависимостей нет). Предсказывает P(ранний скип) по компонентам скора;
итоговый скор = score_raw - weight * P(skip). Эвристика остаётся и как
признак, и как фолбэк — это надстройка, а не замена (паттерн skip_model.py).

Защита от мусорной модели:
  * минимум MIN_ROWS размеченных строк и MIN_POS ранних скипов;
  * честный временной сплит: train = старые 80%, holdout = свежие 20%;
  * если AUC на holdout < MIN_AUC — модель НЕ активируется (пишем причину);
  * TTL-кэш модели + отрицательный кэш (не строим датасет на каждый запрос);
  * вес по умолчанию 0.0 — включается явно флагом AppSetting 'ranker'.

Важно: обучение идёт в ФОНОВОМ потоке. Запрос /continue никогда не ждёт
скоринг/фит — пока модель не готова, работает эвристика. Метрики —
в AppSetting['ranker_model'] (видно в админке).

Переобучение: лениво по TTL (6 ч) при первом использовании или force=True
из веб-панели/крона.
"""
from __future__ import annotations

import math
import os
import threading
import time

MODEL_TTL_SEC = 6 * 3600
NEG_TTL_SEC = 600
MIN_ROWS = 1500
MIN_POS = 150
MIN_AUC = 0.55
# Свежих строк для обучения. 40k достаточно для GBDT и заметно легче для
# 8-гигабайтной машины, чем 80k. Можно поднять через env.
DATASET_LIMIT = int(os.environ.get("RANKER_DATASET_LIMIT", "40000"))

# Компоненты скора из wave.score_candidates (ключи comp-словаря).
COMP_KEYS = (
    "audio", "genre", "artist", "behavior", "collab", "novelty",
    "key", "cluster", "lyrics", "neg", "srv", "time", "arm", "assoc",
    "clap", "timbre", "knn", "skip", "anchor", "mood_arm", "mood_pen",
    "mood_fit", "mood_dist", "era", "depth", "mood_prof",
)

_cache: dict = {"pipe": None, "at": 0.0, "none_at": 0.0, "metrics": None,
                "training": False}
_cache_lock = threading.RLock()
_train_lock = threading.Lock()
_flags_cache: dict = {"at": 0.0, "val": None}

DEFAULT_FLAGS = {"enabled": False, "weight": 0.25}


# ---------------------------------------------------------------------------
# Флаги
# ---------------------------------------------------------------------------

def get_flags(db=None) -> dict:
    now = time.monotonic()
    if _flags_cache["val"] is not None and now - _flags_cache["at"] < 30:
        return _flags_cache["val"]
    val = dict(DEFAULT_FLAGS)
    try:
        if os.environ.get("RANKER_ENABLED", "").strip() in ("1", "true", "yes"):
            val["enabled"] = True
    except Exception:
        pass
    try:
        from app.db.models import AppSetting
        if db is not None:
            row = db.query(AppSetting).filter(AppSetting.key == "ranker").first()
        else:
            from app.db.database import session_scope
            with session_scope() as s:
                row = s.query(AppSetting).filter(AppSetting.key == "ranker").first()
        if row is not None and isinstance(row.value, dict):
            for k in DEFAULT_FLAGS:
                if k in row.value:
                    val[k] = row.value[k]
    except Exception:
        pass
    try:
        val["enabled"] = bool(val.get("enabled"))
        val["weight"] = min(max(float(val["weight"]), 0.0), 0.6)
    except Exception:
        val["weight"] = DEFAULT_FLAGS["weight"]
    _flags_cache["at"] = now
    _flags_cache["val"] = val
    return val


def set_flags(db, patch: dict) -> dict:
    from app.db.models import AppSetting
    cur = dict(DEFAULT_FLAGS)
    row = db.query(AppSetting).filter(AppSetting.key == "ranker").first()
    if row is not None and isinstance(row.value, dict):
        cur.update(row.value)
    for k, v in (patch or {}).items():
        if k in DEFAULT_FLAGS:
            cur[k] = v
    # 0.5.17.2: нельзя включить ранкер без обученной модели. Иначе первый же
    # запрос волны запускал обучение в фоне (CPU/БД) и мобильный клиент с
    # коротким таймаутом молча уходил в локальную волну.
    _want_enable = bool(cur.get("enabled"))
    _was_enabled = False
    if row is not None and isinstance(row.value, dict):
        _was_enabled = bool(row.value.get("enabled"))
    if _want_enable and not _was_enabled and not _model_ready(db):
        raise ValueError(
            "ranker model is not trained yet — нажмите «Переобучить сейчас» "
            "и дождитесь готовности модели")
    if row is None:
        db.add(AppSetting(key="ranker", value=cur))
    else:
        row.value = cur
    db.commit()
    _flags_cache["val"] = None
    return cur


# ---------------------------------------------------------------------------
# Признаки и датасет
# ---------------------------------------------------------------------------

def _hour_features(hour: int) -> tuple[float, float, float]:
    h = int(hour) % 24
    return (math.sin(2 * math.pi * h / 24.0),
            math.cos(2 * math.pi * h / 24.0),
            1.0 if (h >= 22 or h <= 5) else 0.0)


def _features(comp: dict | None, score, hour: int) -> list[float]:
    comp = comp if isinstance(comp, dict) else {}
    vec = []
    for k in COMP_KEYS:
        try:
            v = float(comp.get(k, 0.0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        vec.append(min(max(v, -3.0), 3.0))
    try:
        vec.append(float(score) if score is not None else 0.0)
    except (TypeError, ValueError):
        vec.append(0.0)
    vec.extend(_hour_features(hour))
    return vec


def _label(outcome: str | None, position_sec, listened_seconds) -> int | None:
    o = (outcome or "").strip().lower()
    if o == "early_skip":
        return 1
    if o == "disliked":
        return 1
    if o == "skipped":
        try:
            if position_sec is not None and float(position_sec) < 30:
                return 1
        except (TypeError, ValueError):
            pass
        return None
    if o in ("completed", "liked"):
        return 0
    if o == "played":
        try:
            lv = listened_seconds if listened_seconds is not None else position_sec
            if lv is not None and float(lv) >= 180:
                return 0
        except (TypeError, ValueError):
            pass
    return None  # abandon / короткие play — цензура, не размечаем


def build_dataset(db) -> tuple[list[list[float]], list[int], list]:
    """Строки из RecommendationFeedback с исходом и компонентами скора.

    Берём САМЫЕ СВЕЖИЕ DATASET_LIMIT строк, затем разворачиваем в
    хронологический порядок — так временной сплит остаётся честным, а модель
    учится на актуальном поведении, а не на древней истории.
    """
    from app.db.models import RecommendationFeedback as RF
    rows = db.query(
        RF.outcome, RF.position_sec, RF.listened_seconds, RF.served_at,
        RF.score, RF.score_breakdown,
    ).filter(
        RF.outcome.isnot(None),
        RF.score_breakdown.isnot(None),
    ).order_by(RF.served_at.desc()).limit(DATASET_LIMIT).all()
    rows.reverse()
    X: list[list[float]] = []
    y: list[int] = []
    times = []
    for outcome, position_sec, listened_seconds, served_at, score, breakdown in rows:
        lab = _label(outcome, position_sec, listened_seconds)
        if lab is None:
            continue
        hour = 12
        try:
            if served_at is not None:
                hour = int(served_at.hour)
        except Exception:
            pass
        X.append(_features(breakdown, score, hour))
        y.append(lab)
        times.append(served_at)
    return X, y, times


# ---------------------------------------------------------------------------
# Обучение
# ---------------------------------------------------------------------------

def train(X: list[list[float]], y: list[int]) -> dict | None:
    n = len(y)
    pos = sum(y)
    if n < MIN_ROWS or pos < MIN_POS or (n - pos) < MIN_POS:
        return None
    try:
        import numpy as np
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.metrics import roc_auc_score
    except Exception:
        return None
    # Временной сплит: старые 80% — train, свежие 20% — holdout.
    cut = int(n * 0.8)
    Xa = np.asarray(X, dtype=np.float32)
    ya = np.asarray(y, dtype=np.int32)
    Xtr, ytr = Xa[:cut], ya[:cut]
    Xte, yte = Xa[cut:], ya[cut:]
    if len(set(ytr.tolist())) < 2 or len(set(yte.tolist())) < 2:
        return None
    clf = HistGradientBoostingClassifier(
        max_iter=250, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=40, l2_regularization=1.0,
        early_stopping=True, validation_fraction=0.15,
        n_iter_no_change=20, random_state=42)
    clf.fit(Xtr, ytr)
    auc = float(roc_auc_score(yte, clf.predict_proba(Xte)[:, 1]))
    if auc < MIN_AUC:
        return {"rejected": True, "auc_holdout": auc, "n": n, "pos": pos}
    return {"pipe": clf, "n": n, "pos": pos, "auc_holdout": auc,
            "rejected": False}


def _metrics_row(db):
    from app.db.models import AppSetting
    return db.query(AppSetting).filter(
        AppSetting.key == "ranker_model").first()


def _save_metrics(db, metrics: dict) -> None:
    try:
        row = _metrics_row(db)
        val = dict(metrics or {})
        val["updated_at"] = time.time()
        if row is None:
            from app.db.models import AppSetting
            db.add(AppSetting(key="ranker_model", value=val))
        else:
            row.value = val
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


MODEL_BLOB_KEY = "ranker_model_blob"


def _blob_row(db):
    from app.db.models import AppSetting
    return db.query(AppSetting).filter(
        AppSetting.key == MODEL_BLOB_KEY).first()


def _save_model_blob(db, pipe) -> bool:
    """0.5.17.2: сериализованная модель в AppSetting — общая для всех
    uvicorn-воркеров и переживает рестарт (иначе каждый воркер обучался
    заново при первом запросе и грузил CPU)."""
    try:
        import base64
        import pickle
        raw = base64.b64encode(pickle.dumps(pipe, protocol=4)).decode("ascii")
        row = _blob_row(db)
        val = {"blob": raw, "updated_at": time.time()}
        if row is None:
            from app.db.models import AppSetting
            db.add(AppSetting(key=MODEL_BLOB_KEY, value=val))
        else:
            row.value = val
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


def _load_model_blob(db):
    try:
        row = _blob_row(db)
        if row is None or not isinstance(row.value, dict):
            return None
        raw = str(row.value.get("blob") or "")
        if not raw:
            return None
        import base64
        import pickle
        return pickle.loads(base64.b64decode(raw.encode("ascii")))
    except Exception:
        return None


def _has_model_blob(db) -> bool:
    # Только existence-запрос по ключу: не тянем многомегабайтный JSON модели
    # на каждый GET /heavy (иначе статус тормозит).
    try:
        from app.db.models import AppSetting
        return db.query(AppSetting.key).filter(
            AppSetting.key == MODEL_BLOB_KEY).first() is not None
    except Exception:
        return False


def _model_ready(db) -> bool:
    with _cache_lock:
        if _cache["pipe"] is not None:
            return True
    try:
        return _has_model_blob(db)
    except Exception:
        return False


def _train_bg() -> None:
    """Фоновое обучение: один скан → фит → запись метрик. Не держит коннект
    БД во время sklearn-фита (иначе DB_IDLE_IN_TX_TIMEOUT может убить сессию)."""
    try:
        from app.db.database import session_scope
        with session_scope() as db:
            X, y, _ = build_dataset(db)
        res = train(X, y)
        now = time.monotonic()
        with _cache_lock:
            if res is not None and not res.get("rejected"):
                _cache["pipe"] = res["pipe"]
                _cache["at"] = now
                _cache["none_at"] = 0.0
            elif _cache["pipe"] is not None:
                # Держим старую модель до следующей попытки, но не чаще TTL.
                _cache["at"] = now
                _cache["none_at"] = 0.0
            else:
                _cache["pipe"] = None
                _cache["at"] = 0.0
                _cache["none_at"] = now
            _cache["training"] = False
        with session_scope() as db:
            if res is None:
                _save_metrics(db, {
                    "active": False,
                    "reason": "need %d rows / %d positive" % (MIN_ROWS, MIN_POS),
                    "n": len(y), "pos": sum(y)})
            elif res.get("rejected"):
                _save_metrics(db, {
                    "active": False,
                    "reason": "holdout AUC %.3f < %.2f" % (
                        res["auc_holdout"], MIN_AUC),
                    "n": res["n"], "pos": res["pos"],
                    "auc_holdout": res["auc_holdout"]})
            else:
                _save_metrics(db, {
                    "active": True, "n": res["n"], "pos": res["pos"],
                    "auc_holdout": res["auc_holdout"]})
                _save_model_blob(db, res["pipe"])
    except Exception:
        with _cache_lock:
            _cache["training"] = False
            if _cache["pipe"] is None:
                _cache["none_at"] = time.monotonic()


def _start_training() -> bool:
    with _cache_lock:
        if _cache["training"]:
            return False
        _cache["training"] = True
    threading.Thread(target=_train_bg, daemon=True, name="ranker-train").start()
    return True


def get_model(db=None, force: bool = False, allow_train: bool = True):
    """Модель или None. В request-пути (allow_train=False) НИКОГДА не
    запускает обучение: только память/общий blob из БД.

    Модель хранится в AppSetting `ranker_model_blob` (pickle+base64), поэтому
    все воркеры видят одну обученную модель, а рестарт не требует переобучения.
    """
    now = time.monotonic()
    with _cache_lock:
        pipe = _cache["pipe"]
        if not force and pipe is not None and now - _cache["at"] < MODEL_TTL_SEC:
            return pipe
        if _cache["training"]:
            return pipe
    loaded = None
    try:
        if db is not None:
            loaded = _load_model_blob(db)
        else:
            from app.db.database import session_scope
            with session_scope() as s:
                loaded = _load_model_blob(s)
    except Exception:
        loaded = None
    if loaded is not None:
        with _cache_lock:
            _cache["pipe"] = loaded
            _cache["at"] = now
            _cache["none_at"] = 0.0
        return loaded
    with _cache_lock:
        if _cache["training"]:
            return _cache["pipe"]
        if not allow_train:
            return _cache["pipe"]
        if _cache["pipe"] is None and now - _cache["none_at"] < NEG_TTL_SEC:
            return None
    _start_training()
    return None

def train_now() -> bool:
    """Ручной запуск переобучения из веб-панели/крона. Не блокирует."""
    return _start_training()


# ---------------------------------------------------------------------------
# Применение к ранжированному списку (хук в wave.wave_continue)
# ---------------------------------------------------------------------------

def apply(db, user_id: str, ranked: list[dict]) -> list[dict]:
    """Надстройка над эвристикой: score_raw -= weight * P(early_skip).

    Выключено / нет модели / weight=0 -> возвращает список КАК ЕСТЬ.
    Никогда не бросает. Провенанс: comp['ranker_skip'] попадает в
    score_breakdown -> видно в разборах и в следующем цикле обучения.
    """
    try:
        flags = get_flags(db)
        if not flags.get("enabled") or float(flags.get("weight") or 0) <= 0:
            return ranked
        if not ranked:
            return ranked
        # 0.5.17.2: запрос волны не запускает обучение (только память/blob).
        pipe = get_model(db, allow_train=False)
        if pipe is None:
            return ranked
        import numpy as np
        try:
            from app.core.time import local_hour
            hour = int(local_hour())
        except Exception:
            from datetime import datetime
            hour = datetime.now().hour
        X = np.asarray([
            _features(r.get("comp"),
                      r.get("score_raw") if r.get("score_raw") is not None
                      else r.get("score"), hour)
            for r in ranked], dtype=np.float32)
        p = pipe.predict_proba(X)[:, 1]
        w = float(flags["weight"])
        for r, pi in zip(ranked, p):
            base = r.get("score_raw")
            if base is None:
                base = r.get("score") or 0.0
            r["score_raw"] = round(float(base) - w * float(pi), 4)
            comp = r.get("comp")
            if isinstance(comp, dict):
                comp["ranker_skip"] = round(float(pi), 3)
        ranked.sort(key=lambda x: (x.get("score_raw")
                                   if x.get("score_raw") is not None
                                   else x.get("score") or 0.0), reverse=True)
        return ranked
    except Exception:
        return ranked


def status(db) -> dict:
    try:
        row = _metrics_row(db)
        with _cache_lock:
            training = bool(_cache["training"])
            has_model = _cache["pipe"] is not None
        return {"flags": get_flags(db),
                "metrics": row.value if row is not None else None,
                "training": training,
                "model_in_memory": has_model,
                "model_trained": bool(has_model or _model_ready(db))}
    except Exception:
        return {"flags": get_flags(db), "metrics": None,
                "training": False, "model_in_memory": False,
                "model_trained": False}
