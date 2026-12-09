"""Helper condivisi per i test Meta (respx)."""

from __future__ import annotations

from typing import Any

import httpx

from app.auth.crypto import SecretToken
from app.meta.client import InstagramClient

API = "v27.0"
BASE = f"https://graph.instagram.com/{API}"
IG_USER = "17841400000000001"
TOKEN_VALUE = "IGAAsupersecretlonglivedtoken0123456789abcdef"
TOKEN = SecretToken(TOKEN_VALUE)


def make_client(http: httpx.AsyncClient) -> InstagramClient:
    return InstagramClient(http, api_version=API, app_id="app123", app_secret="appsecretvalue")


def meta_error(
    code: int, subcode: int | None = None, message: str = "boom", **extra: Any
) -> dict[str, Any]:
    err: dict[str, Any] = {
        "message": message,
        "type": "OAuthException",
        "code": code,
        "fbtrace_id": "TRACE",
    }
    if subcode is not None:
        err["error_subcode"] = subcode
    err.update(extra)
    return {"error": err}
