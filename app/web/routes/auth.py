"""Login / logout. Una sola utenza (password in ADMIN_PASSWORD_HASH)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.auth.passwords import verify_password
from app.logs import get_logger
from app.web.deps import SettingsDep
from app.web.i18n import LANG_COOKIE, LOCALES
from app.web.security import (
    LoginRateLimiter,
    client_ip,
    is_authenticated,
    login_session,
    logout_session,
    require_login,
    safe_next,
    verify_csrf,
)
from app.web.templating import render

log = get_logger("web.auth")
router = APIRouter()


@router.get("/lang/{locale}", include_in_schema=False)
async def set_lang(locale: str, next: str = "/") -> Response:
    """Cambia lingua (cookie `lang`); torna a `next` o alla home."""
    from fastapi import HTTPException

    if locale not in LOCALES:
        raise HTTPException(404)
    resp = RedirectResponse(safe_next(next), status_code=303)
    resp.set_cookie(LANG_COOKIE, locale, max_age=365 * 24 * 3600, samesite="lax")
    return resp


def _ip(request: Request) -> str:
    # Ultimo hop di X-Forwarded-For (aggiunto da Traefik, l'unico peer HTTP del container).
    return client_ip(request)


@router.get("/login")
async def login_form(request: Request, next: str = "/") -> Response:
    if is_authenticated(request):
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", {"next": safe_next(next)})


@router.post("/login", dependencies=[Depends(verify_csrf)])
async def login(
    request: Request,
    settings: SettingsDep,
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",
) -> Response:
    limiter: LoginRateLimiter = request.app.state.login_limiter
    ip = _ip(request)
    target = safe_next(next)
    if limiter.blocked(ip):
        log.warning("login_rate_limited", ip=ip)
        return render(
            request,
            "login.html",
            {"next": target, "error": "Troppi tentativi. Riprova tra qualche minuto."},
            status_code=429,
        )
    if not verify_password(settings.admin_password_hash.get_secret_value(), password):
        limiter.failure(ip)
        log.warning("login_failed", ip=ip)
        return render(
            request, "login.html", {"next": target, "error": "Password errata."}, status_code=401
        )
    limiter.success(ip)
    login_session(request)
    log.info("login_ok", ip=ip)
    return RedirectResponse(target, status_code=303)


@router.post("/logout", dependencies=[Depends(require_login), Depends(verify_csrf)])
async def logout(request: Request) -> Response:
    logout_session(request)
    return RedirectResponse("/login", status_code=303)
