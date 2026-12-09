from __future__ import annotations

import pytest

from app.scheduler.retry import backoff_seconds


@pytest.mark.parametrize(
    ("attempt", "expected"), [(1, 60), (2, 120), (3, 240), (4, 480), (7, 3600), (20, 3600)]
)
def test_exponential_without_jitter(attempt: int, expected: float) -> None:
    assert backoff_seconds(attempt, jitter=lambda: 0.5) == expected


def test_jitter_bounds_and_cap() -> None:
    assert backoff_seconds(1, jitter=lambda: 0.0) == pytest.approx(48)
    assert backoff_seconds(1, jitter=lambda: 1.0) == pytest.approx(72)
    assert backoff_seconds(10, jitter=lambda: 1.0) == 3600


def test_retry_after_is_respected() -> None:
    assert backoff_seconds(1, retry_after_s=600, jitter=lambda: 0.5) == 600
    assert backoff_seconds(3, retry_after_s=10, jitter=lambda: 0.5) == 240


def test_attempt_must_start_at_one() -> None:
    with pytest.raises(ValueError, match="1"):
        backoff_seconds(0)
