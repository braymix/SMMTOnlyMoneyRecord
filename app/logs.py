"""Log JSON strutturati (structlog) con oscuramento dei dati sensibili.

Regola: token, secret, codici OAuth, firme e query string non finiscono MAI nei log.
Il filtro lavora su due livelli:
  1. chiavi sensibili nel dizionario dell'evento -> "***";
  2. pattern sensibili dentro qualsiasi stringa (query string, Bearer, token Meta, Fernet).
"""

from __future__ import annotations

import logging
import re
import sys
import traceback
from collections.abc import Mapping, MutableMapping
from typing import Any

import structlog

REDACTED = "***"

SENSITIVE_KEYS = frozenset(
    {
        "access_token",
        "token",
        "token_encrypted",
        "refresh_token",
        "client_secret",
        "app_secret",
        "password",
        "password_hash",
        "authorization",
        "cookie",
        "set-cookie",
        "sig",
        "signature",
        "code",
        "secret",
        "session",
        "fb_exchange_token",
        "input_token",
        "p256dh",
        "auth",
        "private_key",
    }
)

_QUERY_PARAM_RE = re.compile(
    r"(?i)\b(access_token|token|client_secret|code|sig|signature|fb_exchange_token|"
    r"input_token|refresh_token|password|exp)=[^&\s\"']+"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|oauth)\s+[A-Za-z0-9._\-~+/=]{8,}")
# Token Instagram (IGAA…/IGQV…), Facebook (EAA…), Fernet (gAAAAA…).
_TOKEN_RE = re.compile(r"\b(IGAA|IGQV|EAA|gAAAAA)[A-Za-z0-9_\-=]{16,}")
# Bot token Telegram nell'URL: https://api.telegram.org/bot<id>:<secret>/…
_TELEGRAM_BOT_RE = re.compile(r"/bot\d{6,}:[A-Za-z0-9_-]{20,}")
# URL firmati dei media: si tiene il path, si butta la query.
_SIGNED_MEDIA_RE = re.compile(r"(/media/[^\s?\"']+)\?[^\s\"']*")


def redact_text(text: str) -> str:
    text = _SIGNED_MEDIA_RE.sub(r"\1?" + REDACTED, text)
    text = _QUERY_PARAM_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _TELEGRAM_BOT_RE.sub(f"/bot{REDACTED}", text)
    return _TOKEN_RE.sub(REDACTED, text)


def redact_value(key: str | None, value: Any) -> Any:
    if key is not None and key.lower() in SENSITIVE_KEYS:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {k: redact_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(redact_value(None, v) for v in value)
    return value


def redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    for key in list(event_dict.keys()):
        event_dict[key] = redact_value(key if key != "event" else None, event_dict[key])
    return event_dict


def configure_logging(level: str = "INFO", *, json: bool = True) -> None:
    log_level = logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.format_exc_info,
        redact_processor,
    ]
    renderer: Any = structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer()
    structlog.configure(
        processors=[*shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=False,
    )
    # Le librerie che usano logging standard (uvicorn, httpx, sqlalchemy) passano
    # dallo stesso filtro: niente query string nei log di accesso di uvicorn.
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_StdlibRedactFilter())
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(log_level)
    # httpx logga l'URL completo a INFO: lo zittiamo, il nostro client logga per conto suo.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class _StdlibRedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(record.getMessage())
        record.args = None
        # Anche il traceback (exc_text) passa per redact_text: un'eccezione che contiene
        # un URL con query o un token non deve finire in chiaro nei log.
        if record.exc_info:
            if record.exc_text:
                record.exc_text = redact_text(record.exc_text)
            else:
                record.exc_text = redact_text("".join(traceback.format_exception(*record.exc_info)))
        return True


def get_logger(name: str | None = None) -> Any:
    return structlog.get_logger(name)
