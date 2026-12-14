"""event_stats: aggregazione pura degli eventi per i grafici della pagina Log."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.domain.enums import EventKind, EventLevel
from app.services.events import event_stats

SINCE = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def test_event_stats_buckets_totals_by_kind() -> None:
    rows = [
        (SINCE + timedelta(minutes=5), EventLevel.INFO, EventKind.PUBLISH),
        (SINCE + timedelta(minutes=70), EventLevel.ERROR, EventKind.SCHEDULER),
        (SINCE + timedelta(hours=3), EventLevel.INFO, EventKind.PUBLISH),
        (SINCE + timedelta(hours=3, minutes=1), EventLevel.WARNING, EventKind.PUBLISH),
    ]
    out = event_stats(rows, SINCE, SINCE + timedelta(hours=24), 24)
    assert out["totals"] == {"info": 2, "warning": 1, "error": 1, "total": 4}
    assert len(out["timeline"]) == 24
    assert out["window"]["bucket_hours"] == 1
    assert out["timeline"][0]["info"] == 1
    assert out["timeline"][1]["error"] == 1
    assert out["timeline"][3]["info"] == 1
    assert out["timeline"][3]["warning"] == 1
    assert out["timeline"][23]["info"] == 0
    assert out["by_kind"] == [
        {"kind": "publish", "count": 3},
        {"kind": "scheduler", "count": 1},
    ]
    assert out["window"]["since"] == SINCE.isoformat()


def test_event_stats_week_window_uses_wider_buckets() -> None:
    out = event_stats([], SINCE, SINCE + timedelta(hours=168), 168)
    assert len(out["timeline"]) == 24
    assert out["window"]["bucket_hours"] == 7
    assert out["totals"]["total"] == 0


def test_event_stats_accepts_level_as_string() -> None:
    rows = [(SINCE + timedelta(minutes=1), "error", "token")]  # type: ignore[list-item]
    out = event_stats(rows, SINCE, SINCE + timedelta(hours=24), 24)
    assert out["totals"]["error"] == 1
    assert out["by_kind"] == [{"kind": "token", "count": 1}]
