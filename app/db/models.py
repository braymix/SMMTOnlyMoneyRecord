"""Modelli SQLAlchemy 2.x. Tutti gli orari in UTC (UTCDateTime). Portabili su Postgres."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.db.types import StrEnumType, UTCDateTime
from app.domain.enums import (
    AccountStatus,
    AccountType,
    AttemptOutcome,
    EventKind,
    EventLevel,
    MediaKind,
    PostFormat,
    PostStatus,
    PublishStep,
)
from app.domain.timeutil import utcnow

# Nomi dei vincoli espliciti: Alembic li genera uguali su SQLite e Postgres.
NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map = {  # noqa: RUF012
        datetime: UTCDateTime(),
        dict[str, Any]: JSON(),
        list[Any]: JSON(),
    }


def _uuid() -> str:
    return str(uuid.uuid4())


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    ig_user_id: Mapped[str] = mapped_column(String(64), unique=True)
    username: Mapped[str] = mapped_column(String(100), default="")
    account_type: Mapped[AccountType] = mapped_column(
        StrEnumType(AccountType), default=AccountType.UNKNOWN
    )
    # Token cifrato con Fernet: MAI in chiaro.
    token_encrypted: Mapped[str] = mapped_column(Text)
    token_last4: Mapped[str] = mapped_column(String(4), default="")
    token_expires_at: Mapped[datetime | None]
    token_refreshed_at: Mapped[datetime | None]
    scopes: Mapped[list[Any]] = mapped_column(JSON, default=list)
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Rome")
    status: Mapped[AccountStatus] = mapped_column(
        StrEnumType(AccountStatus), default=AccountStatus.ACTIVE
    )
    status_reason: Mapped[str] = mapped_column(Text, default="")
    last_checked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    posts: Mapped[list[Post]] = relationship(back_populates="account")

    def __repr__(self) -> str:  # niente token, neanche cifrato
        return f"Account(id={self.id}, name={self.name!r}, ig_user_id={self.ig_user_id!r})"


class MediaAsset(Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        # Un file identico (stesso store + sha256) deve avere UNA sola asset ATTIVA: indice
        # parcial (deleted_at IS NULL) così gli asset soft-deleted non bloccano il vincolo e
        # il dedup runtime (che ignora i deleted) resta coerente. Rende atomico il dedup
        # anche con upload simultanei (vedi MediaService._save).
        Index(
            "uq_media_store_sha256",
            "store",
            "sha256",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[MediaKind] = mapped_column(StrEnumType(MediaKind))
    store: Mapped[str] = mapped_column(String(16), default="local")
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    original_filename: Mapped[str] = mapped_column(String(255), default="")
    mime: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration_s: Mapped[float | None]
    codec: Mapped[str | None] = mapped_column(String(50))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    # Esito della validazione (avvisi, conversione applicata, ecc.).
    validation: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    deleted_at: Mapped[datetime | None]


class Post(Base):
    """Un post = un account. Selezione multipla -> più righe con lo stesso batch_id."""

    __tablename__ = "posts"
    __table_args__ = (
        Index("ix_posts_due", "status", "scheduled_at"),
        Index("ix_posts_account_status", "account_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), default=_uuid, index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="RESTRICT"))
    format: Mapped[PostFormat] = mapped_column(StrEnumType(PostFormat))
    caption: Mapped[str] = mapped_column(Text, default="")
    is_ai_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    share_to_feed: Mapped[bool] = mapped_column(Boolean, default=True)
    scheduled_at: Mapped[datetime | None]
    status: Mapped[PostStatus] = mapped_column(StrEnumType(PostStatus), default=PostStatus.DRAFT)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)

    # opzioni Instagram (vedi app/meta/publisher.py per quali formati le accettano)
    collaborators: Mapped[list[Any]] = mapped_column(JSON, default=list)  # max 3 username
    first_comment: Mapped[str] = mapped_column(Text, default="")
    comments_disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    cover_media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_assets.id", ondelete="SET NULL")
    )
    thumb_offset_ms: Mapped[int | None]
    audio_name: Mapped[str] = mapped_column(String(200), default="")
    trial_strategy: Mapped[str | None] = mapped_column(String(32))  # MANUAL | SS_PERFORMANCE

    # retry
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None]
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_error_message: Mapped[str | None] = mapped_column(Text)

    # lock di pubblicazione
    lock_token: Mapped[str | None] = mapped_column(String(36))
    locked_until: Mapped[datetime | None]

    # avanzamento, per riprendere dopo un riavvio
    publish_step: Mapped[PublishStep] = mapped_column(
        StrEnumType(PublishStep), default=PublishStep.NONE
    )
    container_id: Mapped[str | None] = mapped_column(String(64))
    children_container_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    publish_sent_at: Mapped[datetime | None]

    # risultato
    ig_media_id: Mapped[str | None] = mapped_column(String(64))
    permalink: Mapped[str | None] = mapped_column(String(500))
    published_at: Mapped[datetime | None]

    # azioni dopo la pubblicazione (primo commento, commenti disattivati): non fanno fallire
    # un post già uscito; se restano da fare le riprende lo scheduler.
    followup_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    followup_attempts: Mapped[int] = mapped_column(Integer, default=0)
    first_comment_id: Mapped[str | None] = mapped_column(String(64))
    followup_error: Mapped[str | None] = mapped_column(Text)

    # statistiche (insights), ultimo aggiornamento
    insights: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    insights_at: Mapped[datetime | None]
    insights_error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    account: Mapped[Account] = relationship(back_populates="posts")
    cover: Mapped[MediaAsset | None] = relationship(foreign_keys=[cover_media_id], lazy="joined")
    media_links: Mapped[list[PostMedia]] = relationship(
        back_populates="post", order_by="PostMedia.position", cascade="all, delete-orphan"
    )
    attempts_log: Mapped[list[PublishAttempt]] = relationship(
        back_populates="post", order_by="PublishAttempt.id", cascade="all, delete-orphan"
    )


class PostMedia(Base):
    __tablename__ = "post_media"
    __table_args__ = (UniqueConstraint("post_id", "position", name="uq_post_media_position"),)

    post_id: Mapped[int] = mapped_column(
        ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True
    )
    media_asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_assets.id", ondelete="RESTRICT"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    # [{"username": "...", "x": 0.5, "y": 0.4}]; x/y solo per immagini (facoltativi nelle storie)
    user_tags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    alt_text: Mapped[str] = mapped_column(Text, default="")

    post: Mapped[Post] = relationship(back_populates="media_links")
    media: Mapped[MediaAsset] = relationship(lazy="joined")


class PublishAttempt(Base):
    __tablename__ = "publish_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]
    outcome: Mapped[AttemptOutcome | None] = mapped_column(StrEnumType(AttemptOutcome))
    step: Mapped[PublishStep] = mapped_column(StrEnumType(PublishStep), default=PublishStep.NONE)
    meta_error_code: Mapped[int | None]
    meta_error_subcode: Mapped[int | None]
    meta_fbtrace_id: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str | None] = mapped_column(String(36))
    message: Mapped[str | None] = mapped_column(Text)

    post: Mapped[Post] = relationship(back_populates="attempts_log")


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_ts", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(default=utcnow)
    level: Mapped[EventLevel] = mapped_column(StrEnumType(EventLevel), default=EventLevel.INFO)
    kind: Mapped[EventKind] = mapped_column(StrEnumType(EventKind))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), index=True
    )
    post_id: Mapped[int | None] = mapped_column(
        ForeignKey("posts.id", ondelete="SET NULL"), index=True
    )
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(1000), unique=True)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_success_at: Mapped[datetime | None]
    failures: Mapped[int] = mapped_column(Integer, default=0)


class SchedulerState(Base):
    """Riga singola (id=1): heartbeat dello scheduler per dashboard e /health."""

    __tablename__ = "scheduler_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(36), default="")
    last_tick_at: Mapped[datetime | None]
    last_tick_duration_ms: Mapped[int | None]
    last_token_refresh_at: Mapped[datetime | None]
    last_media_purge_at: Mapped[datetime | None]
