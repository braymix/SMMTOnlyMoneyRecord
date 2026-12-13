"""Test per l'i18n: détection lingua e catalogo completo."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from fastapi import Request

from app.web.i18n import detect_locale, translate
from app.web.i18n_catalog import CATALOG

TEMPLATES = Path(__file__).parent.parent.parent / "app" / "web" / "templates"


def _request(accept_language: str | None = None, lang_cookie: str | None = None) -> Request:
    headers = []
    if accept_language is not None:
        headers.append((b"accept-language", accept_language.encode()))
    cookies = f"lang={lang_cookie}" if lang_cookie else ""
    if cookies:
        headers.append((b"cookie", cookies.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "query_string": b"",
    }
    return Request(scope)


def test_detect_default_italian() -> None:
    assert detect_locale(_request()) == "it"
    assert detect_locale(_request("fr-FR,fr;q=0.9")) == "it"


def test_detect_english_from_browser() -> None:
    assert detect_locale(_request("en-US,en;q=0.9")) == "en"
    assert detect_locale(_request("en")) == "en"
    assert detect_locale(_request("it-IT,en;q=0.8")) == "it"
    assert detect_locale(_request("de-DE,en-GB;q=0.7")) == "en"


def test_cookie_overrides_header() -> None:
    assert detect_locale(_request("en-US", lang_cookie="it")) == "it"
    assert detect_locale(_request("it-IT", lang_cookie="en")) == "en"
    assert detect_locale(_request(lang_cookie="fr")) == "it"  # cookie non valido -> header/default


def test_translate() -> None:
    assert translate("it", "Entra") == "Entra"
    assert translate("en", "Entra") == "Log in"
    assert (
        translate("en", "Account @{username} collegato", username="gruppo")
        == "Account @gruppo connected"
    )
    assert translate("en", "sconosciuto") == "sconosciuto"  # mancante -> msgid
    # fallback con numeri -> #
    msg = "Proporzioni 1000×2000 troppo verticali per il feed (minimo 4:5): ritaglia a 1000×1250 (4:5)"  # noqa: E501
    assert translate("en", msg).startswith("Aspect ratio")


def test_every_template_msgid_is_in_catalog() -> None:
    missing: list[str] = []
    for f in TEMPLATES.rglob("*.html"):
        for m in re.finditer(
            r"\bt\(\s*((?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"))", f.read_text()
        ):
            msgid = ast.literal_eval(m.group(1))
            if msgid not in CATALOG:
                missing.append(f"{f.name}: {msgid}")
    assert not missing, "msgid senza traduzione EN:\n" + "\n".join(missing)
