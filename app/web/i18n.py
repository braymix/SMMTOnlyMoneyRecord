"""i18n leggero: il msgid è il testo italiano, il catalogo traduce in inglese.

Locale: cookie `lang` (impostata da /lang/{locale}) oppure Accept-Language del
browser; default italiano.
"""

from __future__ import annotations

import re
from contextlib import suppress
from contextvars import ContextVar, Token

from fastapi import Request

from app.web.i18n_catalog import CATALOG

LOCALES = ("it", "en")
DEFAULT_LOCALE = "it"
LANG_COOKIE = "lang"

# Locale del request corrente: serve a `t` come global Jinja (le macro non vedono il context).
_CURRENT_LOCALE: ContextVar[str] = ContextVar("i18n_locale", default=DEFAULT_LOCALE)

# Chiavi con le cifre normalizzate a #, per i messaggi dinamici con numeri.
_CATALOG_NORM = {re.sub(r"\d+", "#", k): v for k, v in CATALOG.items()}


def set_locale(locale: str) -> Token[str]:
    return _CURRENT_LOCALE.set(locale)


def current_locale() -> str:
    return _CURRENT_LOCALE.get()


def detect_locale(request: Request) -> str:
    lang = request.cookies.get(LANG_COOKIE)
    if lang in LOCALES:
        return lang
    accept = request.headers.get("accept-language", "")
    best, best_q = DEFAULT_LOCALE, 0.0
    for part in accept.split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split(";")
        tag = bits[0].strip().lower()
        q = 1.0
        for b in bits[1:]:
            b = b.strip()
            if b.startswith("q="):
                try:
                    q = float(b[2:])
                except ValueError:
                    q = 0.0
        for loc in LOCALES:
            if tag == loc or tag.startswith(loc + "-"):
                if q > best_q:
                    best, best_q = loc, q
                break
    return best


def translate(locale: str, msgid: str, **params: object) -> str:
    if not isinstance(msgid, str):
        return msgid
    if locale == "en":
        out = CATALOG.get(msgid)
        if out is None:
            # fallback per messaggi dinamici con numeri: le cifre diventano #
            out = _CATALOG_NORM.get(re.sub(r"\d+", "#", msgid), msgid)
    else:
        out = msgid
    if params:
        nested = {k: (translate(locale, v) if isinstance(v, str) else v) for k, v in params.items()}
        with suppress(KeyError, IndexError, ValueError):
            out = out.format(**nested)
    return out
