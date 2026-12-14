"""Interfaccia web: login obbligatorio, CSRF, header di sicurezza, pagine e azioni."""

from __future__ import annotations

import io
import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.passwords import hash_password
from app.config import Settings
from app.db.models import Account, Event, Post, PushSubscription, SchedulerState
from app.domain.enums import AccountStatus, EventKind, EventLevel, PostFormat, PostStatus
from app.domain.timeutil import utc_to_local, utcnow
from app.main import create_app
from app.services.container import Services
from app.services.posts import Mode, PostInput
from tests.integration.conftest import FakeNotifier, add_account, add_image, add_video
from tests.meta_fakes import BASE, IG_USER

PASSWORD = "una-password-lunga-123"
PUBLIC = {
    "/health",
    "/login",
    "/auth/meta/callback",
    "/manifest.webmanifest",
    "/sw.js",
    "/offline",
    "/privacy",
    "/lang/{locale}",
}


@pytest.fixture
def web_settings(settings: Settings, migrated_url: str) -> Settings:
    return settings.model_copy(
        update={
            "admin_password_hash": SecretStr(hash_password(PASSWORD)),
            "vapid_public_key": "BPublicKeyForTests",
            "vapid_private_key": SecretStr("private"),
            "login_max_attempts": 3,
        }
    )


@pytest.fixture
def meta() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        yield router


@pytest.fixture
def anon(web_settings: Settings, meta: respx.MockRouter) -> Iterator[TestClient]:
    with TestClient(create_app(web_settings), base_url="https://testserver") as c:
        c.app.state.services.notifier = FakeNotifier()  # type: ignore[attr-defined]
        yield c


def csrf_of(c: TestClient, path: str = "/login") -> str:
    html = c.get(path).text
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert m, html[:500]
    return m.group(1)


def login(c: TestClient) -> str:
    token = csrf_of(c)
    r = c.post(
        "/login",
        data={"password": PASSWORD, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    return csrf_of(c, "/")


@pytest.fixture
def client(anon: TestClient) -> TestClient:
    anon.headers["X-CSRF-Token"] = login(anon)
    return anon


def sv(c: TestClient) -> Services:
    services: Services = c.app.state.services  # type: ignore[attr-defined]
    return services


def run(c: TestClient, fn: Any, *args: Any, **kw: Any) -> Any:
    async def call() -> Any:
        return await fn(*args, **kw)

    return c.portal.call(call)  # type: ignore[union-attr]


# --- sicurezza ------------------------------------------------------------------------------


def _api_routes(routes: list[Any]) -> Iterator[APIRoute]:
    """Tutte le route, anche dentro i router inclusi (nessun prefisso usato nell'app)."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _api_routes(route.original_router.routes)


def test_every_route_requires_login_except_public(anon: TestClient) -> None:
    checked = 0
    for route in _api_routes(anon.app.routes):  # type: ignore[attr-defined]
        if route.path in PUBLIC or route.path.startswith("/media/"):
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in route.methods - {"HEAD"}:
            r = anon.request(method, path, follow_redirects=False)
            assert r.status_code in (303, 401), (method, path, r.status_code)
            if r.status_code == 303:
                assert r.headers["location"].startswith("/login")
            checked += 1
    assert checked >= 25


def test_login_flow_and_next(anon: TestClient) -> None:
    r = anon.get("/calendar?month=2026-12", follow_redirects=False)
    assert r.headers["location"] == "/login?next=/calendar%3Fmonth%3D2026-12"
    token = csrf_of(anon)
    bad = anon.post("/login", data={"password": "sbagliata", "csrf_token": token})
    assert bad.status_code == 401
    assert "Password errata" in bad.text
    ok = anon.post(
        "/login",
        data={"password": PASSWORD, "csrf_token": token, "next": "/calendar?month=2026-12"},
        follow_redirects=False,
    )
    assert ok.headers["location"] == "/calendar?month=2026-12"
    assert anon.get("/calendar?month=2026-12").status_code == 200
    # dopo il login il token CSRF cambia (rotazione della sessione)
    assert csrf_of(anon, "/") != token


@pytest.mark.parametrize(
    "target",
    ["https://evil.example/", "//evil.example", "javascript:alert(1)", "evil", "/\\evil.example"],
)
def test_open_redirect_blocked(anon: TestClient, target: str) -> None:
    r = anon.post(
        "/login",
        data={"password": PASSWORD, "csrf_token": csrf_of(anon), "next": target},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/"


def test_login_rate_limited(anon: TestClient) -> None:
    token = csrf_of(anon)
    for _ in range(3):
        assert anon.post("/login", data={"password": "no", "csrf_token": token}).status_code == 401
    r = anon.post("/login", data={"password": PASSWORD, "csrf_token": token})
    assert r.status_code == 429
    assert "Troppi tentativi" in r.text


def test_login_rate_limit_uses_last_forwarded_hop(anon: TestClient) -> None:
    """L'IP contato è l'ultimo di X-Forwarded-For (quello aggiunto da Traefik)."""
    token = csrf_of(anon)
    spoofed = {"X-Forwarded-For": "9.9.9.9, 2.2.2.2"}  # 9.9.9.9 è falsificato, 2.2.2.2 no
    for _ in range(3):
        r = anon.post("/login", data={"password": "no", "csrf_token": token}, headers=spoofed)
        assert r.status_code == 401
    # il quarto tentativo, anche con la password giusta e un altro hop falsificato, è bloccato
    r = anon.post(
        "/login",
        data={"password": PASSWORD, "csrf_token": token},
        headers={"X-Forwarded-For": "8.8.8.8, 2.2.2.2"},
    )
    assert r.status_code == 429
    # un altro client reale (ultimo hop diverso) non è bloccato
    r = anon.post(
        "/login",
        data={"password": "no", "csrf_token": token},
        headers={"X-Forwarded-For": "7.7.7.7, 3.3.3.3"},
    )
    assert r.status_code == 401


def test_upload_body_limit_from_middleware(web_settings: Settings, meta: respx.MockRouter) -> None:
    """Un body oltre max_upload_mb (+ margine) prende 413 prima di essere letto."""
    s = web_settings.model_copy(update={"max_upload_mb": 1})
    with TestClient(create_app(s), base_url="https://testserver") as c:
        c.headers["X-CSRF-Token"] = login(c)
        r = c.post(
            "/uploads",
            files={"file": ("big.jpg", b"x" * (3 * 1024 * 1024), "image/jpeg")},
            data={"format": "photo"},
        )
        assert r.status_code == 413
        assert "troppo grande" in r.json()["error"].lower()


def test_csrf_required(client: TestClient) -> None:
    token = client.headers.pop("X-CSRF-Token")
    acc = run(client, add_account, sv(client))
    assert client.post(f"/accounts/{acc.id}/toggle").status_code == 403
    assert (
        client.post(f"/accounts/{acc.id}/toggle", data={"csrf_token": "sbagliato"}).status_code
        == 403
    )
    assert client.post("/login", data={"password": PASSWORD}).status_code == 403
    r = client.post(
        f"/accounts/{acc.id}/toggle", data={"csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303


def test_security_headers_and_cookie(anon: TestClient, web_settings: Settings) -> None:
    r = anon.get("/login")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "frame-ancestors 'none'" in csp
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    cookie = r.headers["set-cookie"]
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()
    assert "strict-transport-security" not in r.headers  # solo in prod
    # nessuno script inline nei template
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text)
    assert " on" not in re.sub(r"\s+", " ", " ".join(re.findall(r"<[^>]+>", r.text))).replace(
        " one", ""
    )


def test_password_change_invalidates_sessions(client: TestClient, web_settings: Settings) -> None:
    assert client.get("/").status_code == 200
    client.app.state.settings = web_settings.model_copy(
        update={"admin_password_hash": SecretStr(hash_password("un'altra-password-lunga"))}
    )  # type: ignore[attr-defined]
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout(client: TestClient) -> None:
    r = client.post("/logout", follow_redirects=False)
    assert r.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_htmx_gets_hx_redirect(anon: TestClient) -> None:
    r = anon.get("/posts", headers={"HX-Request": "true"})
    assert r.status_code == 204
    assert r.headers["hx-redirect"].startswith("/login")


def test_public_endpoints(anon: TestClient) -> None:
    assert anon.get("/health").json()["status"] == "ok"
    m = anon.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    assert m.json()["display"] == "standalone"
    sw = anon.get("/sw.js")
    assert sw.headers["service-worker-allowed"] == "/"
    assert "notificationclick" in sw.text
    # la versione degli asset (hash dei file) è la stessa nelle pagine e nel service worker
    from app.web.templating import ASSET_VERSION

    assert "__ASSET_VERSION__" not in sw.text
    assert f'const VERSION = "{ASSET_VERSION}"' in sw.text
    assert f"/static/app.js?v={ASSET_VERSION}" in anon.get("/login").text
    assert anon.get("/offline").status_code == 200
    for icon in (
        "icon-192.png",
        "icon-512.png",
        "icon-maskable-512.png",
        "apple-touch-icon.png",
        "badge-96.png",
    ):
        assert anon.get(f"/static/icons/{icon}").status_code == 200
    assert anon.get("/static/htmx.min.js").status_code == 200


def test_not_found_is_html(client: TestClient) -> None:
    r = client.get("/posts/999")
    assert r.status_code == 404
    assert "Pagina non trovata" in r.text


# --- pagine ---------------------------------------------------------------------------------


def _future(hours: int = 24) -> tuple[str, str]:
    local = utc_to_local(utcnow() + timedelta(hours=hours))
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M")


def _upload(
    c: TestClient,
    color: tuple[int, int, int] = (200, 30, 30),
    size: tuple[int, int] = (1080, 1350),
    fmt: str = "photo",
) -> dict[str, Any]:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    r = c.post(
        "/uploads", files={"file": ("foto.png", buf.getvalue(), "image/png")}, data={"format": fmt}
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_pages_render_empty(client: TestClient) -> None:
    for path in (
        "/",
        "/calendar",
        "/posts",
        "/posts?status=failed",
        "/posts/new",
        "/accounts",
        "/logs",
        "/import",
        "/settings",
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "<main" in r.text
    assert "Nessun account collegato" in client.get("/").text


def test_upload_and_create_scheduled_post(client: TestClient) -> None:
    acc = run(client, add_account, sv(client))
    m = _upload(client)
    assert m["converted"] is True
    assert m["problems"] == []
    tall = _upload(client, color=(10, 200, 10), size=(1080, 1920))
    assert any("verticali" in p for p in tall["problems"])
    preview = client.get(m["url"], follow_redirects=False)
    assert preview.status_code == 302
    assert "/media/" in preview.headers["location"]
    assert "sig=" in preview.headers["location"]
    check = client.get(f"/uploads/check?format=story&ids={m['id']},{tall['id']}").json()["items"]
    assert [i["problems"] for i in check][1] == []  # 9:16 va bene per una storia

    day, hour = _future()
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "photo",
            "media_ids": [m["id"]],
            "caption": "Ciao #rap",
            "mode": "schedule",
            "date": day,
            "time": hour,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    page = client.get(r.headers["location"])
    assert "Programmato" in page.text
    assert "Ciao #rap" in page.text
    post = run(client, sv(client).posts.get, int(r.headers["location"].rsplit("/", 1)[1]))
    assert utc_to_local(post.scheduled_at).strftime("%H:%M") == hour
    assert "Prossimi" in client.get("/").text
    month = utc_to_local(post.scheduled_at).strftime("%Y-%m")
    assert "Gruppo" in client.get(f"/calendar?month={month}").text


def test_create_errors_keep_form(client: TestClient) -> None:
    acc = run(client, add_account, sv(client))
    m = _upload(client)
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "carousel",
            "media_ids": [m["id"]],
            "caption": "testo tenuto",
            "mode": "schedule",
            "date": "2020-01-01",
            "time": "10:00",
        },
    )
    assert r.status_code == 422
    assert "da 2 a 10" in r.text
    assert "nel passato" in r.text
    assert "testo tenuto" in r.text
    assert f'name="media_ids" value="{m["id"]}"' in r.text
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "photo",
            "media_ids": [m["id"]],
            "mode": "schedule",
            "date": "2027-03-28",
            "time": "02:30",
        },
    )
    assert "non esiste" in r.text


def test_multi_account_now_and_draft(client: TestClient) -> None:
    a1 = run(client, add_account, sv(client))
    a2 = run(client, add_account, sv(client), ig_user_id="2", name="Michele", username="michele")
    m = _upload(client)
    r = client.post(
        "/posts",
        data={
            "account_ids": [a1.id, a2.id],
            "format": "photo",
            "media_ids": [m["id"]],
            "mode": "now",
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == "/posts?status="
    assert "Pubblicazione avviata su 2 account" in client.get("/posts").text
    r = client.post(
        "/posts",
        data={"account_ids": [a1.id], "format": "photo", "media_ids": [m["id"]], "mode": "draft"},
        follow_redirects=False,
    )
    assert "Bozza" in client.get(r.headers["location"]).text


def test_edit_cancel_retry_publish_now(client: TestClient, tmp_path: Path) -> None:
    services = sv(client)
    acc = run(client, add_account, services)
    img = run(client, add_image, services, tmp_path)
    [post] = run(
        client,
        services.posts.create,
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.DRAFT
        ),
    )
    edit = client.get(f"/posts/{post.id}/edit")
    assert "Modifica post" in edit.text
    day, hour = _future(48)
    r = client.post(
        f"/posts/{post.id}",
        data={
            "format": "photo",
            "media_ids": [img.id],
            "caption": "nuova",
            "mode": "schedule",
            "date": day,
            "time": hour,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "nuova" in client.get(f"/posts/{post.id}").text
    # HTMX: il riquadro di stato si aggiorna da solo (solo il corpo, non i bottoni)
    partial = client.get(
        f"/posts/{post.id}", headers={"HX-Request": "true", "HX-Target": "post-status-body"}
    )
    assert partial.text.lstrip().startswith("{#") is False
    assert 'aria-live="polite"' in client.get(f"/posts/{post.id}").text
    assert "<main" not in partial.text

    assert client.post(f"/posts/{post.id}/publish-now", follow_redirects=False).status_code == 303
    assert "Pubblicazione avviata" in client.get(f"/posts/{post.id}").text
    client.post(f"/posts/{post.id}/cancel")
    page = client.get(f"/posts/{post.id}").text
    assert "Annullato" in page
    assert client.get(f"/posts/{post.id}/edit", follow_redirects=False).status_code == 303
    r = client.post(f"/posts/{post.id}/retry", follow_redirects=False)
    assert r.status_code == 303
    assert "transizione" in client.get(f"/posts/{post.id}").text
    assert client.post("/posts/999/cancel").status_code == 404
    hx = client.post(f"/posts/{post.id}/cancel", headers={"HX-Request": "true"})
    assert hx.status_code == 204
    assert hx.headers["hx-redirect"] == f"/posts/{post.id}"


def test_failed_post_retry(client: TestClient, tmp_path: Path) -> None:
    services = sv(client)
    acc = run(client, add_account, services)
    img = run(client, add_image, services, tmp_path)
    [post] = run(
        client,
        services.posts.create,
        PostInput(account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.NOW),
    )

    async def fail() -> None:
        async with services.db.session() as s:
            p = await s.get(Post, post.id)
            assert p is not None
            p.status = PostStatus.FAILED
            p.last_error_message = "Media rifiutato da Instagram"
            await s.commit()

    run(client, fail)
    page = client.get(f"/posts/{post.id}").text
    assert "Media rifiutato da Instagram" in page
    assert "Riprova" in page
    assert "Da sistemare" in client.get("/").text
    client.post(f"/posts/{post.id}/retry")
    assert run(client, services.posts.get, post.id).status is PostStatus.SCHEDULED


def test_posts_filters_and_logs(client: TestClient, tmp_path: Path) -> None:
    services = sv(client)
    acc = run(client, add_account, services)
    img = run(client, add_image, services, tmp_path)
    for _ in range(3):
        run(
            client,
            services.posts.create,
            PostInput(
                account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.DRAFT
            ),
        )
    assert client.get(f"/posts?status=draft&account={acc.id}").text.count('class="row"') == 3
    assert client.get("/posts?status=published&account=").text.count('class="row"') == 0

    async def many_events() -> None:
        async with services.db.session() as s:
            for i in range(60):
                s.add(Event(kind=EventKind.SCHEDULER, message=f"evento {i}", account_id=acc.id))
            await s.commit()

    run(client, many_events)
    page = client.get("/logs")
    assert "Carica altri" in page.text
    more = client.get("/logs?page=2&level=&kind=&account=&post=", headers={"HX-Request": "true"})
    assert "<main" not in more.text
    assert "evento 0" in more.text
    assert "evento 59" not in client.get("/logs?kind=publish").text
    assert "Nessun evento" in client.get("/logs?level=error").text


# --- account e OAuth ----------------------------------------------------------------------


def test_accounts_page_and_actions(client: TestClient, meta: respx.MockRouter) -> None:
    acc = run(client, add_account, sv(client))
    page = client.get("/accounts").text
    assert "Gruppo" in page
    meta.get(f"{BASE}/{IG_USER}").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    meta.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
        json={"data": [{"quota_usage": 4, "config": {"quota_total": 50}}]}
    )
    r = client.post(f"/accounts/{acc.id}/verify", headers={"HX-Request": "true"})
    assert "Tutto a posto" in r.text
    assert "4/50" in r.text
    client.post(f"/accounts/{acc.id}/toggle")
    assert "Riattiva" in client.get("/accounts").text
    assert "Gruppo" not in client.get("/posts/new").text.split("Formato")[0]
    client.post(f"/accounts/{acc.id}/toggle")
    client.post(f"/accounts/{acc.id}/rename", data={"name": "Il Gruppo"})
    assert "Il Gruppo" in client.get("/accounts").text
    assert "da 1 a 100" in client.post(f"/accounts/{acc.id}/rename", data={"name": " "}).text
    assert client.post("/accounts/999/verify").status_code == 404


def test_privacy_page_is_public(client: TestClient) -> None:
    r = client.get("/privacy")
    assert r.status_code == 200
    assert "Privacy policy" in r.text
    assert "Titolare del trattamento" in r.text


def test_oauth_callback_works_without_session_cookie(
    client: TestClient, anon: TestClient, meta: respx.MockRouter
) -> None:
    # login + connect: lo state finisce anche nello store lato server
    client.headers["X-CSRF-Token"] = login(client)
    r = client.get("/accounts/connect", follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    # client anon (senza cookie di sessione) diversi: il callback deve essere valido lo stesso
    meta.post("https://api.instagram.com/oauth/access_token").respond(
        json={
            "access_token": "IGAAshort0123456789abcdef",
            "user_id": IG_USER,
            "permissions": "instagram_business_basic,instagram_business_content_publish",
        }
    )
    meta.get("https://graph.instagram.com/access_token").respond(
        json={"access_token": "IGAAlonglived0123456789abcdef", "expires_in": 5184000}
    )
    meta.get(f"{BASE}/me").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    ok = anon.get(f"/auth/meta/callback?code=CODE&state={state}", follow_redirects=False)
    assert ok.headers["location"] == "/accounts"
    # lo state è a uso singolo: un secondo callback con lo stesso state fallisce
    bad = anon.get(f"/auth/meta/callback?code=CODE&state={state}", follow_redirects=False)
    assert bad.headers["location"] == "/accounts"


def test_oauth_connect_and_callback(client: TestClient, meta: respx.MockRouter) -> None:
    r = client.get("/accounts/connect", follow_redirects=False)
    loc = urlsplit(r.headers["location"])
    assert loc.netloc == "www.instagram.com"
    q = parse_qs(loc.query)
    state = q["state"][0]
    assert q["redirect_uri"] == ["https://test.example.org/auth/meta/callback"]
    assert "instagram_business_content_publish" in q["scope"][0]

    # state sbagliato: rifiutato, e lo state valido viene consumato
    bad = client.get("/auth/meta/callback?code=X&state=altro", follow_redirects=False)
    assert bad.headers["location"] == "/accounts"
    assert "non valido o scaduto" in client.get("/accounts").text

    r = client.get("/accounts/connect", follow_redirects=False)
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    meta.post("https://api.instagram.com/oauth/access_token").respond(
        json={
            "access_token": "IGAAshort0123456789abcdef",
            "user_id": IG_USER,
            "permissions": "instagram_business_basic,instagram_business_content_publish",
        }
    )
    meta.get("https://graph.instagram.com/access_token").respond(
        json={"access_token": "IGAAlonglived0123456789abcdef", "expires_in": 5184000}
    )
    meta.get(f"{BASE}/me").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    ok = client.get(f"/auth/meta/callback?code=CODE&state={state}", follow_redirects=False)
    assert ok.headers["location"] == "/accounts"
    page = client.get("/accounts").text
    assert "Account @gruppo collegato" in page
    assert "IGAAlonglived" not in page
    # il token non appare nemmeno nei log degli eventi
    assert "IGAAlonglived" not in client.get("/logs").text
    # riuso dello stesso state: rifiutato
    again = client.get(f"/auth/meta/callback?code=CODE&state={state}", follow_redirects=False)
    assert again.headers["location"] == "/accounts"
    assert "non valido" in client.get("/accounts").text


def test_oauth_denied_and_errors(client: TestClient, meta: respx.MockRouter) -> None:
    def start() -> str:
        r = client.get("/accounts/connect", follow_redirects=False)
        return parse_qs(urlsplit(r.headers["location"]).query)["state"][0]

    r = client.get(
        f"/auth/meta/callback?error=access_denied&error_description=User+denied&state={start()}"
    )
    assert "Collegamento annullato" in r.text
    meta.post("https://api.instagram.com/oauth/access_token").respond(
        400, json={"error": {"message": "Invalid code", "type": "OAuthException", "code": 100}}
    )
    assert "ha rifiutato" in client.get(f"/auth/meta/callback?code=X&state={start()}").text
    meta.post("https://api.instagram.com/oauth/access_token").respond(
        json={
            "access_token": "IGAAshort0123456789abcdef",
            "user_id": IG_USER,
            "permissions": "instagram_business_basic",
        }
    )
    assert "Permessi non concessi" in client.get(f"/auth/meta/callback?code=X&state={start()}").text


def test_callback_without_session_is_rejected(anon: TestClient) -> None:
    r = anon.get("/auth/meta/callback?code=X&state=Y", follow_redirects=False)
    assert r.headers["location"] == "/accounts"


# --- import ---------------------------------------------------------------------------------


def test_import_preview_and_apply(client: TestClient, meta: respx.MockRouter) -> None:
    run(client, add_account, sv(client))
    buf = io.BytesIO()
    Image.new("RGB", (1080, 1350), (5, 100, 200)).save(buf, "JPEG")
    meta.get("https://cdn.example/a.jpg").respond(
        200, content=buf.getvalue(), headers={"content-type": "image/jpeg"}
    )
    day, hour = _future(30)
    yaml_text = f"posts:\n  - {{account: gruppo, format: photo, at: '{day} {hour}', media: ['https://cdn.example/a.jpg']}}\n"
    bad = client.post(
        "/import/preview",
        files={
            "file": (
                "cal.yaml",
                b"posts:\n  - {account: nessuno, format: photo, "
                b"at: '2030-01-01 10:00', media: [x.jpg]}\n",
                "text/yaml",
            )
        },
    )
    assert "non trovato" in bad.text
    assert "Importa" not in bad.text
    r = client.post(
        "/import/preview", files={"file": ("cal.yaml", yaml_text.encode(), "text/yaml")}
    )
    assert r.status_code == 200
    token = re.search(r'name="token" value="([^"]+)"', r.text)
    assert token
    assert (
        client.post("/import/apply", data={"token": "altro"}, follow_redirects=False).headers[
            "location"
        ]
        == "/import"
    )
    # il token sbagliato ha consumato quello in sessione: va rifatta l'anteprima
    r = client.post("/import/preview", data={"content": yaml_text, "kind": "yaml"})
    token = re.search(r'name="token" value="([^"]+)"', r.text)
    assert token
    done = client.post("/import/apply", data={"token": token.group(1)}, follow_redirects=False)
    assert done.headers["location"] == "/posts?status=scheduled"
    assert "Importati 1 post" in client.get("/posts?status=scheduled").text
    assert (
        client.post("/import/preview", data={"content": "posts: [", "kind": "yaml"}).status_code
        == 422
    )
    assert (
        client.post(
            "/import/preview", files={"file": ("x.csv", b"\xff\xfe\x00bad", "text/csv")}
        ).status_code
        == 422
    )


# --- push -----------------------------------------------------------------------------------


def test_push_subscribe_test_unsubscribe(client: TestClient) -> None:
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "B" * 40, "auth": "a" * 16}}
    assert client.post("/push/subscribe", json=sub).json() == {"ok": True}
    assert client.post("/push/subscribe", json=sub).status_code == 200  # idempotente
    assert (
        client.post("/push/subscribe", json={**sub, "endpoint": "http://insecure/x"}).status_code
        == 422
    )
    # endpoint verso IP non pubblici (metadata cloud / rete interna): niente SSRF
    for bad in ("https://169.254.169.254/push/x", "https://127.0.0.1:8080/push/x"):
        assert client.post("/push/subscribe", json={**sub, "endpoint": bad}).status_code == 422

    async def count() -> int:
        async with sv(client).db.session() as s:
            return len((await s.execute(select(PushSubscription))).scalars().all())

    assert run(client, count) == 1
    assert "Dispositivi iscritti: 1" in client.get("/settings").text
    r = client.post("/push/test")
    assert r.json()["ok"] is True
    assert sv(client).notifier.sent[-1].title.startswith("🔔")  # type: ignore[attr-defined]
    client.post("/push/unsubscribe", json={"endpoint": sub["endpoint"]})
    assert run(client, count) == 0
    client.headers.pop("X-CSRF-Token")
    assert client.post("/push/subscribe", json=sub).status_code == 403


def test_upload_rejections(client: TestClient) -> None:
    r = client.post("/uploads", files={"file": ("doc.pdf", b"%PDF", "application/pdf")})
    assert r.status_code == 415
    r = client.post("/uploads", files={"file": ("rotto.jpg", b"non sono un jpeg", "image/jpeg")})
    assert r.status_code == 422
    assert "error" in r.json()
    sv(client).settings.__dict__["max_upload_mb"] = 0  # forza il limite
    r = client.post("/uploads", files={"file": ("big.jpg", b"x" * (2 * 1024 * 1024), "image/jpeg")})
    assert r.status_code == 413


def test_needs_reauth_banner(client: TestClient) -> None:
    run(client, add_account, sv(client), status=AccountStatus.NEEDS_REAUTH)
    assert "va ricollegato" in client.get("/").text
    _ = (Account, httpx)


# --- opzioni Instagram, statistiche ---------------------------------------------------------


def test_create_post_with_tags_collaborators_and_comment(client: TestClient) -> None:
    acc = run(client, add_account, sv(client))
    m = _upload(client)
    day, hour = _future()
    tags = '[{"username": "@mario", "x": 0.25, "y": 0.5}]'
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "photo",
            "media_ids": [m["id"]],
            "item_tags": [tags],
            "alt_texts": ["Foto di gruppo"],
            "collaborators": "@lucia, anna",
            "first_comment": "#hashtag #primo",
            "comments_disabled": "true",
            "audio_name": "ignorato: non è un reel",
            "mode": "schedule",
            "date": day,
            "time": hour,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    post_id = int(r.headers["location"].rsplit("/", 1)[1])
    post = run(client, sv(client).posts.get, post_id)
    assert post.collaborators == ["lucia", "anna"]
    assert post.first_comment == "#hashtag #primo"
    assert post.comments_disabled is True
    assert post.audio_name == ""
    assert post.media_links[0].user_tags == [{"username": "mario", "x": 0.25, "y": 0.5}]
    assert post.media_links[0].alt_text == "Foto di gruppo"
    page = client.get(f"/posts/{post_id}").text
    for text in ("@lucia, @anna", "@mario", "Foto di gruppo", "#hashtag #primo", "disattivati"):
        assert text in page
    # in modifica i valori tornano nel form
    edit = client.get(f"/posts/{post_id}/edit").text
    assert 'value="lucia, anna"' in edit
    assert "&#34;mario&#34;" in edit or "&quot;mario&quot;" in edit
    assert "Foto di gruppo" in edit


def test_create_post_option_errors_shown(client: TestClient) -> None:
    acc = run(client, add_account, sv(client))
    m = _upload(client)
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "photo",
            "media_ids": [m["id"]],
            "item_tags": ['[{"username": "mario"}]', "garbage"],
            "collaborators": "a b c d",
            "mode": "draft",
        },
    )
    assert r.status_code == 422
    assert "Massimo 3 collaboratori" in r.text
    assert "tocca la foto" in r.text
    # i tag restano nel form
    assert "mario" in r.text


def test_story_drops_collaborators_and_comments(client: TestClient) -> None:
    acc = run(client, add_account, sv(client))
    m = _upload(client, size=(1080, 1920))
    r = client.post(
        "/posts",
        data={
            "account_ids": [acc.id],
            "format": "story",
            "media_ids": [m["id"]],
            "item_tags": ['[{"username": "mario"}]'],
            "collaborators": "lucia",
            "first_comment": "x",
            "mode": "draft",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    post = run(client, sv(client).posts.get, int(r.headers["location"].rsplit("/", 1)[1]))
    assert post.collaborators == []
    assert post.first_comment == ""
    assert post.media_links[0].user_tags == [{"username": "mario"}]


def test_reel_thumb_offset_and_bad_values(client: TestClient, tmp_path: Path) -> None:
    from tests.integration.conftest import add_video

    services = sv(client)
    acc = run(client, add_account, services)
    video = run(client, add_video, services, tmp_path)
    base = {"account_ids": [acc.id], "format": "reel", "media_ids": [video.id], "mode": "draft"}
    r = client.post("/posts", data={**base, "thumb_offset_s": "abc", "trial_strategy": "X"})
    assert r.status_code == 422
    assert "fotogramma" in r.text
    assert "reel di prova" in r.text
    r = client.post(
        "/posts",
        data={**base, "thumb_offset_s": "2,5", "trial_strategy": "MANUAL", "audio_name": "Mio"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    post = run(client, services.posts.get, int(r.headers["location"].rsplit("/", 1)[1]))
    assert post.thumb_offset_ms == 2500
    assert post.trial_strategy == "MANUAL"
    assert post.audio_name == "Mio"
    page = client.get(f"/posts/{post.id}").text
    assert "fotogramma a 2.5 s" in page
    assert 'value="2.5"' in client.get(f"/posts/{post.id}/edit").text


def test_insights_panel_and_refresh(
    client: TestClient, tmp_path: Path, meta: respx.MockRouter
) -> None:
    services = sv(client)
    acc = run(client, add_account, services)
    img = run(client, add_image, services, tmp_path)
    [post] = run(
        client,
        services.posts.create,
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.DRAFT
        ),
    )

    async def mark_published() -> None:
        async with services.db.session() as s:
            p = await s.get(Post, post.id)
            assert p is not None
            p.status = PostStatus.PUBLISHED
            p.ig_media_id = "M9"
            p.published_at = utcnow() - timedelta(hours=3)
            await s.commit()

    run(client, mark_published)
    page = client.get(f"/posts/{post.id}").text
    assert "Statistiche" in page
    assert "Ancora nessun dato" in page
    meta.get(f"{BASE}/M9").respond(json={"like_count": 1234, "comments_count": 5})
    meta.get(f"{BASE}/M9/insights").respond(
        json={"data": [{"name": "reach", "values": [{"value": 4321}]}]}
    )
    r = client.post(f"/posts/{post.id}/insights", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "1.234" in r.text
    assert "4.321" in r.text
    assert "Account raggiunti" in r.text
    # senza HTMX: redirect al dettaglio
    r = client.post(f"/posts/{post.id}/insights", follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/posts/99999/insights").status_code == 404


def test_accounts_page_shows_optional_permissions(client: TestClient) -> None:
    run(client, add_account, sv(client))
    page = client.get("/accounts").text
    assert "Commenti ✗" in page
    assert "Statistiche ✗" in page
    assert "Per primo commento" in page  # il resto della frase ha l'apostrofo escapato da Jinja


async def test_crop_upload_route(client: TestClient, tmp_path: Path) -> None:
    s = sv(client)
    asset = await add_image(s, tmp_path, size=(1000, 2000))  # troppo verticale per il feed
    r = client.post(f"/uploads/{asset.id}/crop", data={"format": "photo"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] != asset.id
    assert abs(body["width"] / body["height"] - 4 / 5) < 0.01
    assert body["problems"] == []
    # ritaglio di una già conforme: 422
    r2 = client.post(f"/uploads/{body['id']}/crop", data={"format": "photo"})
    assert r2.status_code == 422
    # video: non si ritaglia
    vid = await add_video(s, tmp_path)
    r3 = client.post(f"/uploads/{vid.id}/crop", data={"format": "reel"})
    assert r3.status_code == 422


def test_login_page_italian_by_default(anon: TestClient) -> None:
    r = anon.get("/login")
    assert "Entra" in r.text
    assert '<html lang="it">' in r.text


def test_login_page_english_from_browser(anon: TestClient) -> None:
    r = anon.get("/login", headers={"Accept-Language": "en-US,en;q=0.9"})
    assert "Log in" in r.text
    assert "Wrong password." not in r.text  # nessun errore senza tentativo
    assert '<html lang="en">' in r.text


def test_lang_route_sets_cookie(anon: TestClient) -> None:
    r = anon.get("/lang/en?next=/login", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"
    assert "lang=en" in r.headers["set-cookie"]
    r2 = anon.get("/login")
    assert '<html lang="en">' in r2.text
    assert "Log in" in r2.text
    # cookiePriorità sul header
    r3 = anon.get("/login", headers={"Accept-Language": "it-IT"})
    assert '<html lang="en">' in r3.text
    # locale non valida -> 404
    assert anon.get("/lang/fr").status_code == 404


def test_pages_english(anon: TestClient, client: TestClient) -> None:
    client.headers["X-CSRF-Token"] = login(client)
    r = client.get("/", headers={"Accept-Language": "en"})
    assert "Home" in r.text
    r = client.get("/privacy", headers={"Accept-Language": "en-US"})
    assert "Privacy policy" in r.text
    assert "Data controller" in r.text


# --- log dashboard: stats JSON, controlli scheduler, pagina --------------------------------


def _seed_log_events(services: Services, account_id: int) -> None:
    async def seed() -> None:
        async with services.db.session() as s:
            now = utcnow()
            s.add(
                Event(
                    ts=now - timedelta(minutes=30),
                    kind=EventKind.PUBLISH,
                    level=EventLevel.INFO,
                    message="pub ok",
                    account_id=account_id,
                )
            )
            s.add(
                Event(
                    ts=now - timedelta(minutes=20),
                    kind=EventKind.SCHEDULER,
                    level=EventLevel.WARNING,
                    message="ritardo",
                )
            )
            s.add(
                Event(
                    ts=now - timedelta(hours=2),
                    kind=EventKind.SCHEDULER,
                    level=EventLevel.ERROR,
                    message="boom",
                )
            )
            s.add(
                Event(
                    ts=now - timedelta(hours=30),
                    kind=EventKind.TOKEN,
                    level=EventLevel.ERROR,
                    message="vecchio",
                )
            )
            await s.commit()

    return seed  # type: ignore[return-value]


def test_logs_stats_endpoint(client: TestClient) -> None:
    services = sv(client)
    acc = run(client, add_account, services)
    run(client, _seed_log_events(services, acc.id))
    r = client.get("/logs/stats?hours=24")
    assert r.status_code == 200
    data = r.json()
    assert data["window"]["hours"] == 24
    assert data["totals"] == {"info": 1, "warning": 1, "error": 1, "total": 3}
    assert len(data["timeline"]) == 24
    assert sum(b["info"] for b in data["timeline"]) == 1
    assert sum(b["warning"] for b in data["timeline"]) == 1
    assert sum(b["error"] for b in data["timeline"]) == 1
    assert {b["kind"]: b["count"] for b in data["by_kind"]} == {"publish": 1, "scheduler": 2}
    assert "running" in data["scheduler"]
    assert "alive" in data["scheduler"]

    # heartbeat dello scheduler presente: last_tick_at deve essere una stringa ISO (JSON)
    async def heartbeat() -> None:
        async with services.db.session() as s:
            s.add(SchedulerState(id=1, last_tick_at=utcnow(), last_tick_duration_ms=5))
            await s.commit()

    run(client, heartbeat)
    r = client.get("/logs/stats?hours=24")
    assert r.status_code == 200
    assert isinstance(r.json()["scheduler"]["last_tick_at"], str)
    # filtri come nella pagina
    assert client.get("/logs/stats?hours=24&level=error").json()["totals"]["total"] == 1
    assert client.get("/logs/stats?hours=24&kind=publish").json()["totals"]["total"] == 1
    assert client.get(f"/logs/stats?hours=24&account={acc.id}").json()["totals"]["total"] == 1
    assert client.get("/logs/stats?hours=24&account=9999").json()["totals"]["total"] == 0
    # finestra di 7 giorni: rientra anche l'evento vecchio
    wide = client.get("/logs/stats?hours=168").json()
    assert wide["totals"]["error"] == 2
    assert len(wide["timeline"]) == 24
    # ore fuori range -> 422
    assert client.get("/logs/stats?hours=0").status_code == 422
    assert client.get("/logs/stats?hours=99999").status_code == 422


def test_logs_scheduler_controls(client: TestClient) -> None:
    services = sv(client)
    services.settings.scheduler_enabled = True  # nei test di default è disattivato
    sched = services.scheduler
    # Tick offline: niente job di rete durante i test.
    sched._refresh_tokens = None  # type: ignore[attr-defined]
    sched._purge_media = None  # type: ignore[attr-defined]
    sched._engagement = None  # type: ignore[attr-defined]
    assert not sched.running
    r = client.post("/logs/scheduler/start", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert sched.running
    assert "Ferma" in r.text
    r = client.post("/logs/scheduler/wake", headers={"HX-Request": "true"})
    assert r.status_code == 200
    r = client.post("/logs/scheduler/stop", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert not sched.running
    assert "Avvia" in r.text
    # senza HTMX la POST torna a /logs con redirect
    r = client.post("/logs/scheduler/start", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/logs"
    assert sched.running
    run(client, services.scheduler.stop)
    assert not sched.running


def test_logs_scheduler_controls_require_csrf(anon: TestClient) -> None:
    login(anon)  # sessione valida ma niente header X-CSRF-Token
    assert anon.post("/logs/scheduler/start").status_code == 403
    assert anon.post("/logs/scheduler/stop").status_code == 403
    assert anon.post("/logs/scheduler/wake").status_code == 403


def test_logs_page_has_dashboard(client: TestClient) -> None:
    sv(client).settings.scheduler_enabled = True  # pulsanti start/stop visibili
    page = client.get("/logs").text
    assert 'id="log-dashboard"' in page
    assert 'id="chart-timeline"' in page
    assert 'id="chart-kinds"' in page
    assert "/static/chart.umd.min.js" in page
    assert 'id="sched-controls"' in page
    assert 'id="live-toggle"' in page
    assert "/logs/stats" in page
    assert "/logs/scheduler/start" in page  # fermo all'avvio: c'è Avvia, non Ferma
    assert "/logs/scheduler/wake" in page
