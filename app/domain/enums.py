"""Enumerazioni di dominio. Salvate nel DB come stringhe (portabili SQLite/Postgres)."""

from __future__ import annotations

from enum import StrEnum


class PostStatus(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PostFormat(StrEnum):
    PHOTO = "photo"
    CAROUSEL = "carousel"
    REEL = "reel"
    STORY = "story"


class PublishStep(StrEnum):
    """Avanzamento della pubblicazione, salvato prima di ogni passo per riprendere dopo un crash."""

    NONE = "none"
    VALIDATED = "validated"
    CHILDREN_CREATED = "children_created"
    CONTAINER_CREATED = "container_created"
    CONTAINER_READY = "container_ready"
    PUBLISH_SENT = "publish_sent"
    DONE = "done"


class AccountStatus(StrEnum):
    ACTIVE = "active"
    NEEDS_REAUTH = "needs_reauth"
    DISABLED = "disabled"


class AccountType(StrEnum):
    BUSINESS = "BUSINESS"
    CREATOR = "CREATOR"
    MEDIA_CREATOR = "MEDIA_CREATOR"
    UNKNOWN = "UNKNOWN"


class MediaKind(StrEnum):
    IMAGE = "image"
    VIDEO = "video"


class AttemptOutcome(StrEnum):
    OK = "ok"
    TRANSIENT_ERROR = "transient_error"
    PERMANENT_ERROR = "permanent_error"
    DEFERRED_QUOTA = "deferred_quota"


class EventKind(StrEnum):
    SCHEDULER = "scheduler"
    PUBLISH = "publish"
    TOKEN = "token"  # noqa: S105 - è un tipo di evento, non un secret
    QUOTA = "quota"
    AUTH = "auth"
    MEDIA = "media"
    IMPORT = "import"


class EventLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
