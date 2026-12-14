"""Account Instagram: elenco, collegamento OAuth, verifica permessi, attiva/disattiva."""

from __future__ import annotations

import hmac
import secrets
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select

from app.db.models import Account, Post
from app.domain.enums import PostStatus
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.meta.errors import MetaError
from app.services.accounts import AccountError, AccountNotFoundError
from app.web.deps import PROTECTED, ServicesDep
from app.web.security import SESSION_OAUTH_STATE, flash
from app.web.templating import render

log = get_logger("web.accounts")
router = APIRouter(dependencies=PROTECTED)
# Il callback OAuth è esente dal login (lo chiama il browser di ritorno da Instagram), ma
# richiede lo `state` salvato nella sessione di chi ha avviato il collegamento.
callback_router = APIRouter()


@router.get("/accounts")
async def accounts(request: Request, sv: ServicesDep) -> Response:
    async with sv.db.session() as s:
        rows = (await s.execute(select(Account).order_by(Account.name))).scalars().all()
        queued = dict(
            (
                await s.execute(
                    select(Post.account_id, func.count(Post.id))
                    .where(Post.status.in_([PostStatus.SCHEDULED, PostStatus.PUBLISHING]))
                    .group_by(Post.account_id)
                )
            ).all()
        )
    return render(
        request,
        "accounts.html",
        {
            "accounts": rows,
            "queued": queued,
            "configured": bool(sv.settings.meta_app_id),
            "redirect_uri": sv.settings.oauth_redirect_uri,
        },
    )


@router.get("/accounts/connect")
async def connect(request: Request, sv: ServicesDep) -> Response:
    if not sv.settings.meta_app_id:
        flash(request, "META_APP_ID non configurato: vedi DEPLOY.md", "error")
        return RedirectResponse("/accounts", status_code=303)
    state = secrets.token_urlsafe(24)
    request.session[SESSION_OAUTH_STATE] = state
    # Doppio binario: oltre alla sessione, lo state vive lato server (10 min), così il
    # callback è valido anche se il browser di ritorno da Meta non manda il cookie.
    states: dict[str, datetime] = request.app.state.oauth_states
    cutoff = utcnow() - timedelta(minutes=10)
    for k in [k for k, t in states.items() if t < cutoff]:
        del states[k]
    states[state] = utcnow()
    return RedirectResponse(
        sv.accounts.authorize_url(sv.settings.oauth_redirect_uri, state), status_code=303
    )


@callback_router.get("/auth/meta/callback")
async def oauth_callback(
    request: Request,
    sv: ServicesDep,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
) -> Response:
    expected = request.session.pop(SESSION_OAUTH_STATE, None)
    states: dict[str, datetime] = request.app.state.oauth_states
    server_side = states.pop(state, None) if state else None
    session_ok = bool(expected and state and hmac.compare_digest(str(expected), state))
    if server_side is None and not session_ok:
        log.warning("oauth_bad_state")
        flash(request, "Collegamento non valido o scaduto: riprova da Account", "error")
        return RedirectResponse("/accounts", status_code=303)
    if error or not code:
        flash(
            request,
            "Collegamento annullato su Instagram"
            + (f" ({error_description[:200]})" if error_description else ""),
            "error",
        )
        return RedirectResponse("/accounts", status_code=303)
    try:
        connected = await sv.accounts.connect_from_code(code, sv.settings.oauth_redirect_uri)
    except AccountError as exc:
        flash(request, str(exc), "error")
    except MetaError as exc:
        log.warning("oauth_failed", error=exc.display)
        flash(
            request, "Instagram ha rifiutato il collegamento: {error}", "error", error=exc.display
        )
    else:
        if len(connected) == 1:
            flash(request, "Account @{username} collegato", username=connected[0].username)
        else:
            flash(
                request, "Collegati {names}", names=", ".join(f"@{a.username}" for a in connected)
            )
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/{account_id}/verify")
async def verify(request: Request, sv: ServicesDep, account_id: int) -> Response:
    try:
        check = await sv.accounts.verify(account_id)
    except AccountError as exc:
        raise HTTPException(404) from exc
    async with sv.db.session() as s:
        account = await s.get(Account, account_id)
    return render(request, "partials/account_check.html", {"check": check, "account": account})


@router.post("/accounts/{account_id}/toggle")
async def toggle(request: Request, sv: ServicesDep, account_id: int) -> Response:
    async with sv.db.session() as s:
        account = await s.get(Account, account_id)
    if account is None:
        raise HTTPException(404)
    enable = account.status.value == "disabled"
    updated = await sv.accounts.set_enabled(account_id, enable)
    flash(
        request,
        "Account {name} {action}",
        name=updated.name,
        action="riattivato" if enable else "disattivato",
    )
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/{account_id}/rename")
async def rename(
    request: Request, sv: ServicesDep, account_id: int, name: Annotated[str, Form()] = ""
) -> Response:
    try:
        await sv.accounts.rename(account_id, name)
        flash(request, "Nome aggiornato")
    except AccountNotFoundError as exc:
        raise HTTPException(404) from exc
    except AccountError as exc:
        flash(request, str(exc), "error")
    return RedirectResponse("/accounts", status_code=303)
