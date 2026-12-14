"""Entry point FastAPI. Il lifespan apre il database (e, dalla Fase 3, avvia lo scheduler)."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.config import MediaBackend, Settings, get_settings
from app.db.session import Database
from app.logs import configure_logging, get_logger
from app.scheduler.loop import scheduler_status
from app.services.container import Services, build_services
from app.web import media_routes, templating
from app.web.routes import accounts, auth, dashboard, imports, posts, pwa, uploads
from app.web.security import (
    BodyLimitMiddleware,
    LoginRateLimiter,
    LoginRequired,
    SecurityHeadersMiddleware,
    build_csp,
)

log = get_logger("app")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, json=settings.is_prod)
        services = build_services(settings)
        app.state.settings = settings
        app.state.services = services
        app.state.db = services.db
        app.state.media_store = services.store
        if settings.scheduler_enabled:
            services.scheduler.start()
        log.info("startup", env=settings.app_env.value, host=settings.app_host)
        try:
            yield
        finally:
            await services.aclose()
            log.info("shutdown")

    app = FastAPI(
        title="ig-autopost",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # Disponibili anche prima del lifespan (TestClient senza `with`, handler d'errore).
    app.state.settings = settings
    app.state.login_limiter = LoginRateLimiter(
        settings.login_max_attempts,
        settings.login_window_s,
        global_max=settings.login_global_max_attempts,
        max_keys=settings.login_limiter_max_keys,
    )
    app.state.upload_semaphore = asyncio.Semaphore(settings.max_concurrent_uploads)
    # Stati OAuth emessi da /accounts/connect: il callback li valida qui, così funziona
    # anche se il browser di ritorno da Meta non condivide il cookie di sessione (PWA/iOS).
    app.state.oauth_states = {}
    templating.configure(settings)

    session_secret = settings.session_secret.get_secret_value()
    if not session_secret:
        # Solo dev/test (in prod la config lo rifiuta): sessioni valide fino al riavvio.
        session_secret = secrets.token_urlsafe(48)
        log.warning("session_secret_missing_using_ephemeral")
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="igap_session",
        max_age=settings.session_max_age_s,
        same_site="lax",
        https_only=settings.is_prod,
    )
    # BodyLimit va dentro SecurityHeaders (aggiunto prima = più interno): blocca un body
    # troppo grande (413) prima che CSRF o gli handler lo leggano, e la sua risposta 413
    # attraversa comunque SecurityHeaders, che è il più esterno e mette gli header di
    # sicurezza su TUTTE le risposte. Il margine di 1 MB copre i campi multipart oltre il file.
    app.add_middleware(
        BodyLimitMiddleware,
        max_bytes=settings.max_upload_mb * 1024 * 1024 + 1024 * 1024,
    )
    app.add_middleware(
        SecurityHeadersMiddleware,
        csp=build_csp(_media_origins(settings)),
        hsts=settings.is_prod,
    )

    app.mount("/static", StaticFiles(directory=templating.STATIC_DIR), name="static")
    app.include_router(media_routes.router)
    app.include_router(pwa.public_router)
    app.include_router(auth.router)
    app.include_router(accounts.callback_router)
    for module in (dashboard, posts, uploads, accounts, imports, pwa):
        app.include_router(module.router)

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired) -> Response:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        url = f"/login?next={quote(target, safe='/')}" if request.method == "GET" else "/login"
        if request.headers.get("hx-request") == "true":
            return Response(status_code=204, headers={"HX-Redirect": url})
        if _wants_json(request):
            return JSONResponse({"error": "login richiesto"}, status_code=401)
        return RedirectResponse(url, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if _wants_json(request) or request.url.path.startswith(("/media/", "/static/")):
            return JSONResponse(
                {"error": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
        message = {
            403: "Sessione scaduta o richiesta non valida. Ricarica la pagina e riprova.",
            404: "Pagina non trovata.",
        }.get(exc.status_code, str(exc.detail))
        return templating.render(
            request,
            "error.html",
            {"code": exc.status_code, "message": message},
            status_code=exc.status_code,
        )

    @app.get("/health", include_in_schema=False)
    async def health(request: Request) -> JSONResponse:
        db: Database = request.app.state.db
        services: Services = request.app.state.services
        body: dict[str, Any] = {"status": "ok"}
        try:
            async with db.session() as s:
                await s.execute(text("SELECT 1"))
            body["db"] = "ok"
        except Exception:  # pragma: no cover - dipende dall'ambiente
            log.exception("health_db_failed")
            return JSONResponse({"status": "error", "db": "error"}, status_code=503)
        if settings.scheduler_enabled:
            status = await scheduler_status(db)
            # Il processo è sano anche se il primo tick non è ancora avvenuto: il container
            # non deve finire in rollback per questo. Si segnala solo un task morto.
            body["scheduler"] = "ok" if services.scheduler.running else "stopped"
            body["scheduler_last_tick_s"] = status["seconds_ago"]
            if not services.scheduler.running:
                body["status"] = "degraded"
                return JSONResponse(body, status_code=503)
        return JSONResponse(body)

    return app


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return request.url.path.startswith(("/push/", "/uploads")) or (
        "application/json" in accept and "text/html" not in accept
    )


def _media_origins(settings: Settings) -> list[str]:
    """Origini extra per <img>/<video> quando i media stanno su S3/R2 (URL firmati)."""
    if settings.media_backend is not MediaBackend.S3 or not settings.s3_endpoint_url:
        return []
    parts = urlsplit(settings.s3_endpoint_url)
    origins = [f"{parts.scheme}://{parts.netloc}"]
    if settings.s3_bucket:
        origins.append(f"{parts.scheme}://{settings.s3_bucket}.{parts.netloc}")
    return origins


app = create_app()
