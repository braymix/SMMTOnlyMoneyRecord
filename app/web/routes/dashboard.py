"""Dashboard e log eventi."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.models import Account, Event, Post
from app.domain.enums import EventKind, EventLevel, PostStatus
from app.domain.timeutil import utcnow
from app.scheduler.loop import scheduler_status
from app.web.deps import PROTECTED, ServicesDep
from app.web.templating import render

router = APIRouter(dependencies=PROTECTED)
LOG_PAGE = 50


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
    account_id = int(account) if account.isdigit() else None
    post_id = int(post) if post.isdigit() else None
    q = select(Event).order_by(Event.ts.desc(), Event.id.desc())
    if level in EventLevel.__members__.values():
        q = q.where(Event.level == EventLevel(level))
    if kind in EventKind.__members__.values():
        q = q.where(Event.kind == EventKind(kind))
    if account_id:
        q = q.where(Event.account_id == account_id)
    if post_id:
        q = q.where(Event.post_id == post_id)
    async with sv.db.session() as s:
        rows = (
            (await s.execute(q.offset((page - 1) * LOG_PAGE).limit(LOG_PAGE + 1))).scalars().all()
        )
        accounts = (await s.execute(select(Account).order_by(Account.name))).scalars().all()
    ctx = {
        "events": rows[:LOG_PAGE],
        "has_more": len(rows) > LOG_PAGE,
        "page": page,
        "filters": {"level": level, "kind": kind, "account": account_id, "post": post_id},
        "accounts": {a.id: a for a in accounts},
        "levels": list(EventLevel),
        "kinds": list(EventKind),
    }
    if request.headers.get("hx-request") == "true":
        return render(request, "partials/log_rows.html", ctx)
    return render(request, "logs.html", ctx)
