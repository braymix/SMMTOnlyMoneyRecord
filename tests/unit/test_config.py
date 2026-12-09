from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import MetaLogin, Settings

BASE = {"_env_file": None}


def make(**kw: object) -> Settings:
    return Settings(**BASE, **kw)  # type: ignore[arg-type]


def test_dev_defaults_are_permissive() -> None:
    s = make()
    assert not s.is_prod
    assert s.meta_api_version == "v27.0"
    assert s.public_base_url == "http://localhost:8000"


def test_prod_rejects_missing_and_placeholder_secrets() -> None:
    with pytest.raises(ValidationError) as err:
        make(
            app_env="prod", app_host="igautopost.185-91-127-214.sslip.io", session_secret="CAMBIAMI"
        )
    msg = str(err.value)
    assert "SESSION_SECRET contiene ancora il valore d'esempio" in msg
    assert "TOKEN_ENCRYPTION_KEY mancante" in msg


def test_prod_ok(settings: Settings) -> None:
    data = settings.model_dump()
    for k, v in data.items():
        if hasattr(v, "get_secret_value"):
            data[k] = v.get_secret_value()
    data.update(
        app_env="prod",
        admin_password_hash="$argon2id$v=19$m=65536,t=3,p=4$abc$def",
        vapid_public_key="pub",
        vapid_private_key="priv",
    )
    s = Settings(_env_file=None, **data)  # type: ignore[call-arg]
    assert s.is_prod
    assert s.oauth_redirect_uri == "https://test.example.org/auth/meta/callback"


def test_secrets_not_in_repr(settings: Settings) -> None:
    assert "appsecret" not in repr(settings)
    assert settings.fernet_keys
    assert settings.fernet_keys[0] not in repr(settings)


@pytest.mark.parametrize("bad", ["26.0", "vX", "latest"])
def test_api_version_validated(bad: str) -> None:
    with pytest.raises(ValidationError):
        make(meta_api_version=bad)


def test_app_host_without_scheme() -> None:
    with pytest.raises(ValidationError, match="senza https"):
        make(app_host="https://x.org")
    assert make(app_host="x.org/").app_host == "x.org"


def test_graph_base_and_derived() -> None:
    assert make().meta_graph_base == "https://graph.instagram.com/v27.0"
    assert make(meta_login=MetaLogin.FACEBOOK).meta_graph_base == "https://graph.facebook.com/v27.0"
    s = make(token_encryption_key=" a , b ,")
    assert s.fernet_keys == ["a", "b"]
    assert not s.telegram_enabled
    assert make(telegram_bot_token="t", telegram_chat_id="1").telegram_enabled
    assert not s.push_enabled


def test_env_example_parses_and_is_rejected_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    """`.env.example` è valido come sintassi, ma in produzione i CAMBIAMI bloccano l'avvio."""
    from pathlib import Path

    example = Path(__file__).resolve().parents[2] / ".env.example"
    for key in list(__import__("os").environ):
        if key.startswith(("APP_", "META_", "VAPID_", "MEDIA_", "ADMIN_")):
            monkeypatch.delenv(key, raising=False)
    dev = Settings(_env_file=example, app_env="dev")  # type: ignore[call-arg]
    assert dev.app_host == "igautopost.185-91-127-214.sslip.io"
    assert dev.meta_api_version == "v27.0"
    assert dev.dry_run is False
    with pytest.raises(ValueError, match="ADMIN_PASSWORD_HASH contiene ancora"):
        Settings(_env_file=example, app_env="prod")  # type: ignore[call-arg]
