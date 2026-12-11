from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.auth import require_admin, require_brain_auth
from app.db import get_db
from app.services import push_fcm

router = APIRouter(dependencies=[Depends(require_brain_auth)])
admin_router = APIRouter(dependencies=[Depends(require_admin)])


def _uid(request: Request, payload: dict | None = None) -> str:
    info = getattr(request.state, "brain_token", None) or {}
    owner = info.get("owner_user_id")
    if owner:
        return str(owner)
    body = payload or {}
    uid = str(body.get("user_id") or "").strip()
    if uid:
        return uid
    raise HTTPException(400, "нужен user_id (или токен с владельцем)")


@admin_router.get("/status")
def push_status(db: Session = Depends(get_db)) -> dict:
    from app.db.models import AppSetting

    cfg = push_fcm.get_config(db)
    # Сводка по устройствам (только количество, без самих токенов).
    devices: dict[str, int] = {}
    try:
        for row in db.query(AppSetting).filter(
                AppSetting.key.like(f"{push_fcm.TOKENS_PREFIX}%")).all():
            uid = row.key[len(push_fcm.TOKENS_PREFIX):]
            val = row.value if isinstance(row.value, dict) else {}
            items = val.get("items") or []
            if items:
                devices[uid] = len(items)
    except Exception:
        pass
    return {**cfg, "devices": devices}


@admin_router.post("/config")
def push_save_config(payload: dict, db: Session = Depends(get_db)) -> dict:
    try:
        return push_fcm.save_config(db, payload or {})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc


@admin_router.post("/test")
def push_test(payload: dict | None = None,
              db: Session = Depends(get_db)) -> dict:
    body = payload or {}
    return push_fcm.send_test(
        db,
        user_id=(str(body.get("user_id") or "").strip() or None),
        token=(str(body.get("token") or "").strip() or None),
        title=str(body.get("title") or "KumaFlow: тестовый push"),
        body=str(body.get("body") or "Если ты это видишь — FCM настроен."),
        data={"route": "notifications", "kind": "test"},
    )


@router.post("/register")
def push_register(payload: dict, request: Request,
                  db: Session = Depends(get_db)) -> dict:
    uid = _uid(request, payload)
    token = str(payload.get("token") or "")
    try:
        return push_fcm.register_token(
            db, uid, token,
            platform=str(payload.get("platform") or "android"),
            device=str(payload.get("device") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from exc


@router.post("/unregister")
def push_unregister(payload: dict, request: Request,
                    db: Session = Depends(get_db)) -> dict:
    uid = _uid(request, payload)
    return push_fcm.remove_token(db, uid, str(payload.get("token") or ""))


@router.get("/tokens")
def push_tokens(request: Request, user_id: str | None = None,
                db: Session = Depends(get_db)) -> dict:
    uid = _uid(request, {"user_id": user_id})
    items = push_fcm.list_tokens(db, uid)
    # Токены — секрет; отдаём только префикс.
    return {
        "ok": True,
        "count": len(items),
        "items": [
            {
                "token_prefix": (x.get("token") or "")[:12],
                "platform": x.get("platform"),
                "device": x.get("device"),
                "updated_at": x.get("updated_at"),
            }
            for x in items
        ],
    }
