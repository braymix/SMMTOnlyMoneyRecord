from __future__ import annotations

from typer.testing import CliRunner

from app.auth.passwords import verify_password
from cli.main import app

runner = CliRunner()


def test_gen_keys_prints_all_env_lines() -> None:
    result = runner.invoke(app, ["gen-keys"])
    assert result.exit_code == 0
    keys = {line.split("=", 1)[0] for line in result.stdout.strip().splitlines()}
    assert keys == {
        "SESSION_SECRET",
        "TOKEN_ENCRYPTION_KEY",
        "MEDIA_SIGNING_KEY",
        "VAPID_PUBLIC_KEY",
        "VAPID_PRIVATE_KEY",
    }


def test_hash_password_from_stdin() -> None:
    result = runner.invoke(app, ["hash-password", "--stdin"], input="password-molto-lunga\n")
    assert result.exit_code == 0
    line = result.stdout.strip()
    assert line.startswith("ADMIN_PASSWORD_HASH='$argon2id$")
    hashed = line.split("=", 1)[1].strip("'")
    assert verify_password(hashed, "password-molto-lunga")
    assert "password-molto-lunga" not in result.stdout


def test_hash_password_too_short() -> None:
    result = runner.invoke(app, ["hash-password", "--stdin"], input="corta\n")
    assert result.exit_code == 1
