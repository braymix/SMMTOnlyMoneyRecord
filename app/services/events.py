"""Eventi per la pagina Log e la dashboard (tabella `events`)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event
from app.domain.enums import EventKind, EventLevel
from app.logs import get_logger, redact_value

log = get_logger("events")

LEVEL_KEYS = ("info", "warning", "error")


def event_stats(
    rows: Iterable[tuple[datetime, Any, Any]],
    since: datetime,
    until: datetime,
    hours: int,
) -> dict[str, Any]:
    """Aggrega gli eventi per i grafici della pagina Log (funzione pura, testabile).

    `rows` sono tuple (ts, level, kind); torna la finestra, i totali per livello,
    la timeline a ~24 bucket e il conteggio per tipo di evento.
    """
    bucket_hours = max(1, hours // 24)
    bucket_s = bucket_hours * 3600
    span_s = max(1, int((until - since).total_seconds()))
    n_buckets = -(-span_s // bucket_s)  # ceil
    timeline: list[dict[str, Any]] = [
        {
            "bucket": (since + timedelta(seconds=i * bucket_s)).isoformat(),
            **dict.fromkeys(LEVEL_KEYS, 0),
        }
        for i in range(n_buckets)
    ]
    counts = dict.fromkeys(LEVEL_KEYS, 0)
    by_kind: dict[str, int] = {}
    for ts, level, kind in rows:
        lv = level.value if isinstance(level, EventLevel) else str(level)
        key = lv if lv in counts else "info"
        kv = kind.value if isinstance(kind, EventKind) else str(kind)
        counts[key] += 1
        by_kind[kv] = by_kind.get(kv, 0) + 1
        idx = int((ts - since).total_seconds() // bucket_s)
        if 0 <= idx < n_buckets:
            timeline[idx][key] += 1
    return {
        "window": {
            "hours": hours,
            "since": since.isoformat(),
            "until": until.isoformat(),
            "bucket_hours": bucket_hours,
        },
        "totals": {**counts, "total": sum(counts.values())},
        "timeline": timeline,
        "by_kind": [
            {"kind": k, "count": c}
            for k, c in sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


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
