"""State machine dei post: l'UNICO posto dove sono definite le transizioni ammesse.

draft ──► scheduled ──► publishing ──► published
  │          │  ▲            │
  │          │  └────────────┤  transitorio / limite 24h: torna `scheduled`
  │          ▼               └──► failed
  └──────► cancelled         failed ──(riprova manuale)──► scheduled
"""

from __future__ import annotations

from types import MappingProxyType

from app.domain.enums import PostStatus

S = PostStatus

TRANSITIONS: MappingProxyType[PostStatus, frozenset[PostStatus]] = MappingProxyType(
    {
        S.DRAFT: frozenset({S.SCHEDULED, S.CANCELLED}),
        S.SCHEDULED: frozenset({S.DRAFT, S.PUBLISHING, S.CANCELLED, S.FAILED}),
        S.PUBLISHING: frozenset({S.PUBLISHED, S.FAILED, S.SCHEDULED}),
        S.PUBLISHED: frozenset(),
        S.FAILED: frozenset({S.SCHEDULED}),
        S.CANCELLED: frozenset(),
    }
)

TERMINAL: frozenset[PostStatus] = frozenset({S.PUBLISHED, S.CANCELLED})
EDITABLE: frozenset[PostStatus] = frozenset({S.DRAFT, S.SCHEDULED})
CANCELLABLE: frozenset[PostStatus] = frozenset({S.DRAFT, S.SCHEDULED})


class InvalidTransitionError(ValueError):
    def __init__(self, current: PostStatus, target: PostStatus) -> None:
        super().__init__(f"transizione non ammessa: {current.value} → {target.value}")
        self.current = current
        self.target = target


def can_transition(current: PostStatus, target: PostStatus) -> bool:
    return target in TRANSITIONS[current]


def ensure_transition(current: PostStatus, target: PostStatus) -> PostStatus:
    """Restituisce `target` se la transizione è ammessa, altrimenti solleva."""
    if not can_transition(current, target):
        raise InvalidTransitionError(current, target)
    return target


def is_editable(status: PostStatus) -> bool:
    return status in EDITABLE


def is_cancellable(status: PostStatus) -> bool:
    return status in CANCELLABLE
