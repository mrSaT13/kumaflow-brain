"""0.5.20: авто-эксперимент adaptive-сидов волны (shadow → auto → kill-switch).

Идея. Adaptive-сиды (`seed_session_adaptive`) уже есть, но включать их
вручную и сравнивать «до/после» кнопками — не дело. Здесь лёгкий контур:

  * ``mode="off"``     — auto выключен (поведение как раньше; ручной
                         seed_session_adaptive=1 всё равно работает);
  * ``mode="shadow"``  — сессии делятся 50/50 по хэшу, вариант пишется в
                         фидбек, но волна ВСЕГДА идёт legacy (shadow-variant
                         = 1 не влияет на выдачу) — набираем статистику;
  * ``mode="active"``  — победитель (или 50/50-сплит, пока победителя нет)
                         реально применяется к сессии.

Ручной override (``force=0|1`` в конфиге эксперимента или
``seed_session_adaptive=1`` в тюнинге) всегда главнее auto. Kill-switch:
``mode="off"`` или ``force=0`` — мгновенно возвращают legacy.

Авто-решение принимает ``auto_tick`` (раз в ~5 минут из фонового потока):
сравнивает онлайн-метрики по вариантам из RecommendationFeedback
(``settings_snapshot._adaptive``). Пока в каждом варианте меньше MIN_BATCHES
размеченных батчей — ничего не переключает. При деградации активного
варианта — ставит mode="shadow", пишет уведомление (колокол Brain).
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime
from typing import Any

from app.core.logging import get_logger

logger = get_logger("wave_experiment")

KEY = "wave_adaptive_experiment"
DEFAULTS: dict[str, Any] = {
    "mode": "off",          # off | shadow | active
    "force": None,          # None | 0 | 1 — ручной override поверх auto
    "winner": None,         # None (50/50) | 0 | 1 — победитель auto в active
    "winner_auc": 0.0,      # пик early_skip_auc победителя (для детекта деградации)
    "p": 0.5,               # доля adaptive в active, пока winner не выбран
    "updated_at": None,
    "last_eval": None,      # последние метрики по вариантам
    "last_decision": None,  # что решил auto_tick
}

MIN_BATCHES = 10            # минимум размеченных батчей в каждом варианте
MIN_MARGIN_AUC = 0.03       # минимальный перевес early_skip_auc для решения
MIN_MARGIN_NDCG = 0.01      # ...или nDCG@10
DEGRADE_DROP_AUC = 0.06     # падение early_skip_auc ниже сохранённого уровня
DEGRADE_RATIO_AUC = 0.75    # или ниже 0.75 от пика активного варианта
_TICK_EVERY_SEC = 300.0
_last_tick: dict[str, float] = {"at": 0.0}


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _load(db) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, KEY)
        if row is not None and isinstance(row.value, dict):
            for k in DEFAULTS:
                if k in row.value:
                    cfg[k] = row.value[k]
    except Exception:
        pass
    return cfg


def _save(db, cfg: dict[str, Any]) -> None:
    from app.db.models import AppSetting

    val = {k: cfg.get(k, DEFAULTS.get(k)) for k in DEFAULTS}
    val["updated_at"] = _now()
    row = db.get(AppSetting, KEY)
    if row is None:
        row = AppSetting(key=KEY, value=val)
        db.add(row)
    else:
        row.value = val
    db.commit()


def get_config(db) -> dict[str, Any]:
    return _load(db)


def set_config(db, patch: dict | None) -> dict[str, Any]:
    """Обновить конфиг эксперимента (валидирует поля)."""
    cfg = _load(db)
    patch = dict(patch or {})
    if "mode" in patch:
        mode = str(patch.get("mode") or "off").strip().lower()
        if mode not in ("off", "shadow", "active"):
            raise ValueError("mode должен быть off | shadow | active")
        cfg["mode"] = mode
    if "force" in patch:
        f = patch.get("force")
        if f in (None, "", "none", "auto"):
            cfg["force"] = None
        else:
            try:
                fi = int(f)
            except (TypeError, ValueError):
                raise ValueError("force должен быть null | 0 | 1")
            if fi not in (0, 1):
                raise ValueError("force должен быть null | 0 | 1")
            cfg["force"] = fi
    if "winner" in patch:
        w = patch.get("winner")
        if w in (None, "", "none"):
            cfg["winner"] = None
        else:
            try:
                wi = int(w)
            except (TypeError, ValueError):
                raise ValueError("winner должен быть null | 0 | 1")
            if wi not in (0, 1):
                raise ValueError("winner должен быть null | 0 | 1")
            cfg["winner"] = wi
    if "p" in patch:
        try:
            p = float(patch.get("p"))
        except (TypeError, ValueError):
            raise ValueError("p должен быть числом 0..1")
        cfg["p"] = max(0.0, min(1.0, p))
    # Явный kill-switch: mode=off сбрасывает auto-победителя, но не force.
    if cfg["mode"] == "off" and "winner" not in patch:
        cfg["winner"] = None
    _save(db, cfg)
    return cfg


def _bucket(user_id: str, session_key: str) -> int:
    raw = f"{user_id}:{session_key}".encode("utf-8", "ignore")
    return hashlib.sha1(raw).digest()[0] & 1


def choose(db, user_id: str, session_key: str = "", *,
           override: bool | None = None, manual: bool = False) -> dict[str, Any]:
    """Решить для конкретного запроса волны: включать ли adaptive-сиды.

    Возвращает {adaptive_on, variant, mode, source}. Никогда не бросает
    исключений наружу (при любой проблеме — legacy, как раньше).
    """
    try:
        cfg = _load(db)
        mode = str(cfg.get("mode") or "off")
        force = cfg.get("force")
        # 1) явный per-request override (тесты/API/кнопка «проверить вручную»)
        if override is not None:
            v = 1 if bool(override) else 0
            return {"adaptive_on": bool(v), "variant": v, "mode": mode, "source": "override"}
        # 2) ручной тумблер seed_session_adaptive=1 — главнее auto
        if manual:
            return {"adaptive_on": True, "variant": 1, "mode": mode, "source": "manual"}
        # 3) ручной force в конфиге эксперимента (0 = принудительно legacy)
        if force in (0, 1):
            v = int(force)
            return {"adaptive_on": bool(v), "variant": v, "mode": mode, "source": "force"}
        if mode == "off":
            return {"adaptive_on": False, "variant": 0, "mode": "off", "source": "off"}
        variant = _bucket(str(user_id or ""), str(session_key or ""))
        if mode == "shadow":
            # shadow: вариант только пишется в фидбек, выдача — legacy
            return {"adaptive_on": False, "variant": variant, "mode": "shadow",
                    "source": "shadow"}
        # active: победитель или 50/50-сплит по p
        winner = cfg.get("winner")
        if winner in (0, 1):
            w = int(winner)
            return {"adaptive_on": bool(w), "variant": w, "mode": "active",
                    "source": "active_winner"}
        try:
            p = float(cfg.get("p", 0.5))
        except (TypeError, ValueError):
            p = 0.5
        if p <= 0.0:
            return {"adaptive_on": False, "variant": 0, "mode": "active",
                    "source": "active_split"}
        if p >= 1.0:
            return {"adaptive_on": True, "variant": 1, "mode": "active",
                    "source": "active_split"}
        # p задаёт долю adaptive; при p=0.5 это честный хэш-сплит 50/50
        raw = hashlib.sha1(f"{user_id}:{session_key}".encode("utf-8", "ignore")).digest()
        u = int.from_bytes(raw[:4], "big") / float(1 << 32)
        v = 1 if u < p else 0
        return {"adaptive_on": bool(v), "variant": v, "mode": "active",
                "source": "active_split"}
    except Exception as e:  # noqa: BLE001
        logger.warning("wave_experiment.choose failed: {}", e)
        return {"adaptive_on": False, "variant": 0, "mode": "off", "source": "error"}


def feedback_fields(choice: dict | None) -> dict[str, Any]:
    """Что дописать в settings_snapshot RecommendationFeedback."""
    ch = choice or {}
    return {
        "_adaptive": 1 if ch.get("adaptive_on") else 0,
        "_adaptive_variant": int(ch.get("variant") or 0),
        "_experiment": str(ch.get("source") or "off"),
    }


def collect_split(db, *, days: int = 14, limit: int = 50000) -> dict[str, Any]:
    """Row-level сбор метрик по вариантам (для тестов/auto_tick)."""
    from datetime import timedelta

    from app.db.models import RecommendationFeedback as RF
    from app.verify_wave_eval import _batch_key, compute_metrics

    cutoff = datetime.utcnow() - timedelta(days=max(1, int(days)))
    q = (db.query(RF.user_id, RF.batch_id, RF.radio_session_id, RF.session_id,
                  RF.served_at, RF.rendered_position, RF.rank, RF.outcome,
                  RF.settings_snapshot)
         .filter(RF.source == "wave", RF.served_at >= cutoff))
    raw = q.order_by(RF.served_at.desc()).limit(max(1, int(limit))).all()
    arms: dict[str, list[dict]] = {"0": [], "1": [], "unknown": []}
    for r in raw:
        snap = r.settings_snapshot if isinstance(r.settings_snapshot, dict) else {}
        if "_adaptive" in snap:
            arm = "1" if int(snap.get("_adaptive") or 0) else "0"
        else:
            arm = "unknown"
        pos = r.rendered_position if r.rendered_position is not None else (
            r.rank if r.rank is not None else 10**6)
        arms[arm].append({
            "batch": _batch_key(r),
            "pos": int(pos),
            "outcome": str(r.outcome or ""),
        })
    out = {
        "days": int(days),
        "rows": len(raw),
        "arms": {k: compute_metrics(v) for k, v in arms.items() if v},
    }
    return out


def _better_arm(a: dict, b: dict) -> tuple[int | None, dict]:
    """Кто из вариантов 0/1 лучше по онлайн-метрикам (None — неясно)."""
    ma = (a or {}).get("arms", {}).get("1") or {}
    mb = (a or {}).get("arms", {}).get("0") or {}
    ba = int(ma.get("batches_with_positives") or 0)
    bb = int(mb.get("batches_with_positives") or 0)
    info = {"batches_adaptive": ba, "batches_legacy": bb,
            "ndcg_adaptive": ma.get("ndcg_at_10"), "ndcg_legacy": mb.get("ndcg_at_10"),
            "auc_adaptive": ma.get("early_skip_auc"), "auc_legacy": mb.get("early_skip_auc")}
    if ba < MIN_BATCHES or bb < MIN_BATCHES:
        return None, {**info, "reason": "мало данных (нужно ≥%d батчей на вариант)" % MIN_BATCHES}
    na, nb = float(ma.get("ndcg_at_10") or 0.0), float(mb.get("ndcg_at_10") or 0.0)
    aa, ab = ma.get("early_skip_auc"), mb.get("early_skip_auc")
    if aa is not None and ab is not None:
        d_auc = float(aa) - float(ab)
        if abs(d_auc) >= MIN_MARGIN_AUC and (na - nb) * (1 if d_auc > 0 else -1) >= -0.02:
            return (1 if d_auc > 0 else 0), {**info, "reason": "early_skip_auc diff %.4f" % d_auc}
    if abs(na - nb) >= MIN_MARGIN_NDCG:
        return (1 if na > nb else 0), {**info, "reason": "nDCG@10 diff %.4f" % (na - nb)}
    return None, {**info, "reason": "разница в пределах шума"}


def auto_tick(db, *, force: bool = False, days: int = 14) -> dict[str, Any]:
    """Авто-решение по эксперименту. Вызывается фоновым потоком раз в 5 минут."""
    now = time.time()
    if not force and (now - float(_last_tick.get("at") or 0.0)) < _TICK_EVERY_SEC:
        return {"ok": True, "skipped": True}
    _last_tick["at"] = now
    try:
        cfg = _load(db)
        if str(cfg.get("mode") or "off") == "off":
            return {"ok": True, "skipped": True, "reason": "off"}
        ev = collect_split(db, days=days)
        cfg["last_eval"] = {"at": _now(), **ev}
        decision: dict[str, Any] = {"at": _now(), "action": "none"}
        if str(cfg.get("mode")) == "shadow":
            better, info = _better_arm(ev, cfg)
            decision.update(info)
            if better in (0, 1):
                cfg["winner"] = int(better)
                cfg["mode"] = "active"
                decision.update({"action": "promote", "winner": int(better)})
                logger.info("wave_experiment: shadow → active, победитель {}", better)
        elif str(cfg.get("mode")) == "active":
            # Деградация уже выбранного победителя: сравниваем его текущий
            # AUC с пиком/прошлым уровнем, и если упал — пауза (shadow) + алерт.
            winner = cfg.get("winner")
            if winner in (0, 1):
                arm = ev.get("arms", {}).get(str(int(winner))) or {}
                auc_now = arm.get("early_skip_auc")
                prev_peak = float((cfg.get("winner_auc") or 0.0))
                if auc_now is not None and prev_peak <= 0.0:
                    # первый замер после ручного/старого winner — запоминаем пик
                    cfg["winner_auc"] = float(auc_now)
                elif auc_now is not None:
                    cur = float(auc_now)
                    if cur > prev_peak:
                        cfg["winner_auc"] = cur
                    elif prev_peak > 0 and cur < prev_peak - DEGRADE_DROP_AUC and \
                            cur < prev_peak * DEGRADE_RATIO_AUC:
                        cfg["mode"] = "shadow"
                        cfg["winner"] = None
                        cfg["winner_auc"] = 0.0
                        decision.update({"action": "degrade_pause", "winner": int(winner),
                                         "auc_now": cur, "auc_peak": prev_peak})
                        try:
                            from app.services import notify as _notify

                            _notify.notify(
                                db, "warning", "Волна: adaptive-режим приостановлен",
                                f"early-skip AUC варианта {winner} упал: {prev_peak:.3f} → {cur:.3f}. "
                                "Авто-эксперимент переведён в shadow; ручной режим не тронут.",
                                link="/settings")
                        except Exception:
                            pass
            else:
                better, info = _better_arm(ev, cfg)
                decision.update(info)
                if better in (0, 1):
                    cfg["winner"] = int(better)
                    cfg["winner_auc"] = ((ev.get("arms", {}).get(str(int(better))) or {})
                                         .get("early_skip_auc") or 0.0)
                    decision.update({"action": "pick_winner", "winner": int(better)})
        if decision.get("action") == "none" and cfg.get("mode") == "active" and cfg.get("winner") is None:
            better, info = _better_arm(ev, cfg)
            decision.update(info)
            if better in (0, 1):
                cfg["winner"] = int(better)
                cfg["winner_auc"] = ((ev.get("arms", {}).get(str(int(better))) or {})
                                     .get("early_skip_auc") or 0.0)
                decision.update({"action": "pick_winner", "winner": int(better)})
        cfg["last_decision"] = decision
        _save(db, cfg)
        return {"ok": True, **decision}
    except Exception as e:  # noqa: BLE001
        logger.warning("wave_experiment.auto_tick failed: {}", e)
        return {"ok": False, "error": str(e)[:200]}


def status(db) -> dict[str, Any]:
    cfg = _load(db)
    try:
        from app.services import rec_tuning as _rt

        tun = _rt.get_all(db)
        manual = bool(int((tun.get("playlists") or {}).get("seed_session_adaptive", 0) or 0))
    except Exception:
        manual = False
    return {
        "ok": True,
        "config": cfg,
        "manual_seed_session_adaptive": manual,
        "kill_switch": "mode=off или force=0 — мгновенно legacy; ручной seed_session_adaptive=1 главнее auto",
        "min_batches_per_arm": MIN_BATCHES,
    }
