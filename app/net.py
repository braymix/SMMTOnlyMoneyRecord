"""Controlli sugli URL esterni: niente SSRF verso la rete interna del server.

Usato prima di ogni fetch lato server verso URL scelti dall'utente (import calendario,
endpoint Web Push): scheme https obbligatorio e host che risolve solo a IP pubblici.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit


class UnsafeUrlError(ValueError):
    """L'URL non è https oppure risolve a un indirizzo IP non pubblico."""


def ensure_public_https(url: str) -> str:
    """Valida un URL esterno e lo restituisce; altrimenti solleva UnsafeUrlError.

    Rifiuta loopback, link-local (169.254.169.254 dei metadata cloud), reti private
    RFC1918, multicast, reserved e unspecified.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise UnsafeUrlError(f"URL non ammesso (serve https con host): {url[:120]}")
    _ensure_host_public(parts.hostname)
    return url


def _ensure_host_public(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeUrlError(f"host non risolvibile: {host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise UnsafeUrlError(f"«{host}» risolve a un indirizzo non pubblico ({ip})")
