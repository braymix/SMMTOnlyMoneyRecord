from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app.auth.crypto import SecretToken, TokenCipher, TokenCryptoError
from app.auth.keys import generate_env_secrets, generate_vapid_keypair
from app.auth.passwords import hash_password, verify_password

TOKEN = "IGAAexampleLongLivedToken1234567890abcdef"


def test_roundtrip_and_ciphertext_hides_token(fernet_key: str) -> None:
    cipher = TokenCipher([fernet_key])
    ct = cipher.encrypt(SecretToken(TOKEN))
    assert TOKEN not in ct
    assert cipher.decrypt(ct) == SecretToken(TOKEN)


def test_secret_token_never_printed() -> None:
    tok = SecretToken(TOKEN)
    assert TOKEN not in repr(tok)
    assert TOKEN not in str(tok)
    assert TOKEN not in f"{tok}"
    assert tok.last4 == TOKEN[-4:]
    assert tok.reveal() == TOKEN
    with pytest.raises(ValueError, match="vuoto"):
        SecretToken("")


def test_wrong_key_fails_without_leaking(fernet_key: str) -> None:
    ct = TokenCipher([fernet_key]).encrypt(SecretToken(TOKEN))
    other = TokenCipher([Fernet.generate_key().decode()])
    with pytest.raises(TokenCryptoError) as err:
        other.decrypt(ct)
    assert TOKEN not in str(err.value)


def test_rotation(fernet_key: str) -> None:
    old = TokenCipher([fernet_key])
    ct_old = old.encrypt(SecretToken(TOKEN))
    new_key = Fernet.generate_key().decode()
    both = TokenCipher([new_key, fernet_key])
    assert both.decrypt(ct_old).reveal() == TOKEN
    ct_new = both.rotate(ct_old)
    assert TokenCipher([new_key]).decrypt(ct_new).reveal() == TOKEN
    with pytest.raises(TokenCryptoError):
        TokenCipher([Fernet.generate_key().decode()]).rotate(ct_old)


@pytest.mark.parametrize("keys", [[], ["non-una-chiave"]])
def test_invalid_keys(keys: list[str]) -> None:
    with pytest.raises(TokenCryptoError):
        TokenCipher(keys)


def test_password_hash() -> None:
    h = hash_password("una password lunga!")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "una password lunga!")
    assert not verify_password(h, "sbagliata sbagliata")
    assert not verify_password("", "x")
    assert not verify_password("non-un-hash", "una password lunga!")
    with pytest.raises(ValueError, match="12"):
        hash_password("corta")


def test_generated_keys_are_valid() -> None:
    env = generate_env_secrets()
    TokenCipher([env["TOKEN_ENCRYPTION_KEY"]])  # chiave Fernet valida
    assert len(env["SESSION_SECRET"]) >= 48
    pub, priv = generate_vapid_keypair()
    import base64

    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert len(base64.urlsafe_b64decode(pad(pub))) == 65
    assert len(base64.urlsafe_b64decode(pad(priv))) == 32
