"""Cifratura dei token Meta con Fernet (MultiFernet per la rotazione della chiave).

Il token in chiaro esiste solo in memoria, dentro `SecretToken`, che non si stampa mai.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class TokenCryptoError(Exception):
    """Errore di cifratura/decifratura. Il messaggio non contiene mai il token."""


class SecretToken:
    """Contenitore di un token in chiaro: `repr`/`str` non lo rivelano."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("token vuoto")
        self._value: Final = value

    def reveal(self) -> str:
        return self._value

    @property
    def last4(self) -> str:
        return self._value[-4:]

    def __repr__(self) -> str:
        return "SecretToken(***)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, SecretToken) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


class TokenCipher:
    def __init__(self, keys: Sequence[str]) -> None:
        if not keys:
            raise TokenCryptoError("TOKEN_ENCRYPTION_KEY mancante")
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])
        except (ValueError, TypeError) as exc:
            raise TokenCryptoError("TOKEN_ENCRYPTION_KEY non è una chiave Fernet valida") from exc

    def encrypt(self, token: SecretToken) -> str:
        return self._fernet.encrypt(token.reveal().encode()).decode()

    def decrypt(self, ciphertext: str) -> SecretToken:
        try:
            return SecretToken(self._fernet.decrypt(ciphertext.encode()).decode())
        except InvalidToken as exc:
            raise TokenCryptoError(
                "impossibile decifrare il token: chiave cambiata o dato corrotto"
            ) from exc

    def rotate(self, ciphertext: str) -> str:
        """Ricifra con la chiave primaria (la prima della lista)."""
        try:
            return self._fernet.rotate(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise TokenCryptoError("impossibile ruotare il token: nessuna chiave valida") from exc


def generate_key() -> str:
    return Fernet.generate_key().decode()
