"""Post: creazione (anche su più account), modifica, annullamento, riprova.

Tutte le transizioni di stato passano da `app.domain.state.ensure_transition`.
La pubblicazione vera la fa solo lo scheduler (dal lock): "Pubblica ora" si limita a mettere
il post in coda adesso e a svegliare lo scheduler.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.base import ExecutableOption

from app.db.models import Account, MediaAsset, Post, PostMedia
from app.db.session import Database
from app.domain.enums import (
    AccountStatus,
    EventKind,
    MediaKind,
    PostFormat,
    PostStatus,
    PublishStep,
)
from app.domain.state import (
    InvalidTransitionError,
    ensure_transition,
    is_cancellable,
    is_editable,
)
from app.domain.timeutil import utcnow
from app.media.validate import MediaValidationError
from app.meta.errors import MetaValidationError
from app.meta.options import (
    COVER_MAX_BYTES,
    ItemOptions,
    PostOptions,
    UserTag,
    check_options,
    tags_allow_position,
)
from app.meta.publisher import CAPTION_MAX, HASHTAGS_MAX, check_structure, count_hashtags
from app.services.events import record_event
from app.services.media import validate_for_format

# Tolleranza per "programma" con un orario appena passato (es. form compilato lentamente).
PAST_TOLERANCE = timedelta(minutes=2)


class PostError(ValueError):
    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class PostNotFoundError(PostError):
    """Post inesistente: le route la mappano su 404 senza fare string matching."""


class Mode(StrEnum):
    DRAFT = "draft"
    SCHEDULE = "schedule"
    NOW = "now"


@dataclass
class PostInput:
    account_ids: Sequence[int]
    format: PostFormat
    media_ids: Sequence[int]
    caption: str = ""
    scheduled_at: datetime | None = None
    mode: Mode = Mode.SCHEDULE
    dry_run: bool = False
    is_ai_generated: bool = False
    share_to_feed: bool = True
    # opzioni Instagram; `item_tags`/`alt_texts` sono allineati a `media_ids`
    item_tags: Sequence[Sequence[UserTag]] = ()
    alt_texts: Sequence[str] = ()
    collaborators: Sequence[str] = ()
    first_comment: str = ""
    comments_disabled: bool = False
    cover_media_id: int | None = None
    thumb_offset_ms: int | None = None
    audio_name: str = ""
    trial_strategy: str | None = None
    warnings: list[str] = field(default_factory=list)

    def tags_for(self, i: int) -> Sequence[UserTag]:
        return self.item_tags[i] if i < len(self.item_tags) else ()

    def alt_for(self, i: int) -> str:
        return self.alt_texts[i].strip() if i < len(self.alt_texts) else ""

    def options(self) -> PostOptions:
        return PostOptions(
            collaborators=tuple(self.collaborators),
            first_comment=self.first_comment.strip(),
            comments_disabled=self.comments_disabled,
            has_cover=self.cover_media_id is not None,
            thumb_offset_ms=self.thumb_offset_ms,
            audio_name=self.audio_name.strip(),
            trial_strategy=self.trial_strategy,
        )


def load_options() -> list[ExecutableOption]:
    return [
        selectinload(Post.account),
        selectinload(Post.media_links).selectinload(PostMedia.media),
        selectinload(Post.cover),
    ]


def _media_links(data: PostInput, assets: Sequence[MediaAsset]) -> list[PostMedia]:
    links: list[PostMedia] = []
    for i, a in enumerate(assets):
        with_pos = tags_allow_position(data.format, a.kind)
        links.append(
            PostMedia(
                media_asset_id=a.id,
                position=i,
                user_tags=[t.as_param(with_pos) for t in data.tags_for(i)],
                alt_text=data.alt_for(i) if a.kind is MediaKind.IMAGE else "",
            )
        )
    return links


def _apply_options(post: Post, data: PostInput) -> None:
    opts = data.options()
    reel = data.format is PostFormat.REEL
    post.collaborators = list(opts.collaborators)
    post.first_comment = opts.first_comment
    post.comments_disabled = opts.comments_disabled
    post.cover_media_id = data.cover_media_id if reel else None
    post.thumb_offset_ms = opts.thumb_offset_ms if reel else None
    post.audio_name = opts.audio_name if reel else ""
    post.trial_strategy = opts.trial_strategy if reel else None


class PostService:
    def __init__(
        self,
        db: Database,
        *,
        default_dry_run: bool = False,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._default_dry_run = default_dry_run
        self._clock = clock

    # --- validazione ------------------------------------------------------------------

    async def validate(
        self, s: AsyncSession, data: PostInput
    ) -> tuple[list[Account], list[MediaAsset], list[str]]:
        problems: list[str] = []
        warnings: list[str] = []
        if not data.account_ids:
            problems.append("Scegli almeno un account")
        accounts: list[Account] = []
        for aid in dict.fromkeys(data.account_ids):
            acc = await s.get(Account, aid)
            if acc is None:
                problems.append(f"Account {aid} inesistente")
            elif acc.status is AccountStatus.DISABLED:
                problems.append(f"L'account {acc.name} è disattivato")
            else:
                if acc.status is AccountStatus.NEEDS_REAUTH:
                    warnings.append(
                        f"L'account {acc.name} va ricollegato prima della pubblicazione"
                    )
                accounts.append(acc)
        assets: list[MediaAsset] = []
        for mid in data.media_ids:
            asset = await s.get(MediaAsset, mid)
            if asset is None or asset.deleted_at is not None:
                problems.append(f"Media {mid} non trovato")
            else:
                assets.append(asset)
        if not data.media_ids:
            problems.append("Carica almeno un file")
        if len(set(data.media_ids)) != len(data.media_ids):
            problems.append("Lo stesso file è presente due volte")
        if assets and len(assets) == len(data.media_ids):
            try:
                check_structure(data.format, [a.kind for a in assets], data.caption)
            except MetaValidationError as exc:
                problems.append(str(exc))
            for i, asset in enumerate(assets, 1):
                try:
                    warnings += validate_for_format(asset, data.format)
                except MediaValidationError as exc:
                    prefix = f"Elemento {i}: " if len(assets) > 1 else ""
                    problems += [prefix + p for p in exc.problems]
            problems += check_options(
                data.format,
                [
                    ItemOptions(a.kind, tuple(data.tags_for(i)), data.alt_for(i))
                    for i, a in enumerate(assets)
                ],
                data.options(),
                video_duration_s=assets[0].duration_s if len(assets) == 1 else None,
            )
        if data.cover_media_id is not None:
            cover = await s.get(MediaAsset, data.cover_media_id)
            if cover is None or cover.deleted_at is not None:
                problems.append("Copertina non trovata: ricaricala")
            elif cover.kind is not MediaKind.IMAGE or cover.mime != "image/jpeg":
                problems.append("La copertina deve essere una foto (JPEG)")
            elif cover.size_bytes > COVER_MAX_BYTES:
                problems.append("La copertina supera 8 MB")
        elif data.caption:
            # Controllo diretto: check_structure con lista media vuota solleverebbe sempre
            # per "servono i media", quindi il ramo caption resterebbe morto.
            if len(data.caption) > CAPTION_MAX:
                problems.append(
                    f"Didascalia troppo lunga: {len(data.caption)} caratteri (max {CAPTION_MAX})"
                )
            n_tags = count_hashtags(data.caption)
            if n_tags > HASHTAGS_MAX:
                problems.append(f"Troppi hashtag: {n_tags} (max {HASHTAGS_MAX})")
        if data.mode is Mode.SCHEDULE:
            if data.scheduled_at is None:
                problems.append("Indica data e ora di pubblicazione")
            elif data.scheduled_at < self._clock() - PAST_TOLERANCE:
                problems.append("La data di pubblicazione è nel passato")
        if problems:
            raise PostError(problems)
        return accounts, assets, warnings

    # --- creazione / modifica -----------------------------------------------------------

    async def create(self, data: PostInput) -> list[Post]:
        return await self.create_many([data])

    async def create_many(self, items: Sequence[PostInput]) -> list[Post]:
        """Crea i post di più richieste in UNA transazione: o tutti o nessuno."""
        async with self._db.session() as s:
            posts: list[Post] = []
            for data in items:
                accounts, assets, warnings = await self.validate(s, data)
                data.warnings = warnings
                status, when = self._status_and_time(data)
                batch = str(uuid.uuid4())
                for acc in accounts:
                    post = Post(
                        batch_id=batch,
                        account_id=acc.id,
                        format=data.format,
                        caption=data.caption,
                        is_ai_generated=data.is_ai_generated,
                        share_to_feed=data.share_to_feed,
                        scheduled_at=when,
                        status=status,
                        dry_run=data.dry_run or self._default_dry_run,
                    )
                    _apply_options(post, data)
                    post.media_links = _media_links(data, assets)
                    s.add(post)
                    posts.append(post)
            await s.flush()
            for post in posts:
                record_event(
                    s,
                    EventKind.PUBLISH,
                    f"Post creato ({post.format.value}, {post.status.value})",
                    account_id=post.account_id,
                    post_id=post.id,
                )
            await s.commit()
            return posts

    def _status_and_time(self, data: PostInput) -> tuple[PostStatus, datetime | None]:
        if data.mode is Mode.DRAFT:
            return PostStatus.DRAFT, data.scheduled_at
        if data.mode is Mode.NOW:
            return PostStatus.SCHEDULED, self._clock()
        return PostStatus.SCHEDULED, data.scheduled_at

    async def update(self, post_id: int, data: PostInput) -> Post:
        """Modifica un post in `draft` o `scheduled` (l'account non si cambia)."""
        async with self._db.session() as s:
            post = await self._get_for_update(s, post_id)
            if not is_editable(post.status):
                raise PostError([f"Un post in stato {post.status.value} non è modificabile"])
            data.account_ids = [post.account_id]
            _, assets, warnings = await self.validate(s, data)
            data.warnings = warnings
            status, when = self._status_and_time(data)
            if status is not post.status:
                post.status = ensure_transition(post.status, status)
            post.format = data.format
            post.caption = data.caption
            post.scheduled_at = when
            post.is_ai_generated = data.is_ai_generated
            post.share_to_feed = data.share_to_feed
            post.dry_run = data.dry_run or self._default_dry_run
            post.next_attempt_at = None
            _apply_options(post, data)
            post.media_links.clear()
            await s.flush()
            post.media_links.extend(_media_links(data, assets))
            record_event(
                s, EventKind.PUBLISH, "Post modificato", account_id=post.account_id, post_id=post.id
            )
            await s.commit()
            return post

    async def cancel(self, post_id: int) -> Post:
        async with self._db.session() as s:
            post = await self._get_for_update(s, post_id)
            if not is_cancellable(post.status):
                raise PostError([f"Un post in stato {post.status.value} non si può annullare"])
            post.status = ensure_transition(post.status, PostStatus.CANCELLED)
            record_event(
                s, EventKind.PUBLISH, "Post annullato", account_id=post.account_id, post_id=post.id
            )
            await s.commit()
            return post

    async def retry(self, post_id: int, when: datetime | None = None) -> Post:
        """Riprova manuale di un post fallito: si riparte da zero (container compreso)."""
        async with self._db.session() as s:
            post = await self._get_for_update(s, post_id)
            try:
                post.status = ensure_transition(post.status, PostStatus.SCHEDULED)
            except InvalidTransitionError as exc:
                raise PostError([str(exc)]) from exc
            post.scheduled_at = when or self._clock()
            post.attempts = 0
            post.next_attempt_at = None
            post.last_error_code = None
            post.last_error_message = None
            reset_publish_state(post)
            record_event(
                s,
                EventKind.PUBLISH,
                "Nuovo tentativo richiesto",
                account_id=post.account_id,
                post_id=post.id,
            )
            await s.commit()
            return post

    async def publish_now(self, post_id: int) -> Post:
        async with self._db.session() as s:
            post = await self._get_for_update(s, post_id)
            if post.status is PostStatus.DRAFT:
                post.status = ensure_transition(post.status, PostStatus.SCHEDULED)
            elif post.status is not PostStatus.SCHEDULED:
                raise PostError([f"Un post in stato {post.status.value} non si può pubblicare ora"])
            post.scheduled_at = self._clock()
            post.next_attempt_at = None
            await s.commit()
            return post

    async def get(self, post_id: int) -> Post | None:
        async with self._db.session() as s:
            return (
                await s.execute(select(Post).options(*load_options()).where(Post.id == post_id))
            ).scalar_one_or_none()

    async def _get_for_update(self, s: AsyncSession, post_id: int) -> Post:
        post = (
            await s.execute(select(Post).options(*load_options()).where(Post.id == post_id))
        ).scalar_one_or_none()
        if post is None:
            raise PostNotFoundError([f"Post {post_id} inesistente"])
        return post


def reset_publish_state(post: Post) -> None:
    post.publish_step = PublishStep.NONE
    post.container_id = None
    post.children_container_ids = []
    post.publish_sent_at = None
    post.lock_token = None
    post.locked_until = None
