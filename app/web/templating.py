"""Jinja2: template, filtri (orari in Europe/Rome, etichette in italiano) e render."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import Settings
from app.domain.enums import AccountStatus, EventLevel, PostFormat, PostStatus
from app.domain.timeutil import format_local, utc_to_local, utcnow
from app.meta.client import COMMENTS_SCOPE, INSIGHTS_SCOPE
from app.web.i18n import _CURRENT_LOCALE, current_locale, detect_locale, set_locale, translate
from app.web.security import csrf_token, is_authenticated, pop_flashes

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


def _asset_version() -> str:
    """Hash degli asset: cambia a ogni deploy che li modifica (cache del browser e della PWA)."""
    h = hashlib.sha256()
    for name in ("app.css", "app.js", "htmx.min.js"):
        h.update((STATIC_DIR / name).read_bytes())
    return h.hexdigest()[:10]


ASSET_VERSION = _asset_version()

STATUS_LABELS = {
    PostStatus.DRAFT: "Bozza",
    PostStatus.SCHEDULED: "Programmato",
    PostStatus.PUBLISHING: "In pubblicazione",
    PostStatus.PUBLISHED: "Pubblicato",
    PostStatus.FAILED: "Fallito",
    PostStatus.CANCELLED: "Annullato",
}
FORMAT_LABELS = {
    PostFormat.PHOTO: "Foto",
    PostFormat.CAROUSEL: "Carosello",
    PostFormat.REEL: "Reel",
    PostFormat.STORY: "Storia",
}
ACCOUNT_STATUS_LABELS = {
    AccountStatus.ACTIVE: "Attivo",
    AccountStatus.NEEDS_REAUTH: "Da ricollegare",
    AccountStatus.DISABLED: "Disattivato",
}
LEVEL_LABELS = {EventLevel.INFO: "Info", EventLevel.WARNING: "Avviso", EventLevel.ERROR: "Errore"}
WEEKDAYS = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
MONTHS = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
]  # fmt: skip

OPTIONAL_SCOPE_LABELS = [(COMMENTS_SCOPE, "Commenti"), (INSIGHTS_SCOPE, "Statistiche")]

# Ordine e nomi delle statistiche mostrate nel dettaglio del post.
INSIGHT_LABELS = [
    ("views", "Visualizzazioni"),
    ("reach", "Account raggiunti"),
    ("like_count", "Mi piace"),
    ("comments_count", "Commenti"),
    ("saved", "Salvataggi"),
    ("shares", "Condivisioni"),
    ("replies", "Risposte"),
    ("total_interactions", "Interazioni"),
    ("profile_visits", "Visite al profilo"),
    ("follows", "Nuovi follower"),
    ("ig_reels_avg_watch_time", "Visione media"),
]

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
env = templates.env
env.globals.update(
    t=lambda msgid, **kw: translate(current_locale(), msgid, **kw),
    STATUS_LABELS=STATUS_LABELS,
    FORMAT_LABELS=FORMAT_LABELS,
    ACCOUNT_STATUS_LABELS=ACCOUNT_STATUS_LABELS,
    LEVEL_LABELS=LEVEL_LABELS,
    INSIGHT_LABELS=INSIGHT_LABELS,
    ASSET_VERSION=ASSET_VERSION,
    OPTIONAL_SCOPE_LABELS=OPTIONAL_SCOPE_LABELS,
    WEEKDAYS=WEEKDAYS,
    MONTHS=MONTHS,
    PostStatus=PostStatus,
    PostFormat=PostFormat,
    AccountStatus=AccountStatus,
)


def _tz(ctx_tz: str | None) -> str:
    return ctx_tz or "Europe/Rome"


def local_filter(dt: datetime | None, fmt: str = "%d/%m/%Y %H:%M") -> str:
    return format_local(dt, _tz(env.globals.get("TZ")), fmt)  # type: ignore[arg-type]


def local_input(dt: datetime | None) -> str:
    """Valore per <input type=date/time>: 'YYYY-MM-DDTHH:MM' in ora locale."""
    if dt is None:
        return ""
    return utc_to_local(dt, _tz(env.globals.get("TZ"))).strftime("%Y-%m-%dT%H:%M")  # type: ignore[arg-type]


def relative(dt: datetime | None, now: datetime | None = None) -> str:
    """'tra 2 h', '5 min fa'... per la dashboard."""
    if dt is None:
        return "—"
    delta = (dt - (now or utcnow())).total_seconds()
    future = delta >= 0
    s = abs(delta)
    if s < 60:
        text = "pochi secondi"
    elif s < 3600:
        text = f"{int(s // 60)} min"
    elif s < 86400:
        text = f"{int(s // 3600)} h"
    else:
        days = int(s // 86400)
        text = "1 giorno" if days == 1 else f"{days} giorni"
    return f"tra {text}" if future else f"{text} fa"


def filesize(n: int | None) -> str:
    if not n:
        return "—"
    size = float(n)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def metric(value: float | None, key: str = "") -> str:
    """12345 -> '12.345'; il tempo medio di visione arriva in millisecondi."""
    if value is None:
        return "—"
    if key == "ig_reels_avg_watch_time":
        return f"{value / 1000:.1f} s".replace(".", ",")
    return f"{int(value):,}".replace(",", ".")


env.filters.update(
    local=local_filter,
    local_input=local_input,
    relative=relative,
    filesize=filesize,
    metric=metric,
)


def configure(settings: Settings) -> None:
    env.globals["TZ"] = settings.default_timezone
    env.globals["APP_HOST"] = settings.app_host
    env.globals["DRY_RUN"] = settings.dry_run
    env.globals["VAPID_PUBLIC_KEY"] = settings.vapid_public_key


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    locale = detect_locale(request)
    token = set_locale(locale)

    def t(msgid: str, **kw: object) -> str:
        return translate(locale, msgid, **kw)

    flashes = []
    for f in pop_flashes(request):
        params = {k: v for k, v in f.items() if k not in ("kind", "msgid")}
        flashes.append({"kind": f["kind"], "text": t(f.get("msgid", ""), **params)})
    ctx: dict[str, Any] = {
        "csrf_token": csrf_token(request),
        "flashes": flashes,
        "logged_in": is_authenticated(request),
        "path": request.url.path,
        "is_htmx": request.headers.get("hx-request") == "true",
        "t": t,
        "locale": locale,
        "STATUS_LABELS": {k: t(v) for k, v in STATUS_LABELS.items()},
        "FORMAT_LABELS": {k: t(v) for k, v in FORMAT_LABELS.items()},
        "ACCOUNT_STATUS_LABELS": {k: t(v) for k, v in ACCOUNT_STATUS_LABELS.items()},
        "LEVEL_LABELS": {k: t(v) for k, v in LEVEL_LABELS.items()},
        "INSIGHT_LABELS": [(k, t(v)) for k, v in INSIGHT_LABELS],
        "OPTIONAL_SCOPE_LABELS": [(s, t(v)) for s, v in OPTIONAL_SCOPE_LABELS],
        "WEEKDAYS": [t(d) for d in WEEKDAYS],
        "MONTHS": [t(m) for m in MONTHS],
    }
    ctx.update(context or {})
    try:
        response = templates.TemplateResponse(
            request, name, ctx, status_code=status_code, headers=headers
        )
    finally:
        _CURRENT_LOCALE.reset(token)
    response.headers.setdefault("Cache-Control", "no-store")
    return response
