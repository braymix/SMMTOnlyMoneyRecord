from __future__ import annotations

import itertools

import pytest

from app.domain.enums import PostStatus as S
from app.domain.state import (
    TRANSITIONS,
    InvalidTransitionError,
    can_transition,
    ensure_transition,
    is_cancellable,
    is_editable,
)

ALLOWED = {
    (S.DRAFT, S.SCHEDULED),
    (S.DRAFT, S.CANCELLED),
    (S.SCHEDULED, S.DRAFT),
    (S.SCHEDULED, S.PUBLISHING),
    (S.SCHEDULED, S.CANCELLED),
    (S.SCHEDULED, S.FAILED),  # validazione fallita prima del lock
    (S.PUBLISHING, S.PUBLISHED),
    (S.PUBLISHING, S.FAILED),
    (S.PUBLISHING, S.SCHEDULED),  # transitorio o limite 24h
    (S.FAILED, S.SCHEDULED),  # riprova manuale
}


def test_every_status_has_an_entry() -> None:
    assert set(TRANSITIONS) == set(S)


@pytest.mark.parametrize(("current", "target"), list(itertools.product(S, S)))
def test_transition_table_is_exhaustive(current: S, target: S) -> None:
    expected = (current, target) in ALLOWED
    assert can_transition(current, target) is expected
    if expected:
        assert ensure_transition(current, target) is target
    else:
        with pytest.raises(InvalidTransitionError) as err:
            ensure_transition(current, target)
        assert err.value.current is current
        assert current.value in str(err.value)


@pytest.mark.parametrize("terminal", [S.PUBLISHED, S.CANCELLED])
def test_terminal_states_have_no_exit(terminal: S) -> None:
    assert TRANSITIONS[terminal] == frozenset()


def test_publishing_cannot_be_edited_or_cancelled() -> None:
    assert not is_editable(S.PUBLISHING)
    assert not is_cancellable(S.PUBLISHING)
    assert is_editable(S.SCHEDULED)
    assert is_cancellable(S.SCHEDULED)
    assert not is_editable(S.PUBLISHED)
    assert not is_editable(S.FAILED)
