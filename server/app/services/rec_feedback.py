"""Метрики рекомендаций: что система предлагала и что из этого вышло.

Зачем эта таблица. События прослушивания (PlayEvent) уже пишутся, но в них нет
двух вещей: что трек показал МОЗГ (а не нашли вручную) и с какой уверенностью
предложил. Из-за этого оценить, стал ли волна лучше, нечем — все треки в
истории выглядят одинаково, и правку скоринга приходится проверять на глаз.

Схема: строка = один показ. Сначала заполняется served_* (источник, причина,
score, позиция), затем, когда приходит событие от клиента, — outcome_*.
outcome остаётся None, если сигнала не было (показали, но не играли).

Порог раннего скипа — 30 секунд. Взят не «с потолка»: это тот же порог, что уже
используется в taste.py при подсчёте early_skips, иначе две метрики в проекте
считали бы одно и то же по-разному.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

# Порог «прослушал, но не зашло».
EARLY_SKIP_SEC = 30
# Дослушал, если вышло не меньше этой доли трека.
COMPLETE_RATIO = 0.7
# Показ считается свежим, пока не прошло столько часов: трек мог попасть в
# волну, а событие пришло через сутки.
OPEN_PENDING_HOURS = 24
# Хранить ли закрытые записи дольше года.
RETENTION_DAYS = 400

SOURCES = ("wave", "daily", "smart", "weekly", "ai", "discovery", "manual")


def _utcnow() -> datetime:
    from app.core.time import utcnow

    return utcnow()


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def classify_outcome(
    action: str,
    position_sec: int | None,
    duration_sec: int | None,
    listened_seconds: float | None = None,
) -> str:
    """Превратить событие плеера в исход рекомендации.

    action: play|complete|skip|replay|seek_back|abandon (+ отдельно like/dislike).
    `listened_seconds`, when supplied, is more accurate than integer `position_sec`.
    """
    a = (action or "").strip().lower()
    if a in ("like", "favorite"):
        return "liked"
    if a in ("dislike", "ban"):
        return "disliked"
    listened_value = listened_seconds if listened_seconds is not None else position_sec
    try:
        pos = max(0, int(float(listened_value or 0)))
    except (TypeError, ValueError):
        pos = 0
    try:
        dur = max(0, int(float(duration_sec or 0)))
    except (TypeError, ValueError):
        dur = 0
    if a == "complete":
        return "completed"
    if a == "abandon":
        return "abandoned"
    if a in ("skip", "seek_back"):
        if pos < EARLY_SKIP_SEC:
            return "early_skip"
        return "skipped"
    # play / replay
    if dur > 0 and pos >= int(dur * COMPLETE_RATIO):
        return "completed"
    return "played"


def mark_served(
    db,
    user_id: str,
    tracks: list[dict[str, Any]],
    source: str,
    limit: int = 100,
    session_id: str | None = None,
    radio_session_id: str | None = None,
    batch_id: str | None = None,
    sequence: Any = None,
    event_id: str | None = None,
    play_id: str | None = None,
    rendered_position: int | None = None,
    score_breakdown: dict | None = None,
    settings_snapshot: dict | None = None,
    rebuild_reason: str | None = None,
    change_reason: str | None = None,
    id_for_from: str | None = None,
    card_id: str | None = None,
) -> int:
    """Записать факт выдачи треков. Возвращает число новых записей.

    Дедуп: если трек уже показан недавно и по нему ещё нет сигнала, повторную
    запись не делаем. Иначе волна, которую дёргают каждые 10 секунд, насыпала бы
    по десять одинаковых показов на трек и портила все проценты.
    """
    from app.db.models import RecommendationFeedback as _RF
    from app.db.models import Track as _T

    src = (source or "wave")[:32]
    rows = (tracks or [])[: max(1, int(limit or 100))]
    if not rows:
        return 0
    tids: list[str] = []
    for t in rows:
        tid = str(t.get("track_id") or "").strip()
        if tid:
            tids.append(tid)
    if not tids:
        return 0
    now = _utcnow()
    fresh = now - timedelta(hours=OPEN_PENDING_HOURS)
    # Уже висят незакрытые показы по этим трекам — не дублируем.
    try:
        pending_query = db.query(_RF).filter(
            _RF.user_id == str(user_id),
            _RF.served_at >= fresh,
            _RF.outcome.is_(None),
            _RF.track_id.in_(tids),
        )
        if radio_session_id:
            # Pending recommendations from another session must not suppress
            # or capture this session's rendered tracks.
            pending_query = pending_query.filter(_RF.radio_session_id == radio_session_id)
        pending = {str(r.track_id) for r in pending_query.all()}
    except Exception:
        pending = set()
    # Треки могли прийти как внешние id (Navidrome) — резолвим.
    known: dict[str, str] = {}
    if pending:
        for t in db.query(_T).filter(_T.id.in_(list(pending))).all():
            known[str(t.id)] = str(t.id)
    added = 0
    for idx, t in enumerate(rows):
        tid = str(t.get("track_id") or "").strip()
        if not tid or tid in pending:
            continue
        reason = t.get("reason")
        # В БД пишем СЫРОЙ скор модели ('score_raw'), а не растянутый
        # min-max по окну ('score' к этому моменту уже размазан для показа).
        # Иначе цикл обучения получал бы неверные числа: у всех треков в
        # топе было бы по 0..1 «в среднем».
        score = t.get("score_raw")
        if score is None:
            score = t.get("score")
        try:
            score_f = float(score) if score is not None else None
        except (TypeError, ValueError):
            score_f = None
        # Метка карточки каталога (`decade:2010`) — без новой колонки: лежит
        # в score_breakdown рядом с компонентами скора. comp_stats пропускает
        # нечисловые значения, поэтому на старые метрики это не влияет.
        _breakdown = (t.get("score_breakdown") or t.get("scoreBreakdown")
                      or t.get("comp") or score_breakdown)
        if card_id:
            _breakdown = ({**_breakdown, "card_id": card_id}
                          if isinstance(_breakdown, dict)
                          else {"card_id": card_id})
        db.add(
            _RF(
                user_id=str(user_id),
                track_id=tid,
                source=src,
                reason=(str(reason)[:256] if reason else None),
                score=score_f,
                rank=int(t.get("rank", idx)) if t.get("rank") is not None else idx,
                served_at=now,
                duration_sec=t.get("duration_sec"),
                event_id=(t.get("event_id") or t.get("eventId") or event_id),
                play_id=(t.get("play_id") or t.get("playId") or play_id),
                session_id=(t.get("session_id") or t.get("sessionId") or session_id),
                radio_session_id=(t.get("radio_session_id") or t.get("radioSessionId") or radio_session_id),
                batch_id=(t.get("batch_id") or t.get("batchId") or batch_id),
                sequence=(
                    t.get("sequence")
                    if t.get("sequence") is not None
                    else t.get("batchSequence")
                    if t.get("batchSequence") is not None
                    else t.get("batch_sequence")
                    if t.get("batch_sequence") is not None
                    else sequence
                ),
                rendered_position=(
                    t.get("rendered_position")
                    if t.get("rendered_position") is not None
                    else t.get("renderedPosition")
                    if t.get("renderedPosition") is not None
                    else t.get("rendered")
                    if t.get("rendered") is not None
                    else rendered_position
                    if rendered_position is not None
                    else int(t.get("rank", idx)) if t.get("rank") is not None else idx
                ),
                score_breakdown=_breakdown,
                settings_snapshot=(t.get("settings_snapshot") or t.get("settingsSnapshot") or settings_snapshot),
                rebuild_reason=(t.get("rebuild_reason") or t.get("rebuildReason") or rebuild_reason),
                change_reason=(t.get("change_reason") or t.get("changeReason") or change_reason),
                id_for_from=(t.get("id_for_from") or t.get("idForFrom") or id_for_from),
                reason_code=(t.get("reason_code") or t.get("reasonCode")),
                track_duration_sec=t.get("track_duration_sec") or t.get("duration_sec"),
            )
        )
        pending.add(tid)
        added += 1
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return 0
    return added


def mark_outcome(
    db,
    user_id: str,
    track_id: str,
    action: str,
    position_sec: int | None = None,
    duration_sec: int | None = None,
    listened_seconds: float | None = None,
    end_position_sec: float | None = None,
    track_duration_sec: float | None = None,
    change_reason: str | None = None,
    event_id: str | None = None,
    play_id: str | None = None,
    session_id: str | None = None,
    radio_session_id: str | None = None,
    batch_id: str | None = None,
    sequence: Any = None,
    rendered_position: int | None = None,
    reason_code: str | None = None,
    id_for_from: str | None = None,
    rebuild_reason: str | None = None,
    settings_snapshot: dict | None = None,
    reason: str | None = None,  # accepted for compatibility; scorer reason stays intact
) -> bool:
    """Проставить исход по последнему открытому показу трека.

    Нюанс с лайками: показ обычно закрывается раньше (play/complete),
    а ♥/👎 прилетает позже — открытого показа уже нет, и «лайк с волны»
    вечно показывал 0% при живых лайках. Поэтому like/dislike/favorite/ban
    АПГРЕЙДЯТ уже закрытую строку (сильнейший сигнал побеждает), остальные
    действия — только открытые, как раньше.
    """
    from app.db.models import RecommendationFeedback as _RF
    from app.db.models import Track as _T

    tid = str(track_id or "").strip()
    if not tid:
        return False
    if duration_sec is None:
        duration_sec = track_duration_sec
    if duration_sec is None:
        try:
            tr = db.get(_T, tid)
            duration_sec = tr.duration_sec if tr is not None else None
        except Exception:
            duration_sec = None
    outcome = classify_outcome(action, position_sec, duration_sec, listened_seconds=listened_seconds)
    fresh = _utcnow() - timedelta(hours=OPEN_PENDING_HOURS)
    a = (action or "").strip().lower()
    upgrade = a in ("like", "favorite", "dislike", "ban")

    def _prefer_current_session(rows):
        if not radio_session_id:
            return rows
        matching = [r for r in rows if r.radio_session_id == radio_session_id]
        if matching:
            return matching
        # Legacy recommendations can still be closed; another session cannot.
        return [r for r in rows if r.radio_session_id is None]

    def _apply(row) -> None:
        row.outcome = outcome
        row.position_sec = position_sec
        row.duration_sec = int(duration_sec) if duration_sec is not None else None
        row.decided_at = _utcnow()
        row.listened_seconds = listened_seconds
        row.end_position_sec = end_position_sec
        row.track_duration_sec = track_duration_sec if track_duration_sec is not None else duration_sec
        if change_reason is not None:
            row.change_reason = change_reason
        if event_id is not None:
            row.event_id = event_id
        if play_id is not None:
            row.play_id = play_id
        if session_id is not None:
            row.session_id = session_id
        if radio_session_id is not None:
            row.radio_session_id = radio_session_id
        if batch_id is not None:
            row.batch_id = batch_id
        if sequence is not None:
            value = _optional_int(sequence)
            if value is not None:
                row.sequence = value
        if rendered_position is not None:
            try:
                row.rendered_position = int(rendered_position)
            except (TypeError, ValueError):
                pass
        if reason_code is not None:
            row.reason_code = reason_code
        if id_for_from is not None:
            row.id_for_from = id_for_from
        if rebuild_reason is not None:
            row.rebuild_reason = rebuild_reason
        if settings_snapshot is not None:
            # Не даём event-time pills затирать снимок пилюль, с которыми трек
            # был ПОСОВЕТОВАН. Пустой serve-time snapshot можно заполнить из
            # события (старые/простые клиенты), но непустой всегда выигрывает.
            current_snapshot = row.settings_snapshot
            if not isinstance(current_snapshot, dict) or not current_snapshot:
                row.settings_snapshot = settings_snapshot

    try:
        q = (
            db.query(_RF)
            .filter(
                _RF.user_id == str(user_id),
                _RF.track_id == tid,
                _RF.served_at >= fresh,
            )
        )
        if not upgrade:
            q = q.filter(_RF.outcome.is_(None))
            if radio_session_id:
                rows = q.order_by(_RF.served_at.desc()).limit(50).all()
                rows = _prefer_current_session(rows)
                row = rows[0] if rows else None
            else:
                row = q.order_by(_RF.served_at.desc()).first()
        else:
            # сначала открытый, иначе последний закрытый (его апгрейдим)
            rows = q.order_by(_RF.served_at.desc()).limit(50 if radio_session_id else 5).all()
            rows = _prefer_current_session(rows)
            row = next((r for r in rows if r.outcome is None), None)
            if row is None:
                row = rows[0] if rows else None
            if row is None:
                return False
            # уже тот же исход — нечего делать, но считаем успехом
            if row.outcome == outcome:
                _apply(row)
                db.commit()
                return True
            _apply(row)
            db.commit()
            return True
        if row is None:
            return False
        _apply(row)
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


def _rank_ok(r, pred) -> bool:
    try:
        return bool(pred(r))
    except (TypeError, ValueError):
        return False


def _pct(num: int, den: int) -> float:
    return round(100.0 * num / den, 1) if den else 0.0


# Минимум строк каждого класса, чтобы средние компонентов не были шумом
# одного случайного трека.
MIN_COMPONENT_SAMPLES = 3


def _outcome_class(outcome: str | None) -> str | None:
    """Полярность исхода для обучения: что хвалим, что ругаем.

    Нейтральные (played, no_signal) не берём: «сыграл» одинаково у всех.
    """
    o = str(outcome or "")
    if o in ("completed", "liked"):
        return "positive"
    if o in ("early_skip", "skipped", "abandoned", "disliked"):
        return "negative"
    return None


def _group_stats(rows: list, key_fn) -> dict[str, dict[str, Any]]:
    """served/decided + outcomes + fallback + no_signal + noise warnings.

    key_fn(row) -> str | None; None = строку не учитываем.
    """
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = key_fn(r)
        if not key:
            continue
        b = groups.setdefault(key, {"key": key, "served": 0, "decided": 0,
                                    "early_skip": 0, "completed": 0,
                                    "liked": 0, "no_signal": 0,
                                    "fallback": 0})
        b["served"] += 1
        if not r.outcome or r.outcome == "no_signal":
            b["no_signal"] += 1
            continue
        b["decided"] += 1
        if r.outcome == "early_skip":
            b["early_skip"] += 1
        elif r.outcome == "completed":
            b["completed"] += 1
        elif r.outcome == "liked":
            b["liked"] += 1
        breakdown = r.score_breakdown
        try:
            if isinstance(breakdown, dict) and float(breakdown.get("fallback") or 0) > 0:
                b["fallback"] += 1
        except (TypeError, ValueError):
            pass
    for b in groups.values():
        d = b["decided"]
        served = b["served"]
        b["early_skip_rate"] = _pct(b["early_skip"], d)
        b["completion_rate"] = _pct(b["completed"], d)
        b["like_rate"] = _pct(b["liked"], d)
        b["fallback_share"] = _pct(b["fallback"], d)
        b["reliable"] = d >= COMPARE_RELIABLE_DECIDED
        warnings: list[str] = []
        if d == 0:
            warnings.append("no_decided")
        elif d < MIN_COMPARE_DECIDED:
            warnings.append("low_decided")
        if (served >= MIN_COMPARE_DECIDED and
                b["no_signal"] / served >= 0.5):
            warnings.append("high_no_signal")
        if b["fallback_share"] >= 25.0:
            warnings.append("fallback_topup")
        b["noise_warnings"] = warnings
    return groups


def _setting_value(row, key: str) -> str | None:
    """Значение пилюли из снимка настроек строки (None = не было/сложное)."""
    snap = row.settings_snapshot
    if not isinstance(snap, dict):
        return None
    value = snap.get(key)
    if value in (None, "") or isinstance(value, (dict, list)):
        return None
    return str(value)[:64]


# Сравнение пилюль: минимум исходов в когорте, чтобы не делать выводы по 3 трекам.
MIN_COMPARE_DECIDED = 10
COMPARE_RELIABLE_DECIDED = 30
COMPARE_KEYS = ("characteristic", "mood", "language", "activity")
COMPARE_PAIRS: dict[str, tuple[tuple[str, str], ...]] = {
    "characteristic": (("favorite", "unfamiliar"), ("favorite", "popular"),
                       ("unfamiliar", "popular")),
    "mood": (("calm", "energetic"), ("calm", "happy"), ("calm", "sad"),
             ("calm", "relaxed"), ("calm", "dreamy")),
    "language": (("ru", "foreign"), ("ru", "instrumental"),
                 ("foreign", "instrumental")),
    "activity": (("work", "commute"), ("work", "study"), ("work", "rest")),
}


def _compare_settings(rows: list) -> dict[str, Any]:
    """Измеритель для A/B: когорты по пилюлям и парные дельты.

    Читает только уже загруженные строки summary() — лишних запросов к БД нет.
    delta считается как b − a: отрицательный early_skip_delta значит, что
    пилюля b скипается реже (лучше).
    """
    by_value: dict[str, list[dict[str, Any]]] = {}
    decided_index: dict[tuple[str, str], list] = {}

    for key in COMPARE_KEYS:
        buckets: dict[str, list] = {}
        for r in rows:
            value = _setting_value(r, key)
            if value:
                buckets.setdefault(value, []).append(r)
        stats: list[dict[str, Any]] = []
        for value, group in buckets.items():
            decided = [r for r in group if r.outcome and r.outcome != "no_signal"]
            if len(decided) < MIN_COMPARE_DECIDED:
                continue
            early = sum(1 for r in decided if r.outcome == "early_skip")
            completed = sum(1 for r in decided if r.outcome == "completed")
            liked = sum(1 for r in decided if r.outcome == "liked")
            listened: list[float] = []
            fallback = 0
            novelty_sum = 0.0
            novelty_n = 0
            for r in decided:
                sec = r.listened_seconds
                if sec is None:
                    sec = r.position_sec
                try:
                    if sec is not None:
                        listened.append(float(sec))
                except (TypeError, ValueError):
                    pass
                breakdown = r.score_breakdown
                if not isinstance(breakdown, dict):
                    continue
                try:
                    if float(breakdown.get("fallback") or 0) > 0:
                        fallback += 1
                    nv = breakdown.get("novelty")
                    if nv is not None:
                        novelty_sum += float(nv)
                        novelty_n += 1
                except (TypeError, ValueError):
                    pass
            stats.append({
                "value": value,
                "served": len(group),
                "decided": len(decided),
                "early_skip_rate": _pct(early, len(decided)),
                "completion_rate": _pct(completed, len(decided)),
                "like_rate": _pct(liked, len(decided)),
                "avg_listened_sec": (round(sum(listened) / len(listened), 1)
                                     if listened else None),
                "fallback_share": _pct(fallback, len(decided)),
                "novelty_avg": (round(novelty_sum / novelty_n, 3)
                                if novelty_n else None),
                "reliable": len(decided) >= COMPARE_RELIABLE_DECIDED,
            })
            decided_index[(key, value)] = decided
        stats.sort(key=lambda x: -x["served"])
        if stats:
            by_value[key] = stats

    pairs: list[dict[str, Any]] = []
    for key, candidates in COMPARE_PAIRS.items():
        for a, b in candidates:
            rows_a = decided_index.get((key, a))
            rows_b = decided_index.get((key, b))
            if not rows_a or not rows_b:
                continue
            sa = next(x for x in by_value[key] if x["value"] == a)
            sb = next(x for x in by_value[key] if x["value"] == b)
            pairs.append({
                "setting": key, "a": a, "b": b,
                "decided_a": len(rows_a), "decided_b": len(rows_b),
                "early_skip_delta": round(
                    sb["early_skip_rate"] - sa["early_skip_rate"], 1),
                "completion_delta": round(
                    sb["completion_rate"] - sa["completion_rate"], 1),
                "like_delta": round(sb["like_rate"] - sa["like_rate"], 1),
                "listened_delta_sec": round(
                    (sb["avg_listened_sec"] or 0) - (sa["avg_listened_sec"] or 0), 1),
                "reliable": bool(sa["reliable"] and sb["reliable"]),
            })

    return {
        "min_decided": MIN_COMPARE_DECIDED,
        "reliable_decided": COMPARE_RELIABLE_DECIDED,
        "note": "delta = b − a; early_skip_delta < 0 — пилюля b лучше",
        "by_value": by_value,
        "pairs": pairs,
    }


def _window_rates(rows: list) -> dict[str, Any]:
    """Ставки исходов по выборке строк (для тренда: текущее окно vs прошлое)."""
    total = len(rows)
    counts: dict[str, int] = {}
    for r in rows:
        key = r.outcome or "no_signal"
        counts[key] = counts.get(key, 0) + 1
    decided = total - counts.get("no_signal", 0)
    early = counts.get("early_skip", 0)
    skip_all = early + counts.get("skipped", 0)
    by_source: dict[str, dict[str, Any]] = {}
    for r in rows:
        b = by_source.setdefault(r.source, {"served": 0, "decided": 0,
                                            "early_skip": 0, "completed": 0,
                                            "liked": 0})
        b["served"] += 1
        if r.outcome:
            b["decided"] += 1
            if r.outcome == "early_skip":
                b["early_skip"] += 1
            elif r.outcome == "completed":
                b["completed"] += 1
            elif r.outcome == "liked":
                b["liked"] += 1
    for b in by_source.values():
        d = b["decided"]
        b["early_skip_rate"] = _pct(b["early_skip"], d)
        b["completion_rate"] = _pct(b["completed"], d)
        b["like_rate"] = _pct(b["liked"], d)
    return {"served": total, "decided": decided,
            "early_skip_rate": _pct(early, decided),
            "skip_rate": _pct(skip_all, decided),
            "completion_rate": _pct(counts.get("completed", 0), decided),
            "like_rate": _pct(counts.get("liked", 0), decided),
            "by_source": by_source}


def _trend_delta(cur: float, prev: float | None) -> float | None:
    """Дельта в процентных пунктах. Без прошлого окна — None, а не 0."""
    if prev is None:
        return None
    try:
        return round(float(cur) - float(prev), 1)
    except (TypeError, ValueError):
        return None


def summary(db, user_id: str | None = None, days: int = 7, source: str | None = None) -> dict[str, Any]:
    """Агрегаты для дашборда: скипы, дослушивания, лайки + разбивка по причинам.

    Плюс тренд: то же окно длиной days прямо перед текущим. Дельты — в
    процентных пунктах (минус = скипов стало меньше = хорошо). Прошлого
    окна нет (мало истории) — trend None, а не нули: ноль соврал бы,
    что «всё по нулям».
    """
    from app.db.models import RecommendationFeedback as _RF

    days = max(1, min(365, int(days or 7)))
    since = _utcnow() - timedelta(days=days)
    prev_since = since - timedelta(days=days)

    def _rows(gte, lt=None):
        q = db.query(_RF).filter(_RF.served_at >= gte)
        if lt is not None:
            q = q.filter(_RF.served_at < lt)
        if user_id:
            q = q.filter(_RF.user_id == str(user_id))
        if source:
            q = q.filter(_RF.source == str(source))
        try:
            return q.all()
        except Exception:
            return []

    rows = _rows(since)
    prev_rows = _rows(prev_since, since)
    total = len(rows)
    counts: dict[str, int] = {}
    for r in rows:
        key = r.outcome or "no_signal"
        counts[key] = counts.get(key, 0) + 1
    decided = total - counts.get("no_signal", 0)
    early = counts.get("early_skip", 0)
    skip_all = early + counts.get("skipped", 0)
    # Средняя позиция скипа — насколько глубоко в очереди люди бросали.
    early_pos = [
        r.position_sec
        for r in rows
        if r.outcome == "early_skip" and r.position_sec is not None
    ]
    # Расклад по причинам: какие «потому что слушал X» работают, а какие нет.
    by_reason: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not r.reason:
            continue
        b = by_reason.setdefault(r.reason[:80], {"reason": r.reason[:80], "served": 0, "early_skip": 0, "completed": 0, "liked": 0})
        b["served"] += 1
        if r.outcome == "early_skip":
            b["early_skip"] += 1
        elif r.outcome == "completed":
            b["completed"] += 1
        elif r.outcome == "liked":
            b["liked"] += 1
    # Расклад по источникам.
    by_source: dict[str, dict[str, Any]] = {}
    for r in rows:
        b = by_source.setdefault(r.source, {"source": r.source, "served": 0, "early_skip": 0, "completed": 0, "liked": 0})
        b["served"] += 1
        if r.outcome == "early_skip":
            b["early_skip"] += 1
        elif r.outcome == "completed":
            b["completed"] += 1
        elif r.outcome == "liked":
            b["liked"] += 1
    # Расклад по позиции в выдаче: работает ли ранжир вообще.
    # Было — бакеты по score: волна пишет SPREAD-скор (min-max окна),
    # daily/smart/weekly — сырой, и 1.0 одного окна ≠ 1.0 другого.
    # Плюс сырой total упирается в кламп 1.0. Позиция (rank) от окна
    # не зависит: топ-3 должны скипаться реже хвоста, иначе ранжировать
    # бессмысленно. Строки без rank (старые) — в отдельный бакет.
    by_score: list[dict[str, Any]] = []
    for pred, name in ((lambda r: r.rank is not None and int(r.rank) < 3, "топ-3"),
                       (lambda r: r.rank is not None and 3 <= int(r.rank) < 10, "4–10"),
                       (lambda r: r.rank is not None and int(r.rank) >= 10, "11+")):
        bucket = [r for r in rows if r.outcome and _rank_ok(r, pred)]
        if not bucket:
            continue
        es = sum(1 for r in bucket if r.outcome == "early_skip")
        cp = sum(1 for r in bucket if r.outcome == "completed")
        lk = sum(1 for r in bucket if r.outcome == "liked")
        by_score.append({
            "bucket": name,
            "served": len(bucket),
            "early_skip_rate": _pct(es, len(bucket)),
            "completion_rate": _pct(cp, len(bucket)),
            "like_rate": _pct(lk, len(bucket)),
        })
    # Обучение по причинам: машиночитаемый код (mood_match, collab, ...),
    # а не свободный текст reason — по нему можно сравнивать периоды.
    by_reason_code = _group_stats(
        rows, lambda r: (str(r.reason_code)[:80] if r.reason_code else None))
    # По пилюлям: какие настройки волны дают дослушивания, а какие скипы.
    by_setting: dict[str, list] = {}
    for _skey in ("mood", "activity", "characteristic", "language",
                  "country", "diversity"):
        _grouped = _group_stats(
            rows, lambda r, k=_skey: _setting_value(r, k))
        if _grouped:
            by_setting[_skey] = sorted(
                _grouped.values(), key=lambda x: -x["served"])[:12]
    # Какие компоненты скора реально предсказывают хороший исход. Для каждой
    # строки с исходом берём score_breakdown, средние по «хорошим» (дослушал/
    # лайк) и «плохим» (скип/дизлайк). lift = среднее⁺ − среднее⁻.
    # Это корреляция, а не причинность: компоненты связаны между собой.
    comp_stats: dict[str, dict[str, Any]] = {}
    for r in rows:
        cls = _outcome_class(r.outcome)
        if cls is None:
            continue
        breakdown = r.score_breakdown
        if not isinstance(breakdown, dict):
            continue
        for name, raw in breakdown.items():
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            s = comp_stats.setdefault(str(name), {
                "component": str(name), "n_pos": 0, "n_neg": 0,
                "pos_sum": 0.0, "neg_sum": 0.0})
            if cls == "positive":
                s["n_pos"] += 1
                s["pos_sum"] += value
            else:
                s["n_neg"] += 1
                s["neg_sum"] += value
    by_component: list[dict[str, Any]] = []
    for s in comp_stats.values():
        if s["n_pos"] < MIN_COMPONENT_SAMPLES or s["n_neg"] < MIN_COMPONENT_SAMPLES:
            continue
        pos = s["pos_sum"] / s["n_pos"]
        neg = s["neg_sum"] / s["n_neg"]
        by_component.append({
            "component": s["component"],
            "n_pos": s["n_pos"], "n_neg": s["n_neg"],
            "positive_avg": round(pos, 3), "negative_avg": round(neg, 3),
            "lift": round(pos - neg, 3),
        })
    by_component.sort(key=lambda x: -x["lift"])

    def _fallback_key(r) -> str:
        breakdown = r.score_breakdown
        try:
            if isinstance(breakdown, dict) and float(breakdown.get("fallback") or 0) > 0:
                return "fallback_topup"
        except (TypeError, ValueError):
            pass
        return "regular"

    by_fallback = _group_stats(rows, _fallback_key)
    # Метрики по карточкам каталога: сколько лайков/дослушиваний дала каждая
    # «волна 2010-х» и т.п. Ключ лежит в score_breakdown.card_id, без DDL.
    def _card_key(r) -> str | None:
        b = r.score_breakdown
        if isinstance(b, dict) and b.get("card_id"):
            return str(b["card_id"])[:64]
        rc = r.reason_code
        if rc and str(rc).startswith("card:"):
            return str(rc)[5:][:64]
        return None

    by_card = _group_stats(rows, _card_key)

    return {
        "days": days,
        "source": source or None,
        "served": total,
        "decided": decided,
        "pending": counts.get("no_signal", 0),
        "counts": counts,
        # Главные цифры дашборда.
        "early_skip_rate": _pct(early, decided),
        "skip_rate": _pct(skip_all, decided),
        "completion_rate": _pct(counts.get("completed", 0), decided),
        "like_rate": _pct(counts.get("liked", 0), decided),
        "avg_early_skip_sec": round(sum(early_pos) / len(early_pos), 1) if early_pos else None,
        "by_source": sorted(by_source.values(), key=lambda x: -x["served"]),
        "by_reason": sorted(by_reason.values(), key=lambda x: -x["served"])[:12],
        "by_reason_code": sorted(
            by_reason_code.values(), key=lambda x: -x["served"])[:12],
        "by_setting": by_setting,
        "by_component": by_component,
        "by_fallback": sorted(by_fallback.values(), key=lambda x: -x["served"]),
        "by_card": sorted(by_card.values(), key=lambda x: -x["served"])[:24],
        "by_score": by_score,
        # Сравнение пилюль для A/B-решений — из тех же rows, без новых запросов.
        "comparison": _compare_settings(rows),
        # Тренд vs прошлое окно той же длины (п.п.; минус у скипов = лучше).
        "trend": _build_trend(rows, prev_rows),
    }


def _build_trend(rows: list, prev_rows: list) -> dict[str, Any] | None:
    """Дельты текущего окна к прошлому. Мало истории — None."""
    try:
        if not prev_rows:
            return None
        cur = _window_rates(rows)
        prev = _window_rates(prev_rows)
        if not prev.get("decided"):
            return None
        trend: dict[str, Any] = {
            "served": cur["served"], "prev_served": prev["served"],
            "decided": cur["decided"], "prev_decided": prev["decided"],
            "early_skip_rate": _trend_delta(cur["early_skip_rate"],
                                            prev["early_skip_rate"]),
            "skip_rate": _trend_delta(cur["skip_rate"], prev["skip_rate"]),
            "completion_rate": _trend_delta(cur["completion_rate"],
                                            prev["completion_rate"]),
            "like_rate": _trend_delta(cur["like_rate"], prev["like_rate"]),
        }
        by_src: dict[str, dict[str, Any]] = {}
        for src, cb in cur["by_source"].items():
            pb = prev["by_source"].get(src)
            if not pb or not pb.get("decided"):
                continue
            by_src[src] = {
                "early_skip_rate": _trend_delta(cb["early_skip_rate"],
                                                pb["early_skip_rate"]),
                "completion_rate": _trend_delta(cb["completion_rate"],
                                                pb["completion_rate"]),
                "like_rate": _trend_delta(cb["like_rate"], pb["like_rate"]),
            }
        trend["by_source"] = by_src
        return trend
    except Exception:
        return None


def prune(db, keep_days: int = RETENTION_DAYS) -> int:
    """Подчистить старые записи, чтобы таблица не росла бесконечно."""
    from app.db.models import RecommendationFeedback as _RF

    cutoff = _utcnow() - timedelta(days=max(30, int(keep_days or RETENTION_DAYS)))
    try:
        n = db.query(_RF).filter(_RF.served_at < cutoff).delete(synchronize_session=False)
        db.commit()
        return int(n or 0)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return 0
