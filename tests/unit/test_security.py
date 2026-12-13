"""Test unit per app.web.security: client_ip, rate limiter, limite del body."""

from __future__ import annotations

from starlette.requests import Request
from starlette.types import Message, Receive, Scope, Send

from app.web.security import BodyLimitMiddleware, LoginRateLimiter, client_ip


def make_request(
    headers: dict[str, str], client: tuple[str, int] | None = ("1.2.3.4", 5000)
) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/login",
        "headers": raw,
        "client": client,
    }
    return Request(scope)


# --- client_ip ----------------------------------------------------------------------------------


def test_client_ip_takes_last_xff_hop() -> None:
    req = make_request({"x-forwarded-for": "9.9.9.9, 8.8.8.8, 2.2.2.2"})
    assert client_ip(req) == "2.2.2.2"


def test_client_ip_falls_back_to_peer_without_xff() -> None:
    assert client_ip(make_request({})) == "1.2.3.4"
    assert client_ip(make_request({}, client=None)) == "unknown"


def test_client_ip_truncates_overlong_header() -> None:
    req = make_request({"x-forwarded-for": "x" * 500})
    assert len(client_ip(req)) == 45


# --- LoginRateLimiter ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_rate_limiter_blocks_after_max_attempts() -> None:
    clock = FakeClock()
    lim = LoginRateLimiter(3, 900, clock=clock)
    assert not lim.blocked("1.1.1.1")
    for _ in range(3):
        lim.failure("1.1.1.1")
    assert lim.blocked("1.1.1.1")
    assert not lim.blocked("2.2.2.2")  # il limite è per IP
    lim.success("1.1.1.1")
    assert not lim.blocked("1.1.1.1")


def test_rate_limiter_window_expires() -> None:
    clock = FakeClock()
    lim = LoginRateLimiter(2, 100, clock=clock)
    lim.failure("1.1.1.1")
    lim.failure("1.1.1.1")
    assert lim.blocked("1.1.1.1")
    clock.t += 200
    assert not lim.blocked("1.1.1.1")


def test_rate_limiter_map_is_bounded() -> None:
    """Tanti IP finti non fanno esplodere la mappa: sopra max_keys si pota."""
    clock = FakeClock()
    lim = LoginRateLimiter(5, 900, global_max=1000, max_keys=10, clock=clock)
    for i in range(100):
        ip = f"10.0.{i // 256}.{i % 256}"
        lim.failure(ip)
        assert not lim.blocked(ip)  # un solo fallimento non blocca
        assert len(lim._by_ip) <= 10
    # le voci più recenti sopravvivono al taglio
    assert lim.blocked("10.0.0.99") is False
    for _ in range(5):
        lim.failure("10.0.0.99")
    assert lim.blocked("10.0.0.99")


# --- BodyLimitMiddleware -------------------------------------------------------------------------


async def _app_reads_body(scope: Scope, receive: Receive, send: Send) -> None:
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return
        if msg["type"] == "http.request" and not msg.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _run_middleware(
    mw: BodyLimitMiddleware, scope: Scope, chunks: list[bytes]
) -> list[Message]:
    messages: list[Message] = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]
    it = iter(messages)

    async def receive() -> Message:
        return next(it)

    sent: list[Message] = []

    async def send(m: Message) -> None:
        sent.append(m)

    await mw(scope, receive, send)
    return sent


def _post_scope(headers: list[tuple[bytes, bytes]] | None = None) -> Scope:
    return {"type": "http", "method": "POST", "path": "/uploads", "headers": headers or []}


async def test_body_limit_rejects_declared_content_length() -> None:
    called = False

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True

    mw = BodyLimitMiddleware(app, max_bytes=10)
    scope = _post_scope([(b"content-length", b"100")])
    sent = await _run_middleware(mw, scope, [b"x" * 100])
    assert not called
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413


async def test_body_limit_counts_chunks_without_content_length() -> None:
    mw = BodyLimitMiddleware(_app_reads_body, max_bytes=10)
    sent = await _run_middleware(mw, _post_scope(), [b"a" * 6, b"b" * 6])
    assert sent[0]["status"] == 413
    assert b"troppo grande" in sent[1]["body"]


async def test_body_limit_passes_small_bodies() -> None:
    mw = BodyLimitMiddleware(_app_reads_body, max_bytes=100)
    sent = await _run_middleware(mw, _post_scope(), [b"a" * 10])
    assert sent[0]["status"] == 200


async def test_body_limit_ignores_safe_methods() -> None:
    called = False

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = BodyLimitMiddleware(app, max_bytes=1)
    scope: Scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    sent = await _run_middleware(mw, scope, [])
    assert called
    assert sent[0]["status"] == 200


async def test_body_limit_is_transparent_on_websocket() -> None:
    called = False

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal called
        called = True

    mw = BodyLimitMiddleware(app, max_bytes=1)
    await mw({"type": "websocket", "headers": []}, _raise_receive, _noop_send)  # type: ignore[arg-type]
    assert called


async def _raise_receive() -> Message:
    raise AssertionError("non deve leggere")


async def _noop_send(m: Message) -> None:
    return None
