"""Sicurezza dell'interfaccia web: sessione, login, CSRF, header, rate limit.

- Login con password singola (hash argon2 in ADMIN_PASSWORD_HASH), sessione in un cookie
  firmato (itsdangerous) HttpOnly + SameSite=Lax (+ Secure in produzione).
- La sessione contiene un'impronta dell'hash della password: se la password cambia, tutte le
  sessioni esistenti decadono.
- CSRF: token per sessione, in un campo nascosto dei form o nell'header X-CSRF-Token (HTMX/JS).
- Header: HSTS (prod), CSP senza script inline, X-Frame-Options, nosniff, Referrer-Policy.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings

SESSION_AUTH = "auth"
SESSION_CSRF = "csrf"
SESSION_PW = "pw"
SESSION_FLASH = "flash"
SESSION_OAUTH_STATE = "oauth_state"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF] = token
    return str(token)


def is_authenticated(request: Request) -> bool:
    settings: Settings = request.app.state.settings
    if not request.session.get(SESSION_AUTH):
        return False
    expected = password_fingerprint(settings.admin_password_hash.get_secret_value())
    return hmac.compare_digest(str(request.session.get(SESSION_PW, "")), expected)


def login_session(request: Request) -> None:
    """Rotazione della sessione al login: si riparte da zero (nuovo token CSRF)."""
    settings: Settings = request.app.state.settings
    request.session.clear()
    request.session[SESSION_AUTH] = True
    request.session[SESSION_PW] = password_fingerprint(
        settings.admin_password_hash.get_secret_value()
    )
    request.session[SESSION_CSRF] = secrets.token_urlsafe(32)


def logout_session(request: Request) -> None:
    request.session.clear()


def flash(request: Request, msgid: str, kind: str = "ok", **params: object) -> None:
    """Messaggio in italiano (msgid) + parametri; tradotto al render secondo la lingua."""
    messages = list(request.session.get(SESSION_FLASH, []))
    messages.append({"kind": kind, "msgid": msgid, **params})
    request.session[SESSION_FLASH] = messages[-5:]


def pop_flashes(request: Request) -> list[dict[str, str]]:
    return list(request.session.pop(SESSION_FLASH, []))


def client_ip(request: Request) -> str:
    """IP del client per il rate limit del login.

    Il container non pubblica porte: l'unico peer HTTP è il container Traefik, che aggiunge
    in fondo a `X-Forwarded-For` l'IP del client che si è appena connesso. L'ULTIMO elemento
    della catena è quindi quello fidato (uvicorn resta senza `--proxy-headers`, così un
    client non può sovrascrivere l'header). Senza proxy (sviluppo locale) si usa il peer.
    """
    xff = request.headers.get("x-forwarded-for")
    if xff:
        last = xff.split(",")[-1].strip()
        if last:
            return last[:45]  # lungh. max di un indirizzo IPv6
    return request.client.host if request.client else "unknown"


def safe_next(url: str | None) -> str:
    """Solo percorsi interni (evita open redirect dopo il login)."""
    if not url:
        return "/"
    # I browser trattano "\" come "/": normalizza prima dei controlli, altrimenti
    # "/\evil.com" verrebbe letto come "//evil.com" dal browser (open redirect).
    url = url.replace("\\", "/")
    parts = urlsplit(url)
    if parts.scheme or parts.netloc or not url.startswith("/") or url.startswith("//"):
        return "/"
    return url


# --- dipendenze FastAPI ------------------------------------------------------------------


class LoginRequired(Exception):
    """Gestita in main.py: redirect al login (o HX-Redirect per HTMX)."""


async def require_login(request: Request) -> None:
    if not is_authenticated(request):
        raise LoginRequired


async def verify_csrf(request: Request) -> None:
    if request.method not in UNSAFE_METHODS:
        return
    expected = request.session.get(SESSION_CSRF)
    sent = request.headers.get(CSRF_HEADER)
    if not sent:
        ctype = request.headers.get("content-type", "")
        if ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get(CSRF_FIELD)
            sent = value if isinstance(value, str) else None
    if not expected or not sent or not hmac.compare_digest(str(expected), sent):
        raise HTTPException(status_code=403, detail="Sessione scaduta o richiesta non valida")


# --- rate limit del login -------------------------------------------------------------------


class LoginRateLimiter:
    """In memoria: va bene con un solo worker uvicorn (vincolo del server).

    `max_keys` è il tetto delle voci per-IP: senza, ogni richiesta con un IP finto
    farebbe crescere la mappa senza limite (memoria del container).
    """

    def __init__(
        self,
        max_attempts: int,
        window_s: int,
        global_max: int = 20,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_s = window_s
        self.global_max = global_max
        self.max_keys = max_keys
        self._clock = clock
        self._by_ip: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()

    def _prune(self, q: deque[float], window: float) -> None:
        now = self._clock()
        while q and now - q[0] > window:
            q.popleft()

    def _prune_map(self) -> None:
        """Elimina le voci scadute; se sono ancora troppe, tieni le più recenti."""
        now = self._clock()
        for ip, q in list(self._by_ip.items()):
            if not q or now - q[-1] > self.window_s:
                del self._by_ip[ip]
        if len(self._by_ip) > self.max_keys:
            recenti = sorted(self._by_ip.items(), key=lambda item: item[1][-1], reverse=True)
            self._by_ip = dict(recenti[: self.max_keys])

    def blocked(self, ip: str) -> bool:
        q = self._by_ip.setdefault(ip, deque())
        self._prune(q, self.window_s)
        self._prune(self._global, 3600)
        if len(self._by_ip) > self.max_keys:
            self._prune_map()
        return len(q) >= self.max_attempts or len(self._global) >= self.global_max

    def failure(self, ip: str) -> None:
        now = self._clock()
        self._by_ip.setdefault(ip, deque()).append(now)
        self._global.append(now)

    def success(self, ip: str) -> None:
        self._by_ip.pop(ip, None)


# --- header di sicurezza ----------------------------------------------------------------------


def build_csp(extra_media_origins: list[str]) -> str:
    media = " ".join(["'self'", "blob:", "data:", *extra_media_origins])
    return "; ".join(
        [
            "default-src 'self'",
            f"img-src {media}",
            f"media-src {media}",
            "script-src 'self'",
            "style-src 'self'",
            "connect-src 'self'",
            "worker-src 'self'",
            "manifest-src 'self'",
            "font-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, *, csp: str, hsts: bool) -> None:
        self.app = app
        self.headers: list[tuple[bytes, bytes]] = [
            (b"content-security-policy", csp.encode()),
            (b"x-frame-options", b"DENY"),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"same-origin"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
            (b"cross-origin-opener-policy", b"same-origin"),
            (b"cross-origin-resource-policy", b"same-origin"),
        ]
        if hsts:
            self.headers.append(
                (b"strict-transport-security", b"max-age=31536000; includeSubDomains")
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in self.headers if k not in existing]
                message["headers"] = [*message.get("headers", []), *extra]
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _BodyTooLarge(Exception):
    """Interna: sollevata quando il corpo della richiesta supera il limite."""


class BodyLimitMiddleware:
    """Risponde 413 appena il corpo di una richiesta unsafe supera `max_bytes`.

    Controlla subito `content-length` e conta i chunk mientras llegan: copre anche
    `Transfer-Encoding: chunked`, che non ha content-length. Così `verify_csrf` e gli
    handler non leggono mai un body oltre il limite (niente upload infiniti in memoria).
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await _reject_too_large(send)
            return
        received = 0
        responded = False

        async def receive_limited() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        async def send_guard(message: Message) -> None:
            nonlocal responded
            if message["type"] == "http.response.start":
                responded = True
            await send(message)

        try:
            await self.app(scope, receive_limited, send_guard)
        except _BodyTooLarge:
            if not responded:
                await _reject_too_large(send)


async def _reject_too_large(send: Send) -> None:
    body = b'{"error": "Richiesta troppo grande"}'
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def template_context(request: Request) -> MutableMapping[str, Any]:
    return {"csrf_token": csrf_token(request), "flashes": pop_flashes(request)}


AsyncDep = Callable[[Request], Awaitable[None]]
