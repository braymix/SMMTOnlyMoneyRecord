from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app.domain.timeutil import (
    NonExistentTimeError,
    ensure_utc,
    format_local,
    local_day_bounds_utc,
    local_to_utc,
    parse_local,
    utc_to_local,
)


def test_winter_and_summer_offsets() -> None:
    assert local_to_utc(datetime(2026, 1, 15, 12, 0)).utc == datetime(
        2026, 1, 15, 11, 0, tzinfo=UTC
    )
    assert local_to_utc(datetime(2026, 7, 15, 12, 0)).utc == datetime(
        2026, 7, 15, 10, 0, tzinfo=UTC
    )


def test_spring_forward_gap_is_rejected() -> None:
    # 29/03/2026: a Roma si passa dalle 02:00 alle 03:00.
    with pytest.raises(NonExistentTimeError, match="non esiste"):
        local_to_utc(datetime(2026, 3, 29, 2, 30))
    # Gli estremi esistono.
    assert local_to_utc(datetime(2026, 3, 29, 1, 59)).utc == datetime(
        2026, 3, 29, 0, 59, tzinfo=UTC
    )
    assert local_to_utc(datetime(2026, 3, 29, 3, 0)).utc == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)


def test_fall_back_ambiguous_uses_first_occurrence() -> None:
    # 25/10/2026: le 02:30 capitano due volte; si prende la prima (ancora CEST, UTC+2).
    conv = local_to_utc(datetime(2026, 10, 25, 2, 30))
    assert conv.ambiguous is True
    assert conv.utc == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert local_to_utc(datetime(2026, 10, 25, 4, 0)).ambiguous is False


def test_local_to_utc_rejects_aware() -> None:
    with pytest.raises(ValueError, match="naive"):
        local_to_utc(datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-24 18:30", datetime(2026, 12, 24, 17, 30, tzinfo=UTC)),
        ("2026-12-24T18:30", datetime(2026, 12, 24, 17, 30, tzinfo=UTC)),
        ("2026-06-01T09:00:00", datetime(2026, 6, 1, 7, 0, tzinfo=UTC)),
        ("2026-06-01T09:00:00Z", datetime(2026, 6, 1, 9, 0, tzinfo=UTC)),
        ("2026-06-01T09:00:00+02:00", datetime(2026, 6, 1, 7, 0, tzinfo=UTC)),
    ],
)
def test_parse_local(text: str, expected: datetime) -> None:
    assert parse_local(text).utc == expected


def test_parse_local_invalid() -> None:
    with pytest.raises(ValueError, match="non valida"):
        parse_local("domani alle otto")


def test_roundtrip_and_format() -> None:
    utc = datetime(2026, 8, 10, 16, 45, tzinfo=UTC)
    local = utc_to_local(utc)
    assert local.hour == 18
    assert format_local(utc) == "10/08/2026 18:45"
    assert format_local(None) == "—"
    assert format_local(utc, "UTC", "%H:%M") == "16:45"


def test_ensure_utc() -> None:
    plus2 = timezone(timedelta(hours=2))
    assert ensure_utc(datetime(2026, 1, 1, 12, tzinfo=plus2)) == datetime(
        2026, 1, 1, 10, tzinfo=UTC
    )
    with pytest.raises(ValueError, match="naive"):
        ensure_utc(datetime(2026, 1, 1))


@pytest.mark.parametrize(
    ("day", "hours"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25), (date(2026, 5, 5), 24)]
)
def test_day_bounds_handle_dst(day: date, hours: int) -> None:
    start, end = local_day_bounds_utc(day)
    assert end - start == timedelta(hours=hours)
