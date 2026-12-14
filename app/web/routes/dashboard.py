"""Dashboard e log eventi."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.models import Account, Event, Post
from app.domain.enums import EventKind, EventLevel, PostStatus
from app.domain.timeutil import utcnow
from app.scheduler.loop import scheduler_status
from app.services.container import Services
from app.services.events import event_stats
from app.web.deps import PROTECTED, ServicesDep, is_htmx
from app.web.security import flash
from app.web.templating import render

router = APIRouter(dependencies=PROTECTED)
LOG_PAGE = 50
STATS_MAX_HOURS = 744  # 31 giorni


def _event_filters(
    level: str, kind: str, account: str, post: str
) -> tuple[list[Any], int | None, int | None]:
    """Clausole WHERE riutilizzate da /logs e /logs/stats + id account/post."""
    clauses: list[Any] = []
    if level in EventLevel.__members__.values():
        clauses.append(Event.level == EventLevel(level))
    if kind in EventKind.__members__.values():
        clauses.append(Event.kind == EventKind(kind))
    account_id = int(account) if account.isdigit() else None
    post_id = int(post) if post.isdigit() else None
    if account_id:
        clauses.append(Event.account_id == account_id)
    if post_id:
        clauses.append(Event.post_id == post_id)
    return clauses, account_id, post_id


@router.get("/")
async def dashboard(request: Request, sv: ServicesDep) -> Response:
    now = utcnow()
    async with sv.db.session() as s:
        counts = dict(
            (await s.execute(select(Post.status, func.count(Post.id)).group_by(Post.status))).all()
        )
        upcoming = (
            (
                await s.execute(
                    select(Post)
                    .options(selectinload(Post.account))
                    .where(Post.status.in_([PostStatus.SCHEDULED, PostStatus.PUBLISHING]))
                    .order_by(Post.scheduled_at)
                    .limit(6)
                )
            )
            .scalars()
            .all()
        )
        failed = (
            (
                await s.execute(
                    select(Post)
                    .options(selectinload(Post.account))
                    .where(Post.status == PostStatus.FAILED)
                    .order_by(Post.updated_at.desc())
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
        published_7d = (
            await s.execute(
                select(func.count(Post.id)).where(
                    Post.status == PostStatus.PUBLISHED,
                    Post.published_at >= now - timedelta(days=7),
                )
            )
        ).scalar_one()
        accounts = (await s.execute(select(Account).order_by(Account.name))).scalars().all()
    sched = await scheduler_status(sv.db, now)
    return render(
        request,
        "dashboard.html",
        {
            "counts": counts,
            "upcoming": upcoming,
            "failed": failed,
            "published_7d": published_7d,
            "accounts": accounts,
            "scheduler": sched,
            "scheduler_enabled": sv.settings.scheduler_enabled,
            "now": now,
        },
    )


@router.get("/logs")
async def logs(
    request: Request,
    sv: ServicesDep,
    level: str = "",
    kind: str = "",
    account: str = "",
    post: str = "",
    page: int = 1,
) -> Response:
    page = max(page, 1)
    clauses, account_id, post_id = _event_filters(level, kind, account, post)
    now = utcnow()
    q = select(Event).order_by(Event.ts.desc(), Event.id.desc()).where(*clauses)
    async with sv.db.session() as s:
        rows = (
            (await s.execute(q.offset((page - 1) * LOG_PAGE).limit(LOG_PAGE + 1))).scalars().all()
        )
        accounts = (await s.execute(select(Account).order_by(Account.name))).scalars().all()
        # KPI delle ultime 24 h (con gli stessi filtri) per le stat sopra i grafici.
        kpi_q = (
            select(Event.level, func.count(Event.id))
            .where(Event.ts >= now - timedelta(hours=24), *clauses)
            .group_by(Event.level)
        )
        kpi_rows = (await s.execute(kpi_q)).all()
    kpi = {lv.value: 0 for lv in EventLevel}
    for lv, n in kpi_rows:
        kpi[lv.value if isinstance(lv, EventLevel) else str(lv)] = n
    ctx = {
        "events": rows[:LOG_PAGE],
        "has_more": len(rows) > LOG_PAGE,
        "page": page,
        "filters": {"level": level, "kind": kind, "account": account_id, "post": post_id},
        "accounts": {a.id: a for a in accounts},
        "levels": list(EventLevel),
        "kinds": list(EventKind),
        "kpi": kpi,
        "kpi_total": sum(kpi.values()),
        "scheduler": await scheduler_status(sv.db, now),
        "running": sv.scheduler.running,
        "scheduler_enabled": sv.settings.scheduler_enabled,
    }
    if is_htmx(request):
        return render(request, "partials/log_rows.html", ctx)
    return render(request, "logs.html", ctx)


@router.get("/logs/stats")
async def logs_stats(
    request: Request,
    sv: ServicesDep,
    level: str = "",
    kind: str = "",
    account: str = "",
    post: str = "",
    hours: int = Query(default=24, ge=1, le=STATS_MAX_HOURS),
) -> JSONResponse:
    """Dati JSON per i grafici della pagina Log (timeline per livello + conteggi per tipo)."""
    now = utcnow()
    since = now - timedelta(hours=hours)
    clauses, _, _ = _event_filters(level, kind, account, post)
    async with sv.db.session() as s:
        q = select(Event.ts, Event.level, Event.kind).where(Event.ts >= since, *clauses)
        rows = (await s.execute(q)).all()
    stats = event_stats(rows, since, now, hours)
    sched = await scheduler_status(sv.db, now)
    last_tick = sched["last_tick_at"]
    return JSONResponse(
        {
            **stats,
            "scheduler": {
                **sched,
                "last_tick_at": last_tick.isoformat() if isinstance(last_tick, datetime) else None,
                "running": sv.scheduler.running,
                "enabled": sv.settings.scheduler_enabled,
            },
        }
    )


async def _scheduler_controls(request: Request, sv: Services) -> Response:
    """Partial con stato e pulsanti dello scheduler; senza HTMX si torna a /logs."""
    sched = await scheduler_status(sv.db, utcnow())
    ctx = {
        "scheduler": sched,
        "running": sv.scheduler.running,
        "scheduler_enabled": sv.settings.scheduler_enabled,
    }
    if is_htmx(request):
        return render(request, "partials/scheduler_controls.html", ctx)
    return RedirectResponse("/logs", status_code=303)


@router.post("/logs/scheduler/start")
async def scheduler_start(request: Request, sv: ServicesDep) -> Response:
    sv.scheduler.start()
    if not is_htmx(request):
        flash(request, "Scheduler avviato")
    return await _scheduler_controls(request, sv)


@router.post("/logs/scheduler/stop")
async def scheduler_stop(request: Request, sv: ServicesDep) -> Response:
    await sv.scheduler.stop()
    if not is_htmx(request):
        flash(request, "Scheduler fermato")
    return await _scheduler_controls(request, sv)


@router.post("/logs/scheduler/wake")
async def scheduler_wake(request: Request, sv: ServicesDep) -> Response:
    sv.scheduler.wake()
    if not is_htmx(request):
        flash(request, "Giro dello scheduler avviato")
    return await _scheduler_controls(request, sv)
