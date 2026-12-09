"""Lock di pubblicazione nel database (funziona uguale su SQLite e Postgres).

Acquisizione con UNA `UPDATE` condizionale: vince solo chi la esegue con rowcount == 1.
Un post è prendibile se è `scheduled` e scaduto, oppure `publishing` con lock scaduto
(processo morto a metà: si riprende da `publish_step`).
Tutte le scritture successive sono condizionate a `lock_token`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Post
from app.domain.enums import PostStatus


class LockLostError(Exception):
    """Un altro worker ha preso il post (il nostro lock è scaduto)."""


def due_condition(now: datetime) -> Any:
    scheduled_due = and_(
        Post.status == PostStatus.SCHEDULED,
        Post.scheduled_at.is_not(None),
        Post.scheduled_at <= now,
        or_(Post.next_attempt_at.is_(None), Post.next_attempt_at <= now),
    )
    stale_lock = and_(
        Post.status == PostStatus.PUBLISHING,
        or_(Post.locked_until.is_(None), Post.locked_until < now),
    )
    return or_(scheduled_due, stale_lock)


async def find_due(s: AsyncSession, now: datetime, limit: int) -> list[int]:
    rows = await s.execute(
        select(Post.id)
        .where(due_condition(now))
        .order_by(Post.scheduled_at.asc(), Post.id.asc())
        .limit(limit)
    )
    return list(rows.scalars())


async def acquire(s: AsyncSession, post_id: int, now: datetime, ttl_s: int) -> str | None:
    token = str(uuid.uuid4())
    result: CursorResult[Any] = await s.execute(  # type: ignore[assignment]
        update(Post)
        .where(Post.id == post_id, due_condition(now))
        .values(
            status=PostStatus.PUBLISHING,
            lock_token=token,
            locked_until=now + timedelta(seconds=ttl_s),
        )
        .execution_options(synchronize_session=False)
    )
    await s.commit()
    return token if result.rowcount == 1 else None


async def guarded_update(s: AsyncSession, post_id: int, token: str, **values: Any) -> None:
    """UPDATE solo se il lock è ancora nostro; altrimenti LockLostError."""
    result: CursorResult[Any] = await s.execute(  # type: ignore[assignment]
        update(Post)
        .where(Post.id == post_id, Post.lock_token == token)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await s.rollback()
        raise LockLostError(f"lock perso sul post {post_id}")
