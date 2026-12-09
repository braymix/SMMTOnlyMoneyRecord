"""Dopo la pubblicazione: primo commento, commenti disattivati, statistiche.

Nessuna di queste azioni rende `failed` un post già uscito su Instagram: gli errori finiscono
in `followup_error` / `insights_error`, nel registro eventi e (se servono azioni) in notifica.
Un permesso mancante NON mette l'account "da ricollegare": la pubblicazione funziona lo stesso.

Il primo commento si crea al più una volta: l'id viene salvato subito; se il processo cade
proprio tra la risposta di Meta e il salvataggio, al giro dopo potrebbe ripetersi (caso raro,
accettato: un commento in più si cancella dall'app, un post doppio no).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.auth.crypto import TokenCryptoError
from app.db.models import Post
from app.db.session import Database
from app.domain.enums import EventKind, EventLevel, PostFormat, PostStatus
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.meta.client import InstagramClient
from app.meta.errors import MetaError, MetaPermissionError
from app.services.accounts import AccountService
from app.services.events import record_event
from app.services.notify import Notification, Notifier

log = get_logger("engagement")

FOLLOWUP_MAX_ATTEMPTS = 5
INSIGHTS_FIRST_AFTER = timedelta(hours=1)
INSIGHTS_FRESH_WINDOW = timedelta(hours=48)  # nelle prime 48 h si aggiorna più spesso
INSIGHTS_FRESH_EVERY = timedelta(hours=3)
INSIGHTS_EVERY = timedelta(hours=24)
INSIGHTS_MAX_AGE = timedelta(days=30)
STORY_LIFETIME = timedelta(hours=24)
INSIGHTS_PER_TICK = 3

_FEED = ("reach", "views", "likes", "comments", "saved", "shares", "total_interactions")
METRICS: dict[PostFormat, tuple[str, ...]] = {
    PostFormat.PHOTO: (*_FEED, "profile_visits", "follows"),
    PostFormat.CAROUSEL: (*_FEED, "profile_visits", "follows"),
    PostFormat.REEL: (*_FEED, "ig_reels_avg_watch_time"),
    PostFormat.STORY: ("reach", "views", "replies", "shares", "total_interactions", "follows"),
}

PERMISSION_HINT = (
    "Permesso non concesso: ricollega l'account (Account → Collega) e accetta anche "
    "«{what}». Nell'app Meta il permesso deve essere attivo."
)


@dataclass(frozen=True)
class FollowupOutcome:
    done: bool
    error: str | None = None


def followup_needed(post: Post) -> bool:
    return (
        not post.dry_run
        and post.format is not PostFormat.STORY
        and (bool(post.first_comment) or post.comments_disabled)
    )


def insights_due(post: Post, now: datetime) -> bool:
    if post.dry_run or not post.ig_media_id or post.published_at is None:
        return False
    if post.status is not PostStatus.PUBLISHED:
        return False
    age = now - post.published_at
    if age < INSIGHTS_FIRST_AFTER or age > INSIGHTS_MAX_AGE:
        return False
    if post.format is PostFormat.STORY and age > STORY_LIFETIME:
        return False
    if post.insights_at is None:
        return True
    every = INSIGHTS_FRESH_EVERY if age < INSIGHTS_FRESH_WINDOW else INSIGHTS_EVERY
    return now - post.insights_at >= every


class EngagementService:
    def __init__(
        self,
        db: Database,
        client: InstagramClient,
        accounts: AccountService,
        notifier: Notifier,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._client = client
        self._accounts = accounts
        self._notifier = notifier
        self._clock = clock

    async def run_due(self) -> None:
        """Chiamato a ogni giro dello scheduler."""
        now = self._clock()
        async with self._db.session() as s:
            pending = (
                await s.execute(
                    select(Post.id, Post.followup_attempts, Post.updated_at).where(
                        Post.followup_pending.is_(True),
                        Post.followup_attempts < FOLLOWUP_MAX_ATTEMPTS,
                    )
                )
            ).all()
            recent = (
                (
                    await s.execute(
                        select(Post).where(
                            Post.status == PostStatus.PUBLISHED,
                            Post.dry_run.is_(False),
                            Post.ig_media_id.is_not(None),
                            Post.published_at > now - INSIGHTS_MAX_AGE,
                        )
                    )
                )
                .scalars()
                .all()
            )
        for post_id, attempts, updated_at in pending:
            # backoff: subito, poi 2, 4, 8, 16 minuti
            if (
                not attempts
                or updated_at is None
                or now - updated_at >= timedelta(minutes=2**attempts)
            ):
                await self.run_followup(post_id)
        due = sorted(
            (p for p in recent if insights_due(p, now)),
            key=lambda p: p.insights_at or datetime.min.replace(tzinfo=now.tzinfo),
        )
        for post in due[:INSIGHTS_PER_TICK]:
            try:
                await self.refresh_insights(post.id)
            except Exception:
                # Imprevisto: si segna comunque l'orario, così non si riprova a ogni giro.
                log.exception("insights_unexpected_error", post_id=post.id)
                await self._save(post.id, insights_at=now, insights_error="Errore interno")

    # --- primo commento / commenti disattivati ---------------------------------------

    async def run_followup(self, post_id: int) -> FollowupOutcome:
        post = await self._load(post_id)
        if post is None or not post.followup_pending or not post.ig_media_id:
            return FollowupOutcome(done=True)
        try:
            token = self._accounts.token_of(post.account)
        except TokenCryptoError as exc:
            return await self._followup_failed(post, str(exc), final=True)
        try:
            if post.first_comment and not post.first_comment_id:
                comment_id = await self._client.create_comment(
                    post.ig_media_id, token, post.first_comment
                )
                await self._save(post.id, first_comment_id=comment_id)
                post.first_comment_id = comment_id
            if post.comments_disabled:
                await self._client.set_comments_enabled(post.ig_media_id, token, enabled=False)
        except MetaPermissionError:
            msg = PERMISSION_HINT.format(what="gestione dei commenti")
            return await self._followup_failed(post, msg, final=True)
        except MetaError as exc:
            final = not exc.retryable or post.followup_attempts + 1 >= FOLLOWUP_MAX_ATTEMPTS
            return await self._followup_failed(post, exc.display, final=final)
        except Exception as exc:
            log.exception("followup_unexpected_error", post_id=post.id)
            final = post.followup_attempts + 1 >= FOLLOWUP_MAX_ATTEMPTS
            msg = f"Errore interno: {type(exc).__name__}"
            return await self._followup_failed(post, msg, final=final)
        done = [
            *(["primo commento pubblicato"] if post.first_comment else []),
            *(["commenti disattivati"] if post.comments_disabled else []),
        ]
        async with self._db.session() as s:
            row = await s.get(Post, post.id)
            if row is not None:
                row.followup_pending = False
                row.followup_error = None
                record_event(
                    s,
                    EventKind.PUBLISH,
                    "Dopo la pubblicazione: " + ", ".join(done),
                    account_id=post.account_id,
                    post_id=post.id,
                )
                await s.commit()
        log.info("followup_ok", post_id=post.id)
        return FollowupOutcome(done=True)

    async def _followup_failed(self, post: Post, message: str, *, final: bool) -> FollowupOutcome:
        async with self._db.session() as s:
            row = await s.get(Post, post.id)
            if row is not None:
                row.followup_attempts += 1
                row.followup_error = message
                if final:
                    row.followup_pending = False
                record_event(
                    s,
                    EventKind.PUBLISH,
                    f"Azione dopo la pubblicazione non riuscita: {message}",
                    level=EventLevel.WARNING if not final else EventLevel.ERROR,
                    account_id=post.account_id,
                    post_id=post.id,
                )
                await s.commit()
        log.warning("followup_failed", post_id=post.id, final=final)
        if final:
            who = f"@{post.account.username or post.account.name}"
            await self._notifier.send(
                Notification(
                    title=f"⚠️ {who}: post pubblicato, ma…",
                    body=message,
                    url=f"/posts/{post.id}",
                    tag=f"post-{post.id}-followup",
                )
            )
        return FollowupOutcome(done=final, error=message)

    # --- statistiche --------------------------------------------------------------------

    async def refresh_insights(self, post_id: int) -> dict[str, Any]:
        post = await self._load(post_id)
        if post is None or not post.ig_media_id or post.dry_run:
            return {}
        now = self._clock()
        try:
            token = self._accounts.token_of(post.account)
        except TokenCryptoError as exc:
            await self._save(post.id, insights_at=now, insights_error=str(exc))
            return dict(post.insights or {})
        data: dict[str, Any] = {}
        error: str | None = None
        try:
            data.update(await self._client.get_media_counts(post.ig_media_id, token))
        except MetaError as exc:
            error = exc.display
        metrics = METRICS.get(post.format, ())
        try:
            data.update(await self._client.get_media_insights(post.ig_media_id, token, metrics))
        except MetaPermissionError:
            error = PERMISSION_HINT.format(what="statistiche")
        except MetaError:
            # Una metrica non disponibile per questo media fa fallire tutta la richiesta:
            # si riprova una metrica alla volta e si tiene quello che c'è.
            for metric in metrics:
                try:
                    data.update(
                        await self._client.get_media_insights(post.ig_media_id, token, (metric,))
                    )
                except MetaPermissionError:
                    error = PERMISSION_HINT.format(what="statistiche")
                    break
                except MetaError as exc:
                    log.info("insight_metric_unavailable", post_id=post.id, metric=metric)
                    error = error or (None if data else exc.display)
        # like_count manca se il proprietario nasconde i like: si usa la metrica "likes".
        for count, metric in (("like_count", "likes"), ("comments_count", "comments")):
            if count not in data and metric in data:
                data[count] = data[metric]
        merged = {**(post.insights or {}), **data}
        await self._save(post.id, insights=merged, insights_at=now, insights_error=error)
        log.info("insights_refreshed", post_id=post.id, metrics=len(data))
        return merged

    # --- utilità ------------------------------------------------------------------------

    async def _load(self, post_id: int) -> Post | None:
        async with self._db.session() as s:
            return (
                await s.execute(
                    select(Post).options(selectinload(Post.account)).where(Post.id == post_id)
                )
            ).scalar_one_or_none()

    async def _save(self, post_id: int, **values: Any) -> None:
        async with self._db.session() as s:
            row = await s.get(Post, post_id)
            if row is not None:
                for k, v in values.items():
                    setattr(row, k, v)
                await s.commit()
