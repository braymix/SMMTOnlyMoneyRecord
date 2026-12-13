"""PWA: manifest, service worker, impostazioni notifiche e iscrizioni Web Push."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from app.db.models import PushSubscription
from app.net import UnsafeUrlError, ensure_public_https
from app.services.notify import Notification
from app.web.deps import PROTECTED, ServicesDep
from app.web.templating import ASSET_VERSION, STATIC_DIR, render

public_router = APIRouter()
router = APIRouter(dependencies=PROTECTED)


@public_router.get("/manifest.webmanifest", include_in_schema=False)
async def manifest() -> JSONResponse:
    body: dict[str, Any] = {
        "name": "ig-autopost",
        "short_name": "Autopost",
        "description": "Programmazione dei post Instagram",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f1115",
        "theme_color": "#0f1115",
        "lang": "it",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {
                "src": "/static/icons/icon-maskable-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
        "shortcuts": [
            {"name": "Nuovo post", "url": "/posts/new"},
            {"name": "Calendario", "url": "/calendar"},
        ],
    }
    return JSONResponse(body, media_type="application/manifest+json")


_SW_SOURCE = (STATIC_DIR / "sw.js").read_text().replace("__ASSET_VERSION__", ASSET_VERSION)


@public_router.get("/sw.js", include_in_schema=False)
async def service_worker() -> Response:
    # Servito dalla radice perché lo scope del service worker sia "/".
    return Response(
        _SW_SOURCE,
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@public_router.get("/offline", include_in_schema=False)
async def offline(request: Request) -> Response:
    return render(request, "offline.html", {})


@public_router.get("/privacy", include_in_schema=False)
async def privacy(request: Request) -> Response:
    # Pública (serve per l'app Meta in Settings → Basic → Privacy Policy URL).
    st = request.app.state.settings
    return render(
        request,
        "privacy.html",
        {
            "app_host": st.app_host,
            "contact": st.vapid_subject.removeprefix("mailto:"),
            "retention_days": st.media_retention_days,
        },
    )


@router.get("/settings")
async def settings_page(request: Request, sv: ServicesDep) -> Response:
    async with sv.db.session() as s:
        n_subs = (await s.execute(select(func.count(PushSubscription.id)))).scalar_one()
    st = sv.settings
    return render(
        request,
        "settings.html",
        {
            "push_enabled": st.push_enabled,
            "telegram_enabled": st.telegram_enabled,
            "subscriptions": n_subs,
            "dry_run": st.dry_run,
            "scheduler_enabled": st.scheduler_enabled,
            "media_backend": st.media_backend.value,
            "retention_days": st.media_retention_days,
            "api_version": st.meta_api_version,
        },
    )


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=10, max_length=200)
    auth: str = Field(min_length=8, max_length=100)


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)
    keys: PushKeys


class Unsubscribe(BaseModel):
    endpoint: str = Field(max_length=1000)


@router.post("/push/subscribe")
async def subscribe(request: Request, sv: ServicesDep, body: PushSubscriptionIn) -> JSONResponse:
    if not sv.settings.push_enabled:
        raise HTTPException(409, "Notifiche push non configurate")
    if not body.endpoint.startswith("https://"):
        raise HTTPException(422, "endpoint non valido")
    try:
        # Niente SSRF: l'endpoint push deve puntare a un host pubblico (mai IP privati).
        ensure_public_https(body.endpoint)
    except UnsafeUrlError:
        raise HTTPException(422, "endpoint non valido") from None
    ua = request.headers.get("user-agent", "")[:300]
    async with sv.db.session() as s:
        existing = (
            await s.execute(
                select(PushSubscription).where(PushSubscription.endpoint == body.endpoint)
            )
        ).scalar_one_or_none()
        sub = existing or PushSubscription(endpoint=body.endpoint)
        sub.p256dh = body.keys.p256dh
        sub.auth = body.keys.auth
        sub.user_agent = ua
        sub.failures = 0
        s.add(sub)
        await s.commit()
    return JSONResponse({"ok": True})


@router.post("/push/unsubscribe")
async def unsubscribe(sv: ServicesDep, body: Unsubscribe) -> JSONResponse:
    async with sv.db.session() as s:
        await s.execute(delete(PushSubscription).where(PushSubscription.endpoint == body.endpoint))
        await s.commit()
    return JSONResponse({"ok": True})


@router.post("/push/test")
async def push_test(sv: ServicesDep) -> JSONResponse:
    await sv.notifier.send(
        Notification(
            title="🔔 Notifiche attive",
            body="Riceverai qui gli esiti delle pubblicazioni.",
            url="/settings",
            tag="test",
        )
    )
    return JSONResponse({"ok": True, "channels": [c.name for c in sv.notifier.channels]})
