from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.auth import require_admin, require_brain_auth
from app.db import get_db
from app.db.models import AppSetting
from app.services import ai

router = APIRouter(dependencies=[Depends(require_admin)])

# Тюнинг рекомендаций отдельно от require_admin: свой оверлей
# (user_id == владелец токена) плеер правит сам, без админа.
# Глобал без user_id — по-прежнему только админ.
tuning_router = APIRouter(dependencies=[Depends(require_brain_auth)])


def _tuning_write_allowed(request: Request, user_id: str | None) -> None:
    """403, если не-админ лезет в глобал или чужой оверлей."""
    info = getattr(request.state, "brain_token", None)
    if info is None:
        return  # auth выключен — доверенная LAN
    if info.get("is_admin"):
        return
    owner = info.get("owner_user_id")
    scopes = set(info.get("scopes") or [])
    if (user_id and owner and str(owner) == str(user_id)
            and ("sync" in scopes or "admin" in scopes)):
        return
    raise HTTPException(403, "rec-tuning: можно менять только свой overlay (или нужен admin)")


@router.get("", include_in_schema=False)
@router.get("/")
def list_settings(db: Session = Depends(get_db)):
    s = get_settings()
    runtime = {
        "app_name": s.app_name,
        "version": s.app_version,
        "env": s.env,
        "media_server_type": s.media_server_type,
        "navidrome_url": s.navidrome_url,
        "navidrome_user": s.navidrome_user,
        "yandex_music_enabled": s.yandex_music_enabled,
        "bridge_enabled": s.bridge_enabled,
        "bridge_url": s.bridge_url,
        "clap_enabled": s.clap_enabled,
        "lyrics_providers": s.lyrics_providers,
        "ai_provider": s.ai_provider,
        "ai_configured": ai.is_configured(),
        "ollama_cloud_model": s.ollama_cloud_model,
        "openai_model_name": s.openai_model_name,
        "ollama_model_name": s.ollama_model_name,
        "lmstudio_model_name": s.lmstudio_model_name,
        "database_url": (s.database_url.split("@")[-1] if "@" in s.database_url else s.database_url),
    }
    db_settings = {row.key: row.value for row in db.query(AppSetting).all()}
    # секреты наружу не отдаём — только факт наличия
    if isinstance(db_settings.get("taste_vault_key"), dict):
        _v = db_settings["taste_vault_key"]
        db_settings["taste_vault_key"] = {"configured": bool(_v.get("key")), "auto": bool(_v.get("auto"))}
    if isinstance(db_settings.get("media_server"), dict):
        _m = dict(db_settings["media_server"])
        _m["has_password"] = bool(_m.get("password"))
        _m["has_token"] = bool(_m.get("token"))
        _m.pop("password", None)
        _m.pop("token", None)
        db_settings["media_server"] = _m
    if isinstance(db_settings.get("library_sync"), dict):
        _ls = dict(db_settings["library_sync"])
        _ls["token_configured"] = bool(_ls.get("token"))
        _ls.pop("token", None)
        db_settings["library_sync"] = _ls
    if isinstance(db_settings.get("ai"), dict):
        _ai = dict(db_settings["ai"])
        for _k in list(_ai.keys()):
            if "key" in _k or "token" in _k or "password" in _k:
                _ai[f"has_{_k}"] = bool(_ai.get(_k))
                _ai[_k] = ""
        db_settings["ai"] = _ai
    if isinstance(db_settings.get("audiobookshelf"), dict):
        _ab = dict(db_settings["audiobookshelf"])
        db_settings["audiobookshelf"] = {
            "url": _ab.get("url") or "",
            "enabled": bool(_ab.get("enabled", True)),
            "has_token": bool(_ab.get("token_enc")),
        }
    return {"runtime": runtime, "db": db_settings}


@router.put("", include_in_schema=False)
@router.put("/")
def upsert_setting(payload: dict, db: Session = Depends(get_db)):
    key = payload.get("key")
    value = payload.get("value")
    if not key:
        return {"ok": False, "error": "key required"}
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value)
        db.add(row)
    else:
        row.value = value
    db.commit()
    return {"ok": True, "key": key}


@router.post("/ai/pull")
def ai_pull(payload: dict | None = None, db: Session = Depends(get_db)):
    """Скачать модель в локальную Ollama (как на мобиле — выгрузка модели). Только для OLLAMA."""
    from app.services.ai_config import effective_ai

    eff = effective_ai()
    if (eff.get("provider") or "").upper() != "OLLAMA":
        return {"ok": False, "error": "Только для OLLAMA local (для CLOUD модель в облаке)"}
    base = (eff.get("ollama_server_url") or (payload or {}).get("ollama_server_url") or "").strip().rstrip("/")
    model = (eff.get("model") or eff.get("ollama_model") or (payload or {}).get("model") or "llama3.1").strip()
    if not base:
        return {"ok": False, "error": "Ollama URL не задан"}
    import httpx

    try:
        # Ollama pull — стримим логи, но ждём завершения
        r = httpx.post(f"{base}/api/pull", json={"name": model}, timeout=600.0)
        if r.status_code >= 400:
            return {"ok": False, "error": f"{r.status_code}: {r.text[:500]}"}
        return {"ok": True, "model": model, "response": r.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/ai/test")
def ai_test(payload: dict | None = None):
    """Пинг AI-провайдера. Если передан prompt — ответит, иначе просто 'ok'."""
    if not ai.is_configured():
        return {"ok": False, "error": "AI не настроен (проверьте провайдера/ключ/модель в настройках)"}
    prompt = (payload or {}).get("prompt", "Скажи ok одним словом")
    try:
        text = ai.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=64,
        )
        return {"ok": True, "response": text}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


@router.post("/ai/chat")
def ai_chat(payload: dict | None = None):
    """Короткий текст от LLM мозга для клиентов (подпись волны, название микса).

    В отличие от /ai/test — настраиваемые max_tokens/temperature и без
    привязки к «проверке». Возвращает {ok,text}. Промпт в логи не пишем.
    """
    if not ai.is_configured():
        return {"ok": False, "error": "AI не настроен"}
    data = payload or {}
    messages: list[dict[str, str]] = []
    raw_messages = data.get("messages")
    if isinstance(raw_messages, list):
        for m in raw_messages[:10]:
            if not isinstance(m, dict):
                continue
            content = str(m.get("content") or "")[:4000]
            if not content.strip():
                continue
            role = str(m.get("role") or "user")
            if role not in ("system", "user", "assistant"):
                role = "user"
            messages.append({"role": role, "content": content})
    if not messages:
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            return {"ok": False, "error": "prompt required"}
        messages = [{"role": "user", "content": prompt[:4000]}]
    try:
        temperature = float(data.get("temperature", 0.6))
    except (TypeError, ValueError):
        temperature = 0.6
    temperature = max(0.0, min(1.5, temperature))
    try:
        max_tokens = int(data.get("max_tokens", 200))
    except (TypeError, ValueError):
        max_tokens = 200
    max_tokens = max(16, min(1000, max_tokens))
    try:
        text = ai.chat(
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return {"ok": True, "text": text}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300]}


@router.get("/ai/models")
def ai_models():
    """Список моделей (если поддерживается провайдером)."""
    from app.services.ai_config import effective_ai

    eff = effective_ai()
    models = ai.available_models()
    provider = (eff.get("provider") or "NONE").upper()
    return {
        "provider": provider,
        "configured_model": eff.get("model") or "",
        "available": models,
    }


@router.get("/ai/opencode-models")
def ai_opencode_models(free_only: bool = True, refresh: bool = False):
    """Каталог OpenCode Zen с разбором бесплатных (cost=0) моделей."""
    from app.services import ai as _ai

    if refresh:
        _ai._opencode_catalog = None
    models = _ai.opencode_models(free_only=free_only)
    return {
        "ok": True,
        "provider": "OPENCODE",
        "free_only": free_only,
        "models": models,
        "total": len(models),
    }


@router.get("/ai")
def get_ai(db: Session = Depends(get_db)):
    """Настройки ИИ из БД (сохранены из веб-UI) + effective-итог и статус."""
    from app.services import ai as _ai
    from app.services.ai_config import effective_ai, get_ai_config

    saved = get_ai_config(db)
    secret_keys = {"openai_api_key", "ollama_cloud_api_key", "gemini_api_key", "mistral_api_key", "opencode_api_key", "lmstudio_api_key"}
    saved_masked = dict(saved)
    for k in secret_keys:
        saved_masked[f"has_{k}"] = bool(saved.get(k))
        saved_masked[k] = ""
    return {
        "saved": saved_masked,
        "effective": {k: (v if "key" not in k else ("***" if v else "")) for k, v in effective_ai().items()},
        "configured": _ai.is_configured(),
    }


@router.post("/ai")
def save_ai(payload: dict, db: Session = Depends(get_db)):
    """Сохранить провайдера/модель/ключи ИИ. Без перезапуска и правок файлов."""
    from app.services.ai_config import save_ai_config

    value = save_ai_config(db, payload or {})
    return {"ok": True, "saved": {k: (v if "key" not in k else ("***" if v else "")) for k, v in value.items()}}


@router.post("/media-server")
def save_media_server(payload: dict, db: Session = Depends(get_db)):
    from app.services.media_server import save_media_server_config

    if not (payload.get("url") or "").strip():
        return {"ok": False, "error": "URL обязателен"}
    value = save_media_server_config(db, payload)
    return {"ok": True, "saved": value}


@router.get("/media-server")
def get_media_server(db: Session = Depends(get_db)):
    from app.services.media_server import get_media_server_config

    return get_media_server_config(db, include_secrets=False)


@router.post("/media-server/test")
async def test_media_server(payload: dict | None = None, db: Session = Depends(get_db)):
    """Проверить подключение к Navidrome/Subsonic. Если body пустой — берёт сохранённые настройки."""
    from app.services.media_server import get_media_server_config
    import httpx
    import hashlib, secrets

    saved = get_media_server_config(db, include_secrets=True)
    if payload and payload.get("url"):
        cfg = dict(saved)
        cfg["url"] = payload.get("url") or cfg.get("url")
        cfg["user"] = payload.get("user") or cfg.get("user")
        if payload.get("password"):
            cfg["password"] = payload.get("password")
        if payload.get("token"):
            cfg["token"] = payload.get("token")
    else:
        cfg = saved
    url = (cfg.get("url") or "").strip().rstrip("/")
    user = (cfg.get("user") or "").strip()
    password = cfg.get("password") or ""
    token = (cfg.get("token") or "").strip()

    if not url or (not user and not token):
        return {"ok": False, "error": "Укажите URL и пользователя или API key"}

    # пробуем ping
    try:
        params = {
            "v": "1.16.1",
            "c": "KumaFlowBrain",
            "f": "json",
        }
        if token:
            # Navidrome rejects mixed auth mechanisms; send only apiKey.
            params["apiKey"] = token
        else:
            salt = secrets.token_hex(6)
            tok = hashlib.md5(f"{password}{salt}".encode()).hexdigest()
            params["u"] = user
            params["t"] = tok
            params["s"] = salt

        target = f"{url}/rest/ping.view"
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(target, params=params)
            text = r.text
            if r.status_code == 200 and ("ok" in text.lower() or "ping" in text.lower()):
                return {"ok": True, "status": r.status_code, "body": text[:500], "auth": "api_key" if token else "password"}
            try:
                j = r.json()
                sr = j.get("subsonic-response", {})
                if sr.get("status") == "ok":
                    return {"ok": True, "body": j}
                return {"ok": False, "error": sr.get("error", {}).get("message", text[:500]), "status": r.status_code}
            except Exception:
                return {"ok": r.status_code == 200, "status": r.status_code, "body": text[:500]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


@router.get("/bridge")
def get_bridge(db: Session = Depends(get_db)):
    """Настройки моста из БД (сохранены из веб-UI) с фолбэком на env."""
    from app.services.bridge import get_bridge_config

    return get_bridge_config(db)


@router.post("/bridge")
def save_bridge(payload: dict, db: Session = Depends(get_db)):
    """Сохранить адрес моста и вкл/выкл. Ничего в файлах править не нужно."""
    from app.services.bridge import save_bridge_config

    value = save_bridge_config(db, payload or {})
    return {"ok": True, "saved": value}


@router.post("/bridge/test")
async def test_bridge(payload: dict | None = None, db: Session = Depends(get_db)):
    """Проверить мост. Если body пустой — пингует сохранённые настройки."""
    from app.services.bridge import bridge_health, get_bridge_config

    cfg = payload if payload and payload.get("url") else get_bridge_config(db)
    url = (cfg.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "Укажите URL моста"}
    if not url.startswith("http"):
        url = "http://" + url
    try:
        health = await bridge_health(url)
        return {"ok": True, "status": 200, "body": health}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


@router.get("/audiobookshelf")
def get_audiobookshelf(db: Session = Depends(get_db)):
    """Настройки Audiobookshelf (токен не отдаём — только has_token)."""
    from app.services import audiobookshelf as _abs

    return _abs.get_abs_config(db, include_secrets=False)


@router.post("/audiobookshelf")
def save_audiobookshelf(payload: dict, db: Session = Depends(get_db)):
    """Сохранить URL/токен/тумблер ABS. Пустой token = оставить прежний."""
    from app.services import audiobookshelf as _abs

    try:
        saved = _abs.save_abs_config(db, payload or {})
        return {"ok": True, "saved": saved}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Не удалось сохранить: {e}"}


@router.post("/audiobookshelf/test")
def test_audiobookshelf(payload: dict | None = None, db: Session = Depends(get_db)):
    """Проверить подключение к ABS. Пустое тело — проверяет сохранённые настройки."""
    from app.services import audiobookshelf as _abs

    return _abs.test_connection(db, payload or None)


@router.get("/automation")
def get_automation(db: Session = Depends(get_db)):
    """Флаги автоматизации (БД, без перезапуска).

    Для CLAP отдаём ЭФФЕКТИВНОЕ значение, а не дефолт из таблицы. Иначе
    получается расхождение: в БД флага ещё нет, DEFAULTS даёт True, а
    реально действует env CLAP_ENABLED (в compose часто false) — и в UI
    тумблер показывал бы «вкл» при выключенной фиче. Стейл-стейт в настройках
    хуже, чем отсутствие настройки.
    """
    from app.services import automation as _auto

    flags = _auto.get_flags(db)
    try:
        from app.db.models import AppSetting as _AS

        row = db.get(_AS, _auto.KEY)
        stored = row.value if row and isinstance(row.value, dict) else {}
        for key in ("clap_enabled", "clap_audio_enabled"):
            if key in stored:
                continue
            # Флага в БД нет — показываем то, что реально применится.
            if key == "clap_enabled":
                from app.core.config import get_settings as _gs

                flags[key] = bool(getattr(_gs(), "clap_enabled", False))
            else:
                flags[key] = bool(_auto.clap_audio_enabled(db))
    except Exception:
        pass
    return {"ok": True, "flags": flags}


TIMEZONE_OPTIONS = [
    "UTC", "+2", "+3", "+4", "+5", "+6", "+7", "+8", "+9", "+10", "+11", "+12",
    "Europe/Moscow", "Europe/Samara", "Asia/Yekaterinburg", "Asia/Omsk",
    "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Yakutsk", "Asia/Vladivostok",
    "Asia/Dubai", "Asia/Yerevan", "Asia/Tbilisi", "Europe/Minsk",
]


@router.get("/timezone")
def get_timezone(db: Session = Depends(get_db)):
    """Часовой пояс «домашнего» времени из веб-настроек (без лезть в compose).
    Применяется без перезапуска: крон, daily-границы, волна, подписи времени."""
    from app.core.time import db_tz_name, resolve_tz_name

    from app.core.config import get_settings as _gs

    return {"ok": True, "timezone": resolve_tz_name(),
            "from_db": bool(db_tz_name()),
            "env_default": _gs().app_timezone or "UTC",
            "options": TIMEZONE_OPTIONS}


@router.put("/timezone")
def save_timezone(payload: dict, db: Session = Depends(get_db)):
    """Сохранить часовой пояс. Невалидное имя → 400, ничего не пишем."""
    from app.core.time import _tz_cache, parse_tz

    v = str((payload or {}).get("timezone") or "").strip()
    if not v:
        return {"ok": False, "error": "timezone required"}
    try:
        parse_tz(v)
    except ValueError:
        return {"ok": False, "error": f"unknown timezone: {v}"}
    row = db.get(AppSetting, "app_timezone")
    if row is None:
        db.add(AppSetting(key="app_timezone", value={"timezone": v}))
    else:
        row.value = {"timezone": v}
    db.commit()
    _tz_cache.update(name=v, ts=0.0)
    from app.core.time import resolve_tz_name as _r

    return {"ok": True, "timezone": _r()}


@router.put("/automation")
def save_automation(payload: dict, db: Session = Depends(get_db)):
    """Сохранить флаги автоматизации. Принимает только известные ключи."""
    from app.services import automation as _auto

    flags = _auto.set_flags(dict(payload or {}), db)
    return {"ok": True, "flags": flags}


# ------------------------------ DB pool ------------------------------

DATABASE_POOL_ENV_ALIASES = {
    "pool_size": "DB_POOL_SIZE",
    "max_overflow": "DB_POOL_MAX_OVERFLOW",
    "pool_timeout": "DB_POOL_TIMEOUT",
}


def _database_pool_response(db: Session) -> dict:
    from app.db.database import (
        active_pool_config,
        effective_pool_config,
        env_pool_config,
        env_pool_max_total,
        idle_in_tx_timeout_ms,
        pool_max_total,
        pool_settings_supported,
        pool_status,
        read_saved_pool_config,
    )

    configured = effective_pool_config(db)
    saved = read_saved_pool_config(db)
    env = env_pool_config()
    cap = pool_max_total()
    desired = dict(env)
    desired.update({k: v for k, v in saved.items()
                    if k in desired and isinstance(v, int) and not isinstance(v, bool)})
    return {
        "ok": True,
        **configured,
        "configured": configured,
        "active": active_pool_config(),
        "saved": {k: saved[k] for k in configured if k in saved},
        "env_defaults": env,
        "max_total": cap,
        "max_total_env": env_pool_max_total(),
        "max_total_saved": saved.get("max_total"),
        "idle_in_tx_timeout_ms": idle_in_tx_timeout_ms(),
        "capped": bool(cap is not None
                       and desired["pool_size"] + desired["max_overflow"] > cap),
        "sources": {k: ("db" if k in saved else "env") for k in configured},
        "env_vars": DATABASE_POOL_ENV_ALIASES,
        "pool": pool_status(),
        "pool_settings_supported": pool_settings_supported(),
        # Every uvicorn worker has its own pool. Shared DB overrides are
        # reloaded by all workers; a save applies immediately in this one.
        "scope": "per_process_pool_shared_settings",
        "sync_interval_seconds": 3,
    }


@router.get("/database-pool")
def get_database_pool(db: Session = Depends(get_db)):
    """DB pool knobs + live pool occupancy; no compose/container editing."""
    return _database_pool_response(db)


@router.put("/database-pool")
def save_database_pool(payload: dict, db: Session = Depends(get_db)):
    """Persist + hot-apply `pool_size`, `max_overflow`, `pool_timeout`, `max_total`.

    Values saved in app_settings override DB_POOL_SIZE / DB_POOL_MAX_OVERFLOW /
    DB_POOL_TIMEOUT. Partial updates inherit current effective values.
    `max_total` is a per-process cap on pool_size + max_overflow (0 = снять);
    env DB_POOL_MAX_TOTAL остаётся верхней границей.
    """
    from app.db.database import (
        DATABASE_POOL_SETTING_KEY,
        POOL_CONFIG_FIELDS,
        active_pool_config,
        apply_pool_config,
        merged_pool_config,
        set_pool_max_total,
        validate_pool_value,
    )

    incoming = dict(payload or {})
    allowed = set(POOL_CONFIG_FIELDS) | {"max_total"}
    unknown = sorted(set(incoming) - allowed)
    if unknown:
        raise HTTPException(400, f"unknown pool setting(s): {', '.join(unknown)}")

    updates: dict[str, int] = {}
    for field in POOL_CONFIG_FIELDS:
        if field not in incoming:
            continue
        try:
            updates[field] = validate_pool_value(field, incoming[field])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    cap_update: int | None = None
    if "max_total" in incoming:
        try:
            cap_update = validate_pool_value("max_total", incoming["max_total"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    old_runtime = active_pool_config()
    old_row = db.get(AppSetting, DATABASE_POOL_SETTING_KEY)
    old_saved = dict(old_row.value) if old_row is not None and isinstance(old_row.value, dict) else {}

    if cap_update is not None:
        set_pool_max_total(cap_update)

    # Persist желаемые значения БЕЗ капа: потолок применяется только на
    # рантайме, чтобы снижение/снятие капа возвращало прежний pool_size.
    configured = merged_pool_config(db)
    new_config = {**configured, **updates}
    applied_runtime = apply_pool_config(new_config)

    persisted = dict(old_saved)
    persisted.update(new_config)
    if cap_update is not None:
        if cap_update > 0:
            persisted["max_total"] = cap_update
        else:
            persisted.pop("max_total", None)

    try:
        if old_row is None:
            old_row = AppSetting(key=DATABASE_POOL_SETTING_KEY, value=persisted)
            db.add(old_row)
        else:
            old_row.value = persisted
        db.commit()
    except Exception:
        db.rollback()
        if applied_runtime:
            restore = {k: int(old_runtime.get(k, new_config[k])) for k in POOL_CONFIG_FIELDS}
            apply_pool_config(restore)
        raise

    return _database_pool_response(db)


@router.post("/database-pool/check")
def check_database_pool():
    """Verify DB access + inspect shared Postgres/Pool capacity. No restart."""
    from app.db.database import (
        effective_pool_config,
        pool_settings_supported,
        pool_status,
    )
    from app.db.database import SessionLocal

    warnings: list[str] = []
    database: dict[str, object] = {"connected": False}
    db: Session | None = None
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1")).scalar_one()
        database["connected"] = True

        if db.get_bind().dialect.name == "postgresql":
            max_connections = int(db.execute(text("SHOW max_connections")).scalar_one())
            database["max_connections"] = max_connections

            rows = db.execute(text("SELECT state, count(*) FROM pg_stat_activity GROUP BY state")).all()
            by_state: dict[str, int] = {}
            for state, count in rows:
                by_state[str(state or "none")] = int(count or 0)
            total = sum(by_state.values())
            database["total_connections"] = total
            database["active_connections"] = by_state.get("active", 0)
            database["idle_connections"] = by_state.get("idle", 0)
            database["idle_in_transaction"] = by_state.get("idle in transaction", 0)
            database["idle_in_transaction_aborted"] = by_state.get("idle in transaction (aborted)", 0)
            database["idle_in_transaction_total"] = (
                by_state.get("idle in transaction", 0) + by_state.get("idle in transaction (aborted)", 0)
            )
            database["by_state"] = by_state

            # No container/`psql` needed: identify hung transactions, their last
            # query, age, application/source, locks, and who they are blocking.
            idle_rows = db.execute(text("""
                SELECT
                    pid,
                    usename,
                    application_name,
                    client_addr::text AS client_addr,
                    state,
                    EXTRACT(EPOCH FROM (now() - xact_start))::int AS xact_age_seconds,
                    EXTRACT(EPOCH FROM (now() - state_change))::int AS idle_age_seconds,
                    query_start,
                    wait_event_type,
                    wait_event,
                    left(coalesce(query, ''), 500) AS query
                FROM pg_stat_activity
                WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')
                ORDER BY xact_start NULLS LAST
                LIMIT 50
            """)).mappings().all()
            idle_details = []
            for row in idle_rows:
                item = dict(row)
                query_start = item.get("query_start")
                if hasattr(query_start, "isoformat"):
                    item["query_start"] = query_start.isoformat()
                idle_details.append(item)
            database["idle_in_transaction_details"] = idle_details

            idle_pids = [int(row["pid"]) for row in idle_rows if row.get("pid") is not None]
            idle_locks = []
            if idle_pids:
                lock_rows = db.execute(text("""
                    SELECT
                        l.pid,
                        l.locktype,
                        CASE
                            WHEN l.relation IS NULL THEN NULL
                            ELSE l.relation::regclass::text
                        END AS relation,
                        l.mode,
                        l.granted
                    FROM pg_locks l
                    WHERE l.pid = ANY(:pids)
                    ORDER BY l.pid, l.locktype, l.mode
                    LIMIT 100
                """), {"pids": idle_pids}).mappings().all()
                idle_locks = [dict(row) for row in lock_rows]
            database["idle_in_transaction_locks"] = idle_locks

            blocked_rows = db.execute(text("""
                SELECT
                    a.pid AS blocked_pid,
                    left(coalesce(a.query, ''), 500) AS blocked_query,
                    pg_blocking_pids(a.pid) AS blocking_pids,
                    a.wait_event_type,
                    a.wait_event,
                    EXTRACT(EPOCH FROM (now() - a.query_start))::int AS wait_seconds
                FROM pg_stat_activity a
                WHERE cardinality(pg_blocking_pids(a.pid)) > 0
                ORDER BY a.query_start NULLS LAST
                LIMIT 50
            """)).mappings().all()
            database["blocked"] = [dict(row) for row in blocked_rows]

            if int(database.get("idle_in_transaction") or 0) or int(database.get("idle_in_transaction_aborted") or 0):
                warnings.append("Some Postgres connections are idle in transaction; inspect age, query, locks and blocked connections.")
            if int(database.get("idle_in_transaction_aborted") or 0):
                warnings.append("Some Postgres connections are idle in transaction (aborted); rollback/close the failed transaction.")

            try:
                configured = effective_pool_config(db)
            except Exception:
                configured = {}
            per_worker_capacity = int(configured.get("pool_size", 0)) + int(configured.get("max_overflow", 0))
            database["per_worker_capacity"] = per_worker_capacity
            if per_worker_capacity > max_connections:
                warnings.append(
                    f"Pool size + overflow per worker ({per_worker_capacity}) exceeds Postgres max_connections ({max_connections}); shared workers also compete."
                )
            if int(database.get("idle_in_transaction") or 0):
                warnings.append("Some Postgres connections are idle in transaction; check slow/hung requests.")
    except Exception as exc:  # return a visible check failure instead of a bare 500
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        database["error"] = str(exc)[:500]
        database["error_type"] = type(exc).__name__
    finally:
        if db is not None:
            db.close()

    if not pool_settings_supported():
        warnings.append("Current engine does not expose runtime QueuePool sizing (e.g. SQLite); saved values apply to PostgreSQL QueuePool.")

    return {
        "ok": bool(database.get("connected")) and not database.get("error"),
        "database": database,
        "pool": pool_status(),
        "pool_settings_supported": pool_settings_supported(),
        "warnings": warnings,
    }


@tuning_router.get("/rec-tuning")
def get_rec_tuning(user_id: str | None = None, db: Session = Depends(get_db)):
    """Тюнинг рекомендаций: дефолты (=константы кода), сырое из БД, итог.

    Без user_id — глобал. С user_id — эффект именно этого слушателя
    (дефолты <- глобал <- per-user overlay): то, что реально применит
    волна. Пока скоринг читает константы, итог === дефолты.
    Неизвестных ключей в БД быть не должно (set_flags их отбрасывает),
    но итог всё равно строится только из известной схемы — мусор из БД
    скоринг не уронит.
    """
    from app.services import rec_tuning as _rt

    stored: dict = {}
    user_stored: dict | None = None
    auto_log: list | None = None
    try:
        from app.db.models import AppSetting

        row = db.get(AppSetting, _rt.KEY)
        if row is not None and isinstance(row.value, dict):
            stored = row.value
        uk = _rt._user_key(user_id)
        if uk:
            urow = db.get(AppSetting, uk)
            user_stored = urow.value if urow is not None and isinstance(urow.value, dict) else {}
            try:
                from app.services import auto_tune as _at

                auto_log = _at.get_log(db, str(user_id))
            except Exception:
                auto_log = []
    except Exception:
        stored = {}
    return {"ok": True, "defaults": _rt.DEFAULTS, "user_id": user_id,
            "stored": stored, "user_stored": user_stored,
            "auto_log": auto_log,
            "effective": _rt.get_all(db, user_id)}


@tuning_router.put("/rec-tuning")
def save_rec_tuning(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Сохранить тюнинг рекомендаций: {user_id?, group: {key: value}}.

    Без user_id — пишет глобал (рамки для всех, только админ).
    С user_id — личный оверлей слушателя: админ или владелец токена
    со скоупом sync (плеер правит свои era/depth сам).
    Проверяем, что юзер существует. Неизвестные
    группы/ключи молча отбрасываются, известные — клампятся
    в допустимые диапазоны (см. services/rec_tuning.py).
    `{"reset": true}` — сброс scope к дефолтам (строка в БД удаляется).
    """
    from app.services import rec_tuning as _rt

    body = dict(payload or {})
    user_id = body.pop("user_id", None) or None
    _tuning_write_allowed(request, str(user_id) if user_id else None)
    if user_id is not None:
        from app.db.models import MediaUser

        if db.get(MediaUser, str(user_id)) is None:
            from fastapi import HTTPException as _HE

            raise _HE(404, "user not found")
        user_id = str(user_id)
    if body.get("reset") is True:
        effective = _rt.reset_flags(db, user_id)
        return {"ok": True, "reset": True, "user_id": user_id,
                "effective": effective}
    effective = _rt.set_flags(body, db, user_id)
    return {"ok": True, "user_id": user_id, "effective": effective}


@router.get("/security")
def get_security(db: Session = Depends(get_db)):
    """Флаги безопасности. Ключевой — «доверять локальной сети»."""
    from app.core.config import get_settings as _gs
    from app.services import api_tokens as _tokens

    row = db.get(AppSetting, "security")
    val = row.value if row and isinstance(row.value, dict) else {}
    env_token = (_gs().brain_api_token or "").strip()
    total = _tokens.count_tokens(db)
    return {
        "ok": True,
        "lan_admin_enabled": bool(val.get("lan_admin_enabled", False)),
        "env_token_configured": bool(env_token),
        "tokens_count": total,
        # auth фактически выключен = нет ни env-токена, ни токенов в БД
        "auth_active": bool(env_token) or total > 0,
    }


@router.put("/security")
def put_security(payload: dict, db: Session = Depends(get_db)):
    """«Доверять локальной сети»: вернуть режим, где без токена доступно всё.

    Выключено по умолчанию намеренно: иначе любой, кто дотянулся до порта 8000,
    считается админом и может сам себе выпустить admin-токен. Включать стоит
    только если API физически недоступен извне.
    """
    row = db.get(AppSetting, "security")
    val = dict(row.value) if row and isinstance(row.value, dict) else {}
    if "lan_admin_enabled" in (payload or {}):
        val["lan_admin_enabled"] = bool(payload.get("lan_admin_enabled"))
    if row is None:
        db.add(AppSetting(key="security", value=val))
    else:
        row.value = val
    db.commit()
    return {"ok": True, "lan_admin_enabled": bool(val.get("lan_admin_enabled", False))}


@router.post("/bootstrap")
def bootstrap(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Обмен одноразового кода первого запуска на admin-токен.

    Пока в системе нет ни одного токена, обычные bootstrap-эндпоинты требуют
    код из лога backend. Веб вводит его один раз здесь и дальше ходит обычным
    Bearer-токеном, как раньше.
    """
    from app.services import api_tokens as _tokens
    from app.services import bootstrap as _bootstrap
    from app.services import rate_limit as _rate

    if not _bootstrap.is_open_mode(db):
        raise HTTPException(400, "Bootstrap уже завершён: в системе есть токен или задан BRAIN_API_TOKEN")
    allowed, wait = _rate.hit(f"bootstrap:{_rate.client_ip(request)}", 10, 300)
    if not allowed:
        raise HTTPException(429, f"Слишком много попыток. Повторите через {wait} c")
    code = str((payload or {}).get("code") or "")
    if not _bootstrap.verify_code(db, code):
        raise HTTPException(
            403,
            "Неверный или просроченный код. Возьмите свежий в логе backend "
            "(docker compose logs backend | grep BOOTSTRAP); если код истёк — "
            "перезапустите backend.",
        )
    created = _tokens.create_token(db, None, "web bootstrap", ["admin"])
    _bootstrap.clear_code(db)
    return {"ok": True, **created}


@router.get("/tokens/meta")
def tokens_meta(db: Session = Depends(get_db)):
    """Мета для UI: скоупы, пресеты, задан ли env-токен, сколько токенов."""
    from app.core.config import get_settings as _gs
    from app.services import api_tokens as _tokens
    from app.services import bootstrap as _bootstrap

    return {
        "scopes": dict(_tokens.SCOPES),
        "presets": {k: {"label": v["label"], "desc": v["desc"], "scopes": v["scopes"]}
                    for k, v in _tokens.PRESETS.items()},
        "env_token_configured": bool((_gs().brain_api_token or "").strip()),
        "count": _tokens.count_tokens(db),
        "bootstrap_required": _bootstrap.is_open_mode(db),
    }


@router.get("/tokens")
def tokens_list(owner_user_id: str | None = None, db: Session = Depends(get_db)):
    """Список токенов (без секретов). Фильтр по юзеру — для вкладки per-user."""
    from app.services import api_tokens as _tokens

    return {"tokens": _tokens.list_tokens(db, owner_user_id)}


@router.post("/tokens")
def tokens_create(payload: dict, db: Session = Depends(get_db)):
    """Создать токен. Ответ содержит plaintext ОДИН раз — показать и скопировать."""
    from app.services import api_tokens as _tokens

    name = str((payload or {}).get("name") or "mobile")
    scopes = list((payload or {}).get("scopes") or [])
    owner = (payload or {}).get("owner_user_id") or (payload or {}).get("user_id")
    try:
        res = _tokens.create_token(db, str(owner) if owner else None, name, scopes)
    except ValueError as e:
        from fastapi import HTTPException as _HE

        raise _HE(404, str(e))
    return {"ok": True, **res}


@router.patch("/tokens/{token_id}")
def tokens_toggle(token_id: str, payload: dict, db: Session = Depends(get_db)):
    from app.services import api_tokens as _tokens

    enabled = bool((payload or {}).get("enabled", True))
    res = _tokens.set_enabled(db, token_id, enabled)
    if res is None:
        from fastapi import HTTPException as _HE

        raise _HE(404, "not found")
    return {"ok": True, "token": res}


@router.delete("/tokens/{token_id}")
def tokens_delete(token_id: str, db: Session = Depends(get_db)):
    from app.services import api_tokens as _tokens

    if not _tokens.delete_token(db, token_id):
        from fastapi import HTTPException as _HE

        raise _HE(404, "not found")
    return {"ok": True}


def _subsonic_auth_params(user: str, password: str) -> dict:
    import hashlib as _hl
    import secrets as _sec

    salt = _sec.token_hex(6)
    return {
        "u": user,
        "t": _hl.md5(f"{password}{salt}".encode()).hexdigest(),
        "s": salt,
        "v": "1.16.1",
        "c": "KumaFlowBrain",
        "f": "json",
    }


# Ограничитель попыток входа: POST /api/settings/login открыт по необходимости
# (иначе некуда войти), но он обменивает пароль Navidrome на API-токен, а у
# админа Navidrome этот токен — admin. Без ограничения перебор паролей через
# мозг равносилен получению админа. Счётчик теперь общий (Redis): при двух
# воркерах попытки не удваиваются, рестарт его не сбрасывает.
_LOGIN_MAX_ATTEMPTS = 10
_LOGIN_WINDOW_SEC = 300.0


def _enforce_login_rate_limit(request: Request, username: str = "") -> None:
    from fastapi import HTTPException

    from app.services import rate_limit as _rate

    # Ключ включает логин: чужие неудачные попытки не блокируют вход всем.
    login = str(username or "").strip().lower()[:64] or "-"
    key = f"login:{_rate.client_ip(request)}:{login}"
    allowed, wait = _rate.hit(key, int(_LOGIN_MAX_ATTEMPTS), int(_LOGIN_WINDOW_SEC))
    if not allowed:
        raise HTTPException(429, f"Слишком много попыток входа. Повторите через {wait} c")


async def _navidrome_check(url: str, username: str, password: str) -> dict:
    """Проверка логина/пароля в Navidrome + флаг админа.

    Возвращает {ok, is_admin, error}. Пароль используется один раз и забывается.
    Админ определяется через getUser (доступен только админам): получилось
    и adminRole true — админ, иначе обычный юзер.
    """
    import httpx

    base = (url or "").strip().rstrip("/")
    if not base.startswith("http"):
        base = "http://" + base
    params = _subsonic_auth_params(username, password)
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            r = await client.get(f"{base}/rest/ping.view", params=params)
            try:
                sr = r.json().get("subsonic-response", {})
            except Exception:
                return {"ok": False, "is_admin": False, "error": f"HTTP {r.status_code}"}
            if sr.get("status") != "ok":
                err = (sr.get("error") or {}).get("message") or "неверный логин или пароль"
                return {"ok": False, "is_admin": False, "error": str(err)[:200]}
            # пинг ок — пробуем getUser для флага админа
            is_admin = False
            try:
                r2 = await client.get(f"{base}/rest/getUser.view",
                                      params={**params, "username": username})
                u = r2.json().get("subsonic-response", {}).get("user", {})
                is_admin = bool(u.get("adminRole", False))
            except Exception:
                is_admin = False
            return {"ok": True, "is_admin": is_admin, "error": ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "is_admin": False, "error": str(e)[:200]}


@router.post("/login")
async def login(payload: dict, request: Request, db: Session = Depends(get_db)):
    """Вход по логину/паролю Navidrome — в обмен выдаём API-токен.

    Пароль используется один раз для проверки и НЕ хранится — кроме opt-in
    `remember=true` (чекбокс на экране входа): тогда шифруем его в сейф
    (`UserCredential`, ключ `TASTE_VAULT_KEY`/авто-ключ) для ночного
    автообновления вкусов. Без согласия — как раньше, только проверка.
    Админы Navidrome получают admin-токен, остальные — мобильный набор
    (волна + синк + обложки + плейлисты), привязанный к их юзеру.

    Эндпоинт открыт (иначе не было бы входа), поэтому ограничен по частоте:
    без этого перебор паролей Navidrome через мозг = получение admin-токена.
    """
    import uuid as _uuid

    from app.db.models import MediaUser
    from app.services import api_tokens as _tokens
    from app.services.media_server import get_media_server_config

    username = str((payload or {}).get("username") or "").strip()
    password = str((payload or {}).get("password") or "")
    device = str((payload or {}).get("device") or "web").strip()[:64] or "web"
    remember = bool((payload or {}).get("remember", False))
    _enforce_login_rate_limit(request, username)
    if not username or not password:
        return {"ok": False, "error": "Укажите логин и пароль"}
    try:
        cfg = get_media_server_config(db)
    except Exception:
        cfg = {}
    url = (cfg.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "Медиа-сервер не настроен (сначала Настройки → Подключения)"}
    chk = await _navidrome_check(url, username, password)
    if not chk.get("ok"):
        return {"ok": False, "error": chk.get("error") or "Navidrome отклонил логин/пароль"}
    is_admin = bool(chk.get("is_admin"))
    # find-or-create MediaUser без импорта вкусов (быстро)
    from app.services.media_server import resolve_active_server

    server = resolve_active_server(db)
    db.commit()
    u = db.query(MediaUser).filter_by(server_id=server.id, external_id=username[:128]).first()
    if u is None:
        u = MediaUser(id=str(_uuid.uuid4()), server_id=server.id,
                      external_id=username[:128], username=username[:128],
                      is_admin=is_admin)
        db.add(u)
        db.commit()
        db.refresh(u)
    scopes = ["admin"] if is_admin else list(_tokens.PRESETS["mobile"]["scopes"])
    created = _tokens.create_token(db, str(u.id), f"{device} · {username}"[:128], scopes)
    vault_stored: bool | str = False
    if remember:
        # Пароль уже проверен выше (Navidrome ответил ok) — безопасно шифровать.
        # Best-effort: сейф не должен валить вход.
        from app.db.models import UserCredential as _UC
        from app.services import vault as _vault

        try:
            _vault.ensure_vault_key()
            blob = _vault.encrypt_password(password)
            row = db.query(_UC).filter_by(user_id=str(u.id)).first()
            if row is None:
                db.add(_UC(user_id=str(u.id), enc_password=blob))
            else:
                row.enc_password = blob
            db.commit()
            vault_stored = True
        except Exception as e:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:
                pass
            vault_stored = f"не запомнился: {str(e)[:160]}"
    return {"ok": True, "token": created["token"], "user": {"id": str(u.id), "username": u.username},
            "is_admin": is_admin, "scopes": created["scopes"], "vault_stored": vault_stored}


@router.get("/whoami")
def whoami(request: Request, db: Session = Depends(get_db)):
    """Кто этот браузер: валиден ли сохранённый токен, закрыт ли API.

    Всегда 200 (без 401) — gate в вебе решает, показывать ли окно логина.
    """
    from app.core.config import get_settings as _gs
    from app.services import api_tokens as _tokens
    from app.services import bootstrap as _bootstrap

    env_token = (_gs().brain_api_token or "").strip()
    total = _tokens.count_tokens(db)
    locked = bool(env_token) or total > 0
    bootstrap_required = _bootstrap.is_open_mode(db)
    if bootstrap_required:
        # Если код истёк/потерялся (например, удалили последний токен),
        # whoami создаст новый и напечатает его в лог. Иначе UI просил бы код,
        # которого нигде нет.
        try:
            import logging as _logging

            _code = _bootstrap.ensure_code(db)
            if _code:
                _logging.getLogger("kumaflow").warning(
                    "BOOTSTRAP CODE: %s — введите его в веб (действует %s мин)",
                    _code, _bootstrap.TTL_MINUTES,
                )
        except Exception:
            pass
    got = ""
    try:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    except Exception:
        got = ""
    import hmac as _hmac

    if got and env_token and _hmac.compare_digest(got, env_token):
        return {"ok": True, "logged_in": True, "is_admin": True,
                "owner_user_id": None, "prefix": "env",
                "locked": True, "tokens_exist": total > 0, "env_configured": True,
                "bootstrap_required": False}
    info = _tokens.verify(db, got) if got else None
    if info is None:
        return {"ok": True, "logged_in": False, "is_admin": False,
                "owner_user_id": None, "prefix": "",
                "locked": locked, "tokens_exist": total > 0,
                "env_configured": bool(env_token),
                "bootstrap_required": bootstrap_required}
    prefix = ""
    try:
        from app.db.models import ApiToken

        r = db.get(ApiToken, info["token_id"])
        prefix = (r.prefix or "") if r else ""
    except Exception:
        pass
    return {"ok": True, "logged_in": True, "is_admin": bool(info.get("is_admin")),
            "owner_user_id": info.get("owner_user_id"), "prefix": prefix,
            "locked": locked, "tokens_exist": total > 0,
            "env_configured": bool(env_token),
            "bootstrap_required": bootstrap_required}


# ---------------------------------------------------------------------------
# Тяжёлые функции: recall / ranker / warm. Всё по умолчанию ВЫКЛЮЧЕНО.
# Роутер уже под require_admin — отдельная проверка не нужна.
# ---------------------------------------------------------------------------

_HEAVY_GROUPS = ("recall", "ranker", "warm")
_HEAVY_MODULES = {"recall": "recall", "ranker": "ranker", "warm": "warm_batch"}


def _heavy_module(name: str):
    from importlib import import_module
    return import_module(f"app.services.{_HEAVY_MODULES.get(name, name)}")


def _heavy_status(db: Session) -> dict:
    out: dict = {"ok": True, "defaults_off": True}
    for name in _HEAVY_GROUPS:
        try:
            mod = _heavy_module(name)
            st = mod.status(db)
            flags = st.get("flags") if isinstance(st, dict) else {}
            out[name] = {"available": True, **(st if isinstance(st, dict) else {}),
                         "enabled": bool((flags or {}).get("enabled"))}
        except Exception as e:  # noqa: BLE001
            out[name] = {"available": False, "enabled": False,
                         "error": str(e)[:240]}
    # 0.5.17: CLAP-теги (zero-shot) — по умолчанию включены, но без
    # собранных тегов сервис просто ничего не отдаёт (лёгкий статус).
    try:
        from app.services import clap_tags as _ct
        tst = _ct.status(db)
        out["tags"] = {"available": True, **tst,
                       "enabled": bool((tst.get("flags") or {}).get("enabled"))}
    except Exception as e:  # noqa: BLE001
        out["tags"] = {"available": False, "enabled": False,
                       "error": str(e)[:240]}
    try:
        from app.services import clap_multi as _cm
        mst = _cm.status(db)
        out["multiwin"] = {"available": True, **mst}
    except Exception as e:  # noqa: BLE001
        out["multiwin"] = {"available": False, "error": str(e)[:240]}
    return out


@router.get("/heavy")
def get_heavy(db: Session = Depends(get_db)):
    """Состояние тяжёлых функций + флаги. Ничего не запускает и не грузит."""
    return _heavy_status(db)


@router.put("/heavy")
def save_heavy(payload: dict, db: Session = Depends(get_db)):
    """Включить/выключить тяжёлые функции. Принимает только известные поля.

    Пример: {"recall": {"enabled": true, "knn": 150},
             "ranker": {"enabled": false, "weight": 0.25},
             "warm":   {"enabled": false}}
    """
    body = payload or {}
    for name in _HEAVY_GROUPS:
        patch = body.get(name)
        if not isinstance(patch, dict):
            continue
        try:
            _heavy_module(name).set_flags(db, patch)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"{name}: {str(e)[:200]}")
    # 0.5.17: настройки CLAP-тегов (enabled/min_score/max_tags/...).
    _tags_patch = body.get("tags")
    if isinstance(_tags_patch, dict):
        try:
            from app.services import clap_tags as _ct
            _ct.set_flags(db, _tags_patch)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"tags: {str(e)[:200]}")
    return _heavy_status(db)


@router.post("/heavy/ranker/train")
def heavy_ranker_train():
    """Запустить переобучение ранкера в фоне (не блокирует запрос)."""
    try:
        started = bool(_heavy_module("ranker").train_now())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"ranker: {str(e)[:200]}")
    return {"ok": True, "started": started}


@router.post("/heavy/recall/reload")
def heavy_recall_reload():
    """Сбросить кэши recall (матрица/co-occurrence/playable id)."""
    try:
        _heavy_module("recall").invalidate()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"recall: {str(e)[:200]}")
    return {"ok": True}


@router.post("/heavy/tags/backfill")
def heavy_tags_backfill(payload: dict | None = None, db: Session = Depends(get_db)):
    """0.5.17: zero-shot CLAP-теги по готовым аудио-эмбеддингам.

    По умолчанию запускает в фоне (не блокирует HTTP). `{sync:true}` —
    дождаться результата (для тестов/небольшой библиотеки), `limit` —
    сколько треков разметить за раз, `force` — пересчитать уже размеченные.
    """
    body = payload or {}
    try:
        limit = max(0, int(body.get("limit") or 0))
    except (TypeError, ValueError):
        limit = 0
    force = bool(body.get("force"))
    sync = bool(body.get("sync"))
    from app.services import clap_tags as _ct
    if sync:
        res = _ct.backfill(db, limit=limit, force=force)
        try:
            st = _ct.status(db)
        except Exception:
            st = {}
        return {"ok": bool(res.get("ok")), "started": False,
                "result": res, "status": st}
    started = False
    try:
        started = bool(_ct.run_backfill_bg(limit=limit, force=force))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"tags: {str(e)[:200]}")
    return {"ok": True, "started": started,
            "status": _ct.status(db)}


@router.get("/heavy/clap-mw")
def heavy_clap_mw_status(db: Session = Depends(get_db)):
    """0.5.19: прогресс multi-window CLAP (2–3 окна → один вектор)."""
    from app.services import clap_multi as _cm
    return _cm.status(db)


@router.post("/heavy/clap-mw")
def heavy_clap_mw_run(payload: dict | None = None,
                      db: Session = Depends(get_db)):
    """Запустить пересчёт multi-window CLAP (тяжёлый по CPU, фоном).

    `{limit, batch, sync}`: limit=0 — все pending; sync=true — дождаться
    (для тестов/небольшой пачки). Прогресс/итог видны в GET /heavy/clap-mw.
    """
    from app.services import clap_multi as _cm
    body = payload or {}
    try:
        limit = max(0, int(body.get("limit") or 0))
    except (TypeError, ValueError):
        limit = 0
    try:
        batch = max(1, min(int(body.get("batch") or 25), 200))
    except (TypeError, ValueError):
        batch = 25
    if bool(body.get("sync")):
        res = _cm.backfill_sync(db, limit=limit, batch=batch)
        return {"ok": bool(res.get("ok")), "started": False,
                "result": res, "status": _cm.status(db)}
    started = _cm.start_background(db, limit=limit, batch=batch)
    return {"ok": True, "started": started,
            "already_running": not started, "status": _cm.status(db)}


@router.get("/heavy/replay")
def heavy_replay_status(db: Session = Depends(get_db)):
    """0.5.17.1: последний replay-бенчмарк волны, baseline и Δ по каналам."""
    from app.services import replay_job as _rj
    return _rj.status(db)


@router.post("/heavy/replay")
def heavy_replay_run(payload: dict | None = None, db: Session = Depends(get_db)):
    """Запустить оффлайн replay-бенчмарк (read-only по PlayEvent).

    По умолчанию в фоне (веб опрашивает GET /heavy/replay). `sync:true` —
    дождаться результата (тесты/небольшая база). `save_baseline:true` —
    записать этот прогон как baseline для следующих сравнений.
    """
    from app.services import replay_job as _rj

    body = payload or {}
    try:
        max_events = int(body.get("max_events") or 120000)
    except (TypeError, ValueError):
        max_events = 120000
    max_events = max(100, min(max_events, 500000))
    try:
        top_k = int(body.get("top_k") or 50)
    except (TypeError, ValueError):
        top_k = 50
    top_k = max(5, min(top_k, 200))
    user_id = str(body.get("user_id") or "").strip() or None
    save_baseline = bool(body.get("save_baseline"))
    if bool(body.get("sync")):
        res = _rj.run_sync(db, user_id=user_id, max_events=max_events,
                           top_k=top_k, save_baseline=save_baseline)
        return {"ok": True, "started": False, "result": res,
                "status": _rj.status(db)}
    started = _rj.start_background(db, user_id=user_id, max_events=max_events,
                                   top_k=top_k, save_baseline=save_baseline)
    return {"ok": True, "started": started,
            "already_running": not started, "status": _rj.status(db)}


@router.post("/heavy/replay/baseline")
def heavy_replay_baseline(payload: dict | None = None,
                          db: Session = Depends(get_db)):
    """Сохранить последний прогон как baseline или сбросить (`clear:true`)."""
    from app.services import replay_job as _rj

    body = payload or {}
    try:
        st = _rj.set_baseline(db, clear=bool(body.get("clear")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"replay baseline: {str(e)[:200]}")
    return {"ok": True, "status": st}


@router.get("/heavy/wave-eval")
def heavy_wave_eval_status(db: Session = Depends(get_db)):
    """0.5.20: последняя оффлайн-оценка волны (Recall@10/20, nDCG@10, AUC), baseline и Δ."""
    from app.services import wave_eval_job as _we

    return _we.status(db)


@router.post("/heavy/wave-eval")
def heavy_wave_eval_run(payload: dict | None = None, db: Session = Depends(get_db)):
    """Посчитать метрики волны по RecommendationFeedback (read-only).

    ``{days, limit, user_id, save_baseline}``. Расчёт по 20–50k строк быстрый,
    поэтому синхронный; statement_timeout поднят на случай медленной БД.
    """
    from app.db.database import allow_long_statements
    from app.services import wave_eval_job as _we

    body = payload or {}
    try:
        days = int(body.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    try:
        limit = int(body.get("limit") or 50000)
    except (TypeError, ValueError):
        limit = 50000
    user_id = str(body.get("user_id") or "").strip() or None
    allow_long_statements(db, 120000)
    res = _we.run_sync(db, days=days, limit=limit, user_id=user_id,
                       save_baseline=bool(body.get("save_baseline")))
    return {"ok": True, "result": res, "status": _we.status(db)}


@router.post("/heavy/wave-eval/baseline")
def heavy_wave_eval_baseline(payload: dict | None = None,
                             db: Session = Depends(get_db)):
    """Сохранить последний расчёт как baseline или сбросить (``clear:true``)."""
    from app.services import wave_eval_job as _we

    body = payload or {}
    try:
        st = _we.set_baseline(db, clear=bool(body.get("clear")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"wave-eval baseline: {str(e)[:200]}")
    return {"ok": True, "status": st}


@router.get("/heavy/wave-experiment")
def heavy_wave_experiment_status(db: Session = Depends(get_db)):
    """0.5.20: авто-эксперимент adaptive-сидов (off/shadow/active, force, winner) + метрики."""
    from app.services import wave_experiment as _we

    return _we.status(db)


@router.post("/heavy/wave-experiment")
def heavy_wave_experiment_set(payload: dict | None = None, db: Session = Depends(get_db)):
    """Управление авто-экспериментом: ``{mode, force, winner, p}``.

    mode=off — kill-switch (legacy), force=0|1 — ручной override поверх auto,
    force=null — вернуть авто. Ручной seed_session_adaptive=1 всегда главнее.
    """
    from app.services import wave_experiment as _we

    try:
        _we.set_config(db, payload or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _we.status(db)


@router.post("/heavy/wave-experiment/eval")
def heavy_wave_experiment_eval(payload: dict | None = None, db: Session = Depends(get_db)):
    """Принудительно посчитать метрики по вариантам и принять авто-решение (shadow/active)."""
    from app.db.database import allow_long_statements
    from app.services import wave_experiment as _we

    body = payload or {}
    try:
        days = int(body.get("days") or 14)
    except (TypeError, ValueError):
        days = 14
    allow_long_statements(db, 120000)
    res = _we.auto_tick(db, force=True, days=days)
    return {"ok": True, "tick": res, "status": _we.status(db)}


@router.get("/heavy/verify")
def heavy_verify(db: Session = Depends(get_db)):
    """Лёгкая read-only проверка готовности — без загрузки матрицы и обучения.

    Это тот же смысл, что `python -m app.verify_recall` без `--full`:
    покрытие библиотеки, CLAP, feedback для ранкера и Redis. Тяжёлые секции
    (матрица/k-NN/co-occurrence/датасет) намеренно не запускаются из веба.
    """
    import time as _time
    from sqlalchemy import func as _func
    from app.db.models import (Track, TrackFeatures, TrackEmbedding,
                               RecommendationFeedback)

    warnings: list[str] = []
    n_tracks = int(db.query(Track).count() or 0)
    n_feat = int(db.query(TrackFeatures).filter(
        TrackFeatures.skip_reason.is_(None)).count() or 0)
    n_skipped = int(db.query(TrackFeatures).filter(
        TrackFeatures.skip_reason.is_not(None)).count() or 0)

    emb: dict[str, int] = {}
    for model, in db.query(TrackEmbedding.model).distinct().all():
        emb[str(model)] = int(db.query(TrackEmbedding).filter(
            TrackEmbedding.model == model).count() or 0)
    clap_n = int(emb.get("clap_audio", 0) or 0)
    clap_text_n = int(emb.get("clap_text", 0) or 0)
    clap_pct = (100.0 * clap_n / n_tracks) if n_tracks else 0.0
    clap_text_pct = (100.0 * clap_text_n / n_tracks) if n_tracks else 0.0
    # 512 — типичная размерность CLAP; для оценки RAM этого достаточно.
    ram_mb_est = clap_n * 512 * 4 / 1e6

    total_fb = int(db.query(RecommendationFeedback).count() or 0)
    by_outcome: dict[str, int] = {}
    try:
        rows = db.query(RecommendationFeedback.outcome, _func.count()).filter(
            RecommendationFeedback.outcome.isnot(None)
        ).group_by(RecommendationFeedback.outcome).all()
        by_outcome = {str(o): int(c) for o, c in rows}
    except Exception:
        by_outcome = {}
    decided = sum(by_outcome.values())
    early = int(by_outcome.get("early_skip", 0) or 0) + int(
        by_outcome.get("disliked", 0) or 0)
    # Грубая оценка: точный датасет строится в ranker.build_dataset (--full).
    ranker_ready = decided >= 1500 and early >= 150

    redis_res: dict = {"ok": False}
    try:
        import redis as _redis
        from app.core.config import get_settings as _gs
        r = _redis.from_url(_gs().redis_url, socket_connect_timeout=1.5,
                            socket_timeout=1.5)
        try:
            t0 = _time.monotonic()
            r.ping()
            redis_res = {"ok": True,
                         "ping_ms": round((_time.monotonic() - t0) * 1000, 1)}
        finally:
            try:
                r.close()
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        redis_res = {"ok": False, "error": str(e)[:200]}

    tags_st: dict = {}
    try:
        from app.services import clap_tags as _ct_v
        tags_st = _ct_v.status(db)
    except Exception as e:  # noqa: BLE001
        tags_st = {"error": str(e)[:200]}
    mw_st: dict = {}
    try:
        from app.services import clap_multi as _cm_v
        mw_st = _cm_v.status(db)
    except Exception as e:  # noqa: BLE001
        mw_st = {"error": str(e)[:200]}
    if clap_n and int(mw_st.get("windowed") or 0) < clap_n:
        _mw_pct = float(mw_st.get("coverage_pct") or 0.0)
        warnings.append(
            f"Multi-window CLAP: {mw_st.get('windowed', 0)}/{clap_n} "
            f"({_mw_pct:.1f}%) — можно пересчитать в «Тяжёлых функциях» "
            "или `python -m app.backfill_clap_multi` (пока используется "
            "старый single-window вектор).")
    if clap_n and int(tags_st.get("tagged") or 0) == 0:
        warnings.append(
            "CLAP-теги не собраны — запустите «Собрать теги» в «Тяжёлых "
            "функциях» или `python -m app.backfill_clap_tags`.")
    elif clap_n and float(tags_st.get("coverage_pct") or 0.0) < 50.0:
        warnings.append(
            f"CLAP-теги покрывают {float(tags_st.get('coverage_pct') or 0.0):.1f}% "
            "аудио-эмбеддингов — доберите фоновой задачей.")
    if n_tracks and clap_n == 0 and clap_text_n == 0:
        warnings.append("CLAP не заполнен — k-NN канал recall не заработает.")
    elif n_tracks and clap_n == 0:
        warnings.append(
            "CLAP-аудио не заполнен — k-NN/гибрид не заработают, "
            f"текстовые эмбеддинги есть у {clap_text_pct:.1f}%.")
    elif n_tracks and clap_pct < 50.0:
        warnings.append(
            f"CLAP-аудио покрыт только {clap_pct:.1f}% — recall видит часть библиотеки.")
    if n_tracks and n_feat < n_tracks * 0.8:
        warnings.append(
            f"Sonic-анализ покрыт {100.0 * n_feat / n_tracks:.1f}% — "
            "часть аудио-признаков обнулена.")
    if n_skipped:
        warnings.append(
            f"Пропущено при анализе: {n_skipped} треков (длинные/битые/нет файла).")
    if not ranker_ready:
        warnings.append(
            f"Ранкеру мало данных: {decided} размеченных показов / "
            f"{early} ранних скипов (нужно ≥1500 / ≥150).")
    if not redis_res.get("ok"):
        warnings.append("Redis недоступен — тёплые пачки не включатся.")

    return {
        "ok": True,
        "tracks": {
            "total": n_tracks,
            "analyzed": n_feat,
            "skipped": n_skipped,
            "analyzed_pct": round(100.0 * n_feat / n_tracks, 1) if n_tracks else 0.0,
        },
        "embeddings": emb,
        "clap": {"model": "clap_audio", "count": clap_n,
                 "coverage_pct": round(clap_pct, 1),
                 "text_count": clap_text_n,
                 "text_coverage_pct": round(clap_text_pct, 1),
                 "ram_mb_est": round(ram_mb_est, 1)},
        "feedback": {"total": total_fb, "decided": decided,
                     "by_outcome": by_outcome,
                     "ranker_ready": ranker_ready,
                     "ranker_min_rows": 1500, "ranker_min_pos": 150},
        "tags": {k: tags_st.get(k) for k in (
            "model", "prompt_count", "prompt_ready", "prompt_error",
            "embeddings", "tagged", "coverage_pct", "avg_tags",
            "running", "last", "error", "categories")},
        "multiwin": mw_st,
        "redis": redis_res,
        "warnings": warnings,
    }
