"""Esecuzione di UNA pubblicazione sotto lock, con esito, retry, storico e notifiche.

Esiti:
  - riuscita                 -> published (+ notifica ✅)
  - limite 24h               -> torna scheduled più tardi, non consuma tentativi (⏸)
  - errore transitorio       -> scheduled con backoff, fino a PUBLISH_MAX_ATTEMPTS, poi failed
  - errore permanente        -> failed subito (validazione, permessi, container ERROR, ...)
  - token non valido         -> failed + account `needs_reauth` (⚠️)
  - lock perso               -> nessuna scrittura: il post è in mano a un altro worker
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import httpx
from sqlalchemy import select

from app.auth.crypto import TokenCryptoError
from app.config import Settings
from app.db.models import Post, PublishAttempt
from app.db.session import Database
from app.domain.enums import (
    AccountStatus,
    AttemptOutcome,
    EventKind,
    EventLevel,
    PostStatus,
    PublishStep,
)
from app.domain.state import ensure_transition
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.media.validate import MediaValidationError
from app.meta.errors import MetaError, MetaQuotaError, MetaTokenError
from app.meta.options import tags_from_json
from app.meta.publisher import MediaItem, Publisher, PublishRequest, PublishResult, PublishState
from app.scheduler.lock import LockLostError, acquire, guarded_update
from app.scheduler.retry import backoff_seconds
from app.services.accounts import AccountService
from app.services.engagement import followup_needed
from app.services.events import record_event
from app.services.media import MediaService, validate_for_format
from app.services.notify import Notification, Notifier
from app.services.posts import load_options

log = get_logger("runner")


class Outcome(StrEnum):
    PUBLISHED = "published"
    DEFERRED = "deferred"
    RETRY = "retry"
    FAILED = "failed"


@dataclass(frozen=True)
class RunResult:
    post_id: int
    outcome: Outcome
    message: str = ""


class PermanentError(Exception):
    """Errore locale non recuperabile (account disattivato, token illeggibile...)."""


class PublishRunner:
    def __init__(
        self,
        db: Database,
        publisher: Publisher,
        media: MediaService,
        accounts: AccountService,
        notifier: Notifier,
        http: httpx.AsyncClient,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._publisher = publisher
        self._media = media
        self._accounts = accounts
        self._notifier = notifier
        self._http = http
        self._s = settings
        self._clock = clock

    def _lock_until(self) -> datetime:
        return self._clock() + timedelta(seconds=self._s.lock_ttl_s)

    async def run(self, post_id: int) -> RunResult | None:
        """Prova a prendere il post e pubblicarlo. None se un altro worker l'ha già preso."""
        async with self._db.session() as s:
            token = await acquire(s, post_id, self._clock(), self._s.lock_ttl_s)
        if token is None:
            return None
        try:
            return await self._run_locked(post_id, token)
        except LockLostError:
            log.warning("lock_lost", post_id=post_id)
            return None

    async def _run_locked(self, post_id: int, lock: str) -> RunResult:
        async with self._db.session() as s:
            post = (
                await s.execute(select(Post).options(*load_options()).where(Post.id == post_id))
            ).scalar_one()
            attempt = PublishAttempt(
                post_id=post.id, step=post.publish_step, started_at=self._clock()
            )
            s.add(attempt)
            await s.commit()
            attempt_id = attempt.id
        log.info("publish_start", post_id=post_id, step=post.publish_step.value)

        try:
            req, state = await self._prepare(post)

            async def on_progress(st: PublishState) -> None:
                async with self._db.session() as s2:
                    await guarded_update(
                        s2,
                        post_id,
                        lock,
                        publish_step=st.step,
                        container_id=st.container_id,
                        children_container_ids=list(st.children_ids),
                        publish_sent_at=st.publish_sent_at,
                        ig_media_id=st.media_id,
                        locked_until=self._lock_until(),
                    )
                    await s2.commit()

            async def on_poll() -> None:
                async with self._db.session() as s2:
                    await guarded_update(s2, post_id, lock, locked_until=self._lock_until())
                    await s2.commit()

            result = await self._publisher.publish(req, state, on_progress, on_poll)
        except LockLostError:
            raise
        except MetaQuotaError as exc:
            return await self._deferred(post, lock, attempt_id, exc)
        except MetaTokenError as exc:
            self._publisher.forget(post.account.ig_user_id)
            await self._accounts.mark_needs_reauth(post.account_id, exc.display)
            return await self._failed(post, lock, attempt_id, exc.display, exc)
        except MediaValidationError as exc:
            return await self._failed(post, lock, attempt_id, f"Media non valido: {exc}", None)
        except PermanentError as exc:
            return await self._failed(post, lock, attempt_id, str(exc), None)
        except MetaError as exc:
            if exc.retryable:
                return await self._retry(post, lock, attempt_id, exc.display, exc)
            return await self._failed(post, lock, attempt_id, exc.display, exc)
        except Exception as exc:
            # Bug o problema imprevisto: lo si tratta come transitorio, limitato dai tentativi.
            log.exception("publish_unexpected_error", post_id=post_id)
            return await self._retry(
                post, lock, attempt_id, f"Errore interno: {type(exc).__name__}", None
            )
        return await self._published(post, lock, attempt_id, result)

    async def _prepare(self, post: Post) -> tuple[PublishRequest, PublishState]:
        account = post.account
        if account.status is AccountStatus.DISABLED:
            raise PermanentError(f"L'account {account.name} è disattivato")
        if account.status is AccountStatus.NEEDS_REAUTH:
            raise PermanentError(
                f"L'account {account.name} va ricollegato (Account → Collega). Poi premi Riprova."
            )
        try:
            token = self._accounts.token_of(account)
        except TokenCryptoError as exc:
            raise PermanentError(str(exc)) from None
        assets = [link.media for link in post.media_links]
        resuming = post.container_id is not None or post.publish_step is not PublishStep.NONE
        if not resuming:
            # Validazione completa solo prima di creare il container: senza chiamate a Meta.
            for asset in assets:
                validate_for_format(asset, post.format)
                if self._s.media_url_check:
                    await self._media.check_reachable(self._http, asset)
            if post.cover is not None and self._s.media_url_check:
                await self._media.check_reachable(self._http, post.cover)
        req = PublishRequest(
            post_id=post.id,
            ig_user_id=account.ig_user_id,
            token=token,
            format=post.format,
            media=[
                MediaItem(
                    link.media.kind,
                    self._media.public_url(link.media),
                    user_tags=tuple(tags_from_json(link.user_tags)),
                    alt_text=link.alt_text,
                )
                for link in post.media_links
            ],
            caption=post.caption,
            is_ai_generated=post.is_ai_generated,
            share_to_feed=post.share_to_feed,
            dry_run=post.dry_run or self._s.dry_run,
            collaborators=tuple(post.collaborators or ()),
            cover_url=self._media.public_url(post.cover) if post.cover else None,
            thumb_offset_ms=post.thumb_offset_ms,
            audio_name=post.audio_name,
            trial_strategy=post.trial_strategy,
        )
        state = PublishState(
            step=post.publish_step,
            container_id=post.container_id,
            children_ids=tuple(post.children_container_ids or ()),
            publish_sent_at=post.publish_sent_at,
            media_id=post.ig_media_id,
        )
        return req, state

    # --- esiti --------------------------------------------------------------------------

    async def _finish(
        self,
        post: Post,
        lock: str,
        attempt_id: int,
        *,
        outcome: AttemptOutcome,
        status: PostStatus,
        message: str | None,
        exc: MetaError | None,
        event: str,
        level: EventLevel,
        values: dict[str, Any],
    ) -> None:
        now = self._clock()
        async with self._db.session() as s:
            await guarded_update(
                s,
                post.id,
                lock,
                status=ensure_transition(PostStatus.PUBLISHING, status),
                lock_token=None,
                locked_until=None,
                **values,
            )
            attempt = await s.get(PublishAttempt, attempt_id)
            if attempt is not None:
                attempt.finished_at = now
                attempt.outcome = outcome
                attempt.message = message
                attempt.step = values.get("publish_step", post.publish_step)
                if exc is not None:
                    attempt.meta_error_code = exc.code
                    attempt.meta_error_subcode = exc.subcode
                    attempt.meta_fbtrace_id = exc.fbtrace_id
                    attempt.request_id = exc.request_id
            record_event(
                s,
                EventKind.PUBLISH,
                event,
                level=level,
                account_id=post.account_id,
                post_id=post.id,
                data={
                    "outcome": outcome.value,
                    **({"code": exc.code, "subcode": exc.subcode} if exc else {}),
                },
            )
            await s.commit()

    async def _published(
        self, post: Post, lock: str, attempt_id: int, result: PublishResult
    ) -> RunResult:
        label = "dry-run: simulato" if result.dry_run else "pubblicato"
        if result.reconciled:
            label += " (ritrovato dopo un riavvio)"
        await self._finish(
            post,
            lock,
            attempt_id,
            outcome=AttemptOutcome.OK,
            status=PostStatus.PUBLISHED,
            message="; ".join(result.warnings) or None,
            exc=None,
            event=f"Post {label}",
            level=EventLevel.INFO,
            values={
                "ig_media_id": result.media_id,
                "permalink": result.permalink,
                "published_at": self._clock(),
                "publish_step": PublishStep.DONE,
                "followup_pending": not result.dry_run and followup_needed(post),
                "followup_attempts": 0,
                "followup_error": None,
                "last_error_code": None,
                "last_error_message": None,
                "next_attempt_at": None,
            },
        )
        who = f"@{post.account.username or post.account.name}"
        await self._notifier.send(
            Notification(
                title=f"{'🧪' if result.dry_run else '✅'} {who}: {label}",
                body=_snippet(post.caption) or post.format.value,
                url=result.permalink or f"/posts/{post.id}",
                tag=f"post-{post.id}",
            )
        )
        log.info(
            "publish_ok", post_id=post.id, dry_run=result.dry_run, reconciled=result.reconciled
        )
        return RunResult(post.id, Outcome.PUBLISHED, label)

    async def _deferred(
        self, post: Post, lock: str, attempt_id: int, exc: MetaQuotaError
    ) -> RunResult:
        when = self._clock() + timedelta(seconds=self._s.quota_fallback_defer_s)
        await self._finish(
            post,
            lock,
            attempt_id,
            outcome=AttemptOutcome.DEFERRED_QUOTA,
            status=PostStatus.SCHEDULED,
            message=exc.display,
            exc=exc,
            event=f"Limite 24h raggiunto: rimandato alle {when:%H:%M} UTC",
            level=EventLevel.WARNING,
            values={"next_attempt_at": when},
        )
        await self._notifier.send(
            Notification(
                title=f"⏸ @{post.account.username or post.account.name}: post rimandato",
                body="Limite di pubblicazioni nelle 24 ore raggiunto: riprovo più tardi.",
                url=f"/posts/{post.id}",
                tag=f"post-{post.id}",
            )
        )
        return RunResult(post.id, Outcome.DEFERRED, exc.display)

    async def _retry(
        self, post: Post, lock: str, attempt_id: int, message: str, exc: MetaError | None
    ) -> RunResult:
        attempts = post.attempts + 1
        if attempts >= self._s.publish_max_attempts:
            return await self._failed(
                post,
                lock,
                attempt_id,
                f"{message} (dopo {attempts} tentativi)",
                exc,
                attempts=attempts,
            )
        delay = backoff_seconds(
            attempts,
            base_s=self._s.retry_base_s,
            max_s=self._s.retry_max_s,
            retry_after_s=exc.retry_after_s if exc else None,
        )
        values: dict[str, Any] = {
            "attempts": attempts,
            "next_attempt_at": self._clock() + timedelta(seconds=delay),
            "last_error_code": _error_code(exc),
            "last_error_message": message,
        }
        if exc is not None and exc.recreate_container:
            values.update(
                publish_step=PublishStep.NONE,
                container_id=None,
                children_container_ids=[],
                publish_sent_at=None,
            )
        await self._finish(
            post,
            lock,
            attempt_id,
            outcome=AttemptOutcome.TRANSIENT_ERROR,
            status=PostStatus.SCHEDULED,
            message=message,
            exc=exc,
            event=f"Errore temporaneo, nuovo tentativo tra {int(delay)} s: {message}",
            level=EventLevel.WARNING,
            values=values,
        )
        return RunResult(post.id, Outcome.RETRY, message)

    async def _failed(
        self,
        post: Post,
        lock: str,
        attempt_id: int,
        message: str,
        exc: MetaError | None,
        *,
        attempts: int | None = None,
    ) -> RunResult:
        values: dict[str, Any] = {
            "last_error_code": _error_code(exc),
            "last_error_message": message,
            "next_attempt_at": None,
        }
        if attempts is not None:
            values["attempts"] = attempts
        await self._finish(
            post,
            lock,
            attempt_id,
            outcome=AttemptOutcome.PERMANENT_ERROR,
            status=PostStatus.FAILED,
            message=message,
            exc=exc,
            event=f"Pubblicazione fallita: {message}",
            level=EventLevel.ERROR,
            values=values,
        )
        await self._notifier.send(
            Notification(
                title=f"❌ @{post.account.username or post.account.name}: pubblicazione fallita",
                body=message[:180],
                url=f"/posts/{post.id}",
                tag=f"post-{post.id}",
            )
        )
        log.warning("publish_failed", post_id=post.id, error=message)
        return RunResult(post.id, Outcome.FAILED, message)


def _error_code(exc: MetaError | None) -> str | None:
    if exc is None:
        return None
    parts = [exc.kind]
    if exc.code is not None:
        parts.append(str(exc.code))
    if exc.subcode is not None:
        parts.append(str(exc.subcode))
    return ":".join(parts)


def _snippet(text: str, n: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"
