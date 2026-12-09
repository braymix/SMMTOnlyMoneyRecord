"""Backoff esponenziale con jitter per gli errori transitori."""

from __future__ import annotations

import random
from collections.abc import Callable


def backoff_seconds(
    attempt: int,
    *,
    base_s: float = 60,
    max_s: float = 3600,
    retry_after_s: float | None = None,
    jitter: Callable[[], float] = random.random,
) -> float:
    """Attesa prima del tentativo successivo.

    attempt=1 -> ~base, 2 -> ~2*base, 3 -> ~4*base ... fino a max_s.
    Jitter ±20% per non far ripartire insieme tanti post. Se Meta indica un Retry-After
    più lungo, si rispetta quello.
    """
    if attempt < 1:
        raise ValueError("attempt parte da 1")
    delay = min(base_s * 2 ** (attempt - 1), max_s)
    delay *= 0.8 + 0.4 * jitter()
    if retry_after_s is not None:
        delay = max(delay, retry_after_s)
    return float(min(delay, max_s) if retry_after_s is None else delay)
