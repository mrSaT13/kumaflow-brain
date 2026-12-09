"""Сессия волны в стиле Rotor (A: session contract).

radio_session_id задаёт клиент (PC/мобила); сервер хранит снимок сессии и
считает версии:

  * новый radio_session_id  -> wave_version = 1, wave_revision = 0;
  * каждый batch в той же сессии -> wave_revision += 1;
  * смена settings* (changed_keys) -> wave_version += 1 и rebuild_reason.

wave_settings.version — это версия ОБЩИХ пилюль пользователя, а не версия
ленты, поэтому здесь своя пара version/revision. Старые клиенты, которые не
шлют radio_session_id, просто не создают строк — поведение 1-в-1.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

MORPH_KEYS = {
    "mood", "activity", "characteristic", "language", "country", "diversity",
    "settingMoodEnergy", "settingDiversity", "settingLanguage", "base_seed",
}


def upsert_session(
    db,
    *,
    user_id: str,
    radio_session_id: str | None,
    device_id: str | None = None,
    settings: dict | None = None,
    changed_keys: list[str] | None = None,
    accepted_seeds: list | None = None,
    seeds: list | None = None,
    queue: list | None = None,
    current_track_id: str | None = None,
    batch_id: str | None = None,
    sequence: Any = None,
    id_for_from: str | None = None,
    rebuild_reason: str | None = None,
    base_seed: str | None = None,
) -> dict | None:
    """Создать/обновить сессию. Возвращает версии, или None без session id."""
    from app.db.models import WaveSession as _WS

    sid = str(radio_session_id or "").strip()[:128]
    if not sid:
        return None
    row = db.get(_WS, sid)
    changed = {str(k) for k in (changed_keys or [])}
    now = datetime.utcnow()
    if row is None and device_id:
        # Новый radio_session_id на том же устройстве: предыдущую ленту
        # считаем завершённой (как session/new в Rotor).
        try:
            for prev in db.query(_WS).filter(
                _WS.user_id == str(user_id),
                _WS.device_id == str(device_id)[:32],
                _WS.radio_session_id != sid,
                _WS.ended_at.is_(None),
            ).all():
                prev.ended_at = now
        except Exception:
            pass
    if row is None:
        row = _WS(
            radio_session_id=sid,
            user_id=str(user_id),
            wave_version=1,
            wave_revision=0,
            created_at=now,
        )
        db.add(row)
    else:
        row.wave_revision = int(row.wave_revision or 0) + 1
        if changed:
            row.wave_version = int(row.wave_version or 1) + 1
        row.updated_at = now

    snap = dict(settings or {})
    row.device_id = (str(device_id)[:32] if device_id else row.device_id)
    if base_seed:
        row.base_seed = str(base_seed).strip()[:128]
    row.settings_snapshot = snap
    row.setting_diversity = snap.get("characteristic") or snap.get("settingDiversity") or None
    row.setting_mood_energy = snap.get("mood") or snap.get("settingMoodEnergy") or None
    row.setting_language = snap.get("language") or snap.get("settingLanguage") or None
    if accepted_seeds is not None:
        row.accepted_seeds = accepted_seeds
    if seeds is not None:
        row.seeds = seeds
    if queue is not None:
        row.queue = list(queue or [])
    row.current_track_id = current_track_id or None
    row.batch_id = batch_id or row.batch_id
    if sequence is not None:
        try:
            row.sequence = int(sequence)
        except (TypeError, ValueError):
            pass
    row.id_for_from = id_for_from or row.id_for_from
    row.rebuild_reason = rebuild_reason or (row.rebuild_reason if changed else None)
    db.commit()
    return {
        "radio_session_id": sid,
        "base_seed": row.base_seed,
        "wave_version": int(row.wave_version or 1),
        "wave_revision": int(row.wave_revision or 0),
        "settings_changed": bool(changed),
        "changed_keys": sorted(changed),
    }


def end_session(db, radio_session_id: str | None) -> None:
    """Отметить сессию завершённой (новый radio_start на клиенте)."""
    from app.db.models import WaveSession as _WS

    sid = str(radio_session_id or "").strip()[:128]
    if not sid:
        return
    row = db.get(_WS, sid)
    if row is None:
        return
    row.ended_at = datetime.utcnow()
    db.commit()
