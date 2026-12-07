from app.db.database import SessionLocal
from app.services.media_server import get_media_server_config, save_media_server_config


def test_clear_token_allows_password_auth():
    session = SessionLocal()
    payload = {
        "type": "navidrome",
        "url": "http://music.invalid",
        "user": "user",
        "password": "password-placeholder",
        "token": "api-key-placeholder",
    }
    save_media_server_config(session, payload)
    cfg = get_media_server_config(session, include_secrets=True)
    assert cfg["token"] == "api-key-placeholder"

    # Empty token alone preserves the saved secret.
    save_media_server_config(session, {**payload, "token": ""})
    cfg = get_media_server_config(session, include_secrets=True)
    assert cfg["token"] == "api-key-placeholder"

    # Explicit flag clears it, so login/password is used again.
    save_media_server_config(session, {**payload, "token": "", "clear_token": True})
    cfg = get_media_server_config(session, include_secrets=True)
    masked = get_media_server_config(session, include_secrets=False)
    assert cfg["token"] == ""
    assert masked["has_token"] is False
    assert cfg["password"] == "password-placeholder"
