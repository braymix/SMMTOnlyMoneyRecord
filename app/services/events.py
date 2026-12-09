"""Eventi per la pagina Log e la dashboard (tabella `events`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event
from app.domain.enums import EventKind, EventLevel
from app.logs import get_logger, redact_value

log = get_logger("events")


def record_event(
    session: AsyncSession,
    kind: EventKind,
    message: str,
    *,
    level: EventLevel = EventLevel.INFO,
    account_id: int | None = None,
    post_id: int | None = None,
    data: dict[str, Any] | None = None,
) -> Event:
    """Aggiunge l'evento alla sessione (il commit lo fa il chiamante)."""
    clean = redact_value(None, data or {})
    event = Event(
        kind=kind,
        level=level,
        message=message,
        account_id=account_id,
        post_id=post_id,
        data=clean,
    )
    session.add(event)
    log.info(
        "event",
        kind=kind.value,
        level=level.value,
        account_id=account_id,
        post_id=post_id,
        message=message,
    )
    return event
