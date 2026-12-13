from __future__ import annotations

import json
import logging

import pytest
import structlog

from app.logs import REDACTED, configure_logging, get_logger, redact_text, redact_value

TOKEN = "IGAAexampleLongLivedToken1234567890abcdef"


@pytest.mark.parametrize(
    "text",
    [
        f"GET https://graph.instagram.com/v26.0/me?fields=id&access_token={TOKEN}",
        f"Authorization: Bearer {TOKEN}",
        f"errore con token {TOKEN} nel messaggio",
        "https://h/media/2026/01/a.jpg?exp=123&sig=deadbeefcafebabe",
        "callback?code=AQDxyz123secret&state=abc",
        "gAAAAABmFernetCiphertextExample_1234567890",
    ],
)
def test_redact_text_patterns(text: str) -> None:
    out = redact_text(text)
    assert TOKEN not in out
    assert "deadbeef" not in out
    assert "AQDxyz123secret" not in out
    assert "gAAAAABmFernet" not in out
    assert REDACTED in out


def test_signed_media_url_keeps_path() -> None:
    assert (
        redact_text("https://h/media/2026/01/a.jpg?exp=1&sig=abc")
        == "https://h/media/2026/01/a.jpg?***"
    )


def test_redact_nested_keys() -> None:
    data = {
        "access_token": TOKEN,
        "nested": {"client_secret": "x", "ok": "visibile"},
        "list": [TOKEN],
    }
    out = redact_value(None, data)
    assert out["access_token"] == REDACTED
    assert out["nested"]["client_secret"] == REDACTED
    assert out["nested"]["ok"] == "visibile"
    assert out["list"] == [REDACTED]


def test_structlog_output_is_json_and_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json=True)
    get_logger("t").info("meta_call", url=f"/me?access_token={TOKEN}", token=TOKEN, status=200)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["event"] == "meta_call"
    assert payload["status"] == 200
    assert TOKEN not in line
    structlog.reset_defaults()


def test_stdlib_logging_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json=True)
    logging.getLogger("uvicorn.access").info(
        "GET /auth/meta/callback?code=%s&state=x 200", "SEGRETO123"
    )
    out = capsys.readouterr().out
    assert "SEGRETO123" not in out
    structlog.reset_defaults()


def test_stdlib_traceback_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    """Anche exc_text passa per redact_text: niente token nei traceback."""
    configure_logging("INFO", json=True)
    try:
        raise ValueError(f"boom con token {TOKEN}")
    except ValueError:
        logging.getLogger("test.exc").exception("operazione fallita")
    out = capsys.readouterr().out
    assert TOKEN not in out
    assert "operazione fallita" in out
    assert "ValueError" in out
    structlog.reset_defaults()
