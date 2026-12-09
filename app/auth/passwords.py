"""Hash della password di accesso (argon2id)."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("la password deve avere almeno 12 caratteri")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Confronto a tempo costante; False anche se l'hash è assente o malformato."""
    if not password_hash or not password:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
