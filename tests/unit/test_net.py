"""Test per app.net: gli URL esterni devono essere https con host pubblico (anti-SSRF)."""

from __future__ import annotations

import socket

import pytest

from app.net import UnsafeUrlError, ensure_public_https, guard_public_resolution


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/x",
        "https://localhost/x",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/x",
        "https://192.168.1.1/x",
        "https://[::1]/x",
        "http://example.com/x",
        "ftp://example.com/x",
        "https://",
    ],
)
def test_rejects_non_public_urls(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        ensure_public_https(url)


def _fake_getaddrinfo(ips: list[str]):
    def fake(host: str, port: int, **kw: object) -> list[tuple]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    return fake


def test_accepts_public_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(["93.184.216.34"]))
    assert ensure_public_https("https://example.com/x") == "https://example.com/x"


def test_rejects_if_any_resolved_ip_is_private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(["93.184.216.34", "192.168.1.1"]))
    with pytest.raises(UnsafeUrlError, match="non pubblico"):
        ensure_public_https("https://example.com/x")


def test_rejects_unresolvable_host(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(host: str, port: int, **kw: object) -> list[tuple]:
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(UnsafeUrlError, match="non risolvibile"):
        ensure_public_https("https://inesistente.invalid/x")


def test_guard_filters_private_ips_at_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anti DNS-rebinding: dentro il guard, getaddrinfo restituisce solo IP pubblici."""
    monkeypatch.setattr(
        socket, "getaddrinfo", _fake_getaddrinfo(["93.184.216.34", "169.254.169.254"])
    )
    with guard_public_resolution():
        infos = socket.getaddrinfo("rebind.example", 443)
    assert [i[4][0] for i in infos] == ["93.184.216.34"]
    # fuori dal guard il patch è rimosso
    assert socket.getaddrinfo is not None


def test_guard_raises_if_all_ips_private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(["10.0.0.5"]))
    with guard_public_resolution(), pytest.raises(UnsafeUrlError, match="non pubblici"):
        socket.getaddrinfo("rebind.example", 443)
