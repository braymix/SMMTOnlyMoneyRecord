"""Generazione dei secret per `.env` (comando `cli gen-keys`)."""

from __future__ import annotations

import base64
import secrets

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.auth.crypto import generate_key


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def generate_vapid_keypair() -> tuple[str, str]:
    """Chiavi VAPID per Web Push: (pubblica, privata) in base64url, formato standard.

    - pubblica: punto P-256 non compresso (65 byte), da passare a `pushManager.subscribe`;
    - privata: scalare a 32 byte.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    private_raw = key.private_numbers().private_value.to_bytes(32, "big")
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64url(public_raw), _b64url(private_raw)


def generate_env_secrets() -> dict[str, str]:
    vapid_public, vapid_private = generate_vapid_keypair()
    return {
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "TOKEN_ENCRYPTION_KEY": generate_key(),
        "MEDIA_SIGNING_KEY": secrets.token_urlsafe(48),
        "VAPID_PUBLIC_KEY": vapid_public,
        "VAPID_PRIVATE_KEY": vapid_private,
    }
