"""Flusso di pubblicazione: verifica account → limite 24h → container → polling → publish.

Il publisher NON tocca il database: riceve lo stato salvato (`PublishState`) e notifica ogni
avanzamento con `on_progress`, che lo scheduler salva PRIMA che il passo successivo parta.
Così, dopo un riavvio, si riprende dal punto giusto senza pubblicare due volte.

Ripresa (vedi `_resume`):
  - publish già inviato  -> prima si cerca il media tra i recenti (riconciliazione);
                            solo se il container è ancora FINISHED e non c'è traccia, si ripubblica;
  - container esistente  -> FINISHED: si pubblica; IN_PROGRESS: si attende;
                            EXPIRED: si ricrea; ERROR: errore; PUBLISHED: riconciliazione.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from app.auth.crypto import SecretToken
from app.domain.enums import MediaKind, PostFormat, PublishStep
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.meta.client import ContainerStatus, InstagramClient, MediaInfo
from app.meta.errors import (
    MetaContainerError,
    MetaContainerExpiredError,
    MetaContainerTimeoutError,
    MetaError,
    MetaPermissionError,
    MetaQuotaError,
    MetaReconcileError,
    MetaValidationError,
)
from app.meta.options import ItemOptions, PostOptions, UserTag, check_options, item_params

log = get_logger("publisher")

CAROUSEL_MIN = 2
CAROUSEL_MAX = 10
CAPTION_MAX = 2200
HASHTAGS_MAX = 30


@dataclass(frozen=True, slots=True)
class MediaItem:
    kind: MediaKind
    url: str
    user_tags: tuple[UserTag, ...] = ()
    alt_text: str = ""


@dataclass(frozen=True)
class PublishRequest:
    post_id: int
    ig_user_id: str
    token: SecretToken
    format: PostFormat
    media: Sequence[MediaItem]
    caption: str = ""
    is_ai_generated: bool = False
    share_to_feed: bool = True
    dry_run: bool = False
    collaborators: tuple[str, ...] = ()
    cover_url: str | None = None
    thumb_offset_ms: int | None = None
    audio_name: str = ""
    trial_strategy: str | None = None


@dataclass(frozen=True)
class PublishState:
    step: PublishStep = PublishStep.NONE
    container_id: str | None = None
    children_ids: tuple[str, ...] = ()
    publish_sent_at: datetime | None = None
    media_id: str | None = None


@dataclass(frozen=True)
class PublishResult:
    media_id: str
    permalink: str | None
    dry_run: bool = False
    reconciled: bool = False
    warnings: tuple[str, ...] = field(default=())


ProgressCallback = Callable[[PublishState], Awaitable[None]]
PollCallback = Callable[[], Awaitable[None]]
Sleep = Callable[[float], Awaitable[None]]


async def _noop_progress(_state: PublishState) -> None:
    return None


async def _noop_poll() -> None:
    return None


def check_structure(fmt: PostFormat, kinds: Sequence[MediaKind], caption: str) -> None:
    """Controlli strutturali (senza rete). Errori -> MetaValidationError (nessun retry)."""
    n = len(kinds)
    if fmt is PostFormat.CAROUSEL:
        if not CAROUSEL_MIN <= n <= CAROUSEL_MAX:
            raise MetaValidationError(
                f"Un carousel deve avere da {CAROUSEL_MIN} a {CAROUSEL_MAX} elementi (ne ha {n})"
            )
    elif n != 1:
        raise MetaValidationError(f"Il formato {fmt.value} richiede un solo media")
    if fmt is PostFormat.PHOTO and kinds[0] is not MediaKind.IMAGE:
        raise MetaValidationError("Un post foto richiede un'immagine")
    if fmt is PostFormat.REEL and kinds[0] is not MediaKind.VIDEO:
        raise MetaValidationError("Un Reel richiede un video")
    if len(caption) > CAPTION_MAX:
        raise MetaValidationError(f"Didascalia troppo lunga ({len(caption)}/{CAPTION_MAX})")
    if count_hashtags(caption) > HASHTAGS_MAX:
        raise MetaValidationError(f"Troppi hashtag (max {HASHTAGS_MAX})")


def check_request(req: PublishRequest) -> None:
    check_structure(req.format, [m.kind for m in req.media], req.caption)
    problems = check_options(
        req.format,
        [ItemOptions(m.kind, m.user_tags, m.alt_text) for m in req.media],
        PostOptions(
            collaborators=req.collaborators,
            has_cover=req.cover_url is not None,
            thumb_offset_ms=req.thumb_offset_ms,
            audio_name=req.audio_name,
            trial_strategy=req.trial_strategy,
        ),
    )
    if problems:
        raise MetaValidationError("; ".join(problems))


def count_hashtags(caption: str) -> int:
    return sum(1 for word in caption.split() if word.startswith("#") and len(word) > 1)


class Publisher:
    def __init__(
        self,
        client: InstagramClient,
        *,
        poll_intervals_s: Sequence[float] = (2, 3, 5, 10, 20, 30, 60),
        container_timeout_s: float = 600,
        verify_cache_s: float = 600,
        sleep: Sleep = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._poll = tuple(poll_intervals_s) or (5.0,)
        self._timeout = container_timeout_s
        self._verify_cache_s = verify_cache_s
        self._verified: dict[str, float] = {}
        self._sleep = sleep
        self._clock = clock

    # --- verifiche -------------------------------------------------------------

    async def verify_account(self, ig_user_id: str, token: SecretToken) -> None:
        """Il token è valido e appartiene all'account giusto. Cache di 10 minuti."""
        cached = self._verified.get(ig_user_id)
        if cached is not None and self._clock() - cached < self._verify_cache_s:
            return
        # Con ig_user_id leggiamo /{ig-user-id}: su graph.facebook.com (accesso
        # unificato) /me restituirebbe l'utente Facebook, non l'account Instagram.
        profile = await self._client.get_profile(token, ig_user_id=ig_user_id)
        if profile.ig_user_id != ig_user_id:
            raise MetaPermissionError(
                f"Il token appartiene a un altro account (@{profile.username}): riautorizza"
            )
        self._verified[ig_user_id] = self._clock()

    def forget(self, ig_user_id: str) -> None:
        self._verified.pop(ig_user_id, None)

    async def check_quota(self, ig_user_id: str, token: SecretToken) -> int:
        """Restituisce i post ancora pubblicabili; MetaQuotaError se il limite è raggiunto."""
        limit = await self._client.get_publishing_limit(ig_user_id, token)
        if limit.exhausted:
            raise MetaQuotaError(
                f"Limite di {limit.quota_total} pubblicazioni in 24 h raggiunto",
                extra={"quota_usage": limit.quota_usage, "quota_total": limit.quota_total},
            )
        return limit.remaining

    # --- entry point -----------------------------------------------------------

    async def publish(
        self,
        req: PublishRequest,
        state: PublishState | None = None,
        on_progress: ProgressCallback = _noop_progress,
        on_poll: PollCallback = _noop_poll,
    ) -> PublishResult:
        """`on_progress`: salva lo stato prima di ogni passo. `on_poll`: chiamato a ogni attesa
        del polling (lo scheduler lo usa per rinnovare il lock)."""
        check_request(req)
        state = state or PublishState()
        await self.verify_account(req.ig_user_id, req.token)

        if req.dry_run:
            return await self._dry_run(req, on_progress)

        if state.step in (PublishStep.PUBLISH_SENT, PublishStep.DONE) or state.container_id:
            resumed = await self._resume(req, state, on_progress)
            if isinstance(resumed, PublishResult):
                return resumed
            state = resumed
        else:
            await self.check_quota(req.ig_user_id, req.token)

        if not state.container_id:
            state = await self._create_containers(req, state, on_progress, on_poll)

        assert state.container_id is not None
        if state.step is not PublishStep.CONTAINER_READY:
            await self._wait_finished(state.container_id, req.token, on_poll)
            state = replace(state, step=PublishStep.CONTAINER_READY)
            await on_progress(state)

        return await self._publish_container(req, state, on_progress)

    # --- passi -----------------------------------------------------------------

    async def _create_containers(
        self,
        req: PublishRequest,
        state: PublishState,
        on_progress: ProgressCallback,
        on_poll: PollCallback,
    ) -> PublishState:
        ai = {"is_ai_generated": True} if req.is_ai_generated else {}
        if req.format is PostFormat.CAROUSEL:
            children = list(state.children_ids)
            if not children:
                for item in req.media:
                    params: dict[str, Any] = {"is_carousel_item": True}
                    if item.kind is MediaKind.IMAGE:
                        params["image_url"] = item.url
                    else:
                        params.update(media_type="VIDEO", video_url=item.url)
                    params |= item_params(req.format, item.kind, item.user_tags, item.alt_text)
                    children.append(
                        await self._client.create_container(req.ig_user_id, req.token, params)
                    )
                state = replace(
                    state, step=PublishStep.CHILDREN_CREATED, children_ids=tuple(children)
                )
                await on_progress(state)
            # I figli (soprattutto video) devono essere pronti prima del container padre.
            for child in children:
                await self._wait_finished(child, req.token, on_poll)
            parent: dict[str, Any] = {
                "media_type": "CAROUSEL",
                "children": children,
                "caption": req.caption,
                **ai,
            }
            if req.collaborators:
                parent["collaborators"] = list(req.collaborators)
            container = await self._client.create_container(req.ig_user_id, req.token, parent)
        else:
            container = await self._client.create_container(
                req.ig_user_id, req.token, self._single_params(req) | ai
            )
        state = replace(state, step=PublishStep.CONTAINER_CREATED, container_id=container)
        await on_progress(state)
        return state

    @staticmethod
    def _single_params(req: PublishRequest) -> dict[str, Any]:
        item = req.media[0]
        url_key = "image_url" if item.kind is MediaKind.IMAGE else "video_url"
        extra = item_params(req.format, item.kind, item.user_tags, item.alt_text)
        collab = {"collaborators": list(req.collaborators)} if req.collaborators else {}
        if req.format is PostFormat.PHOTO:
            return {"image_url": item.url, "caption": req.caption, **extra, **collab}
        if req.format is PostFormat.REEL:
            params: dict[str, Any] = {
                "media_type": "REELS",
                "video_url": item.url,
                "caption": req.caption,
                "share_to_feed": req.share_to_feed,
                **extra,
                **collab,
            }
            # Con entrambi Meta usa cover_url: si manda solo quello.
            if req.cover_url:
                params["cover_url"] = req.cover_url
            elif req.thumb_offset_ms is not None:
                params["thumb_offset"] = req.thumb_offset_ms
            if req.audio_name:
                params["audio_name"] = req.audio_name
            if req.trial_strategy:
                params["trial_params"] = {"graduation_strategy": req.trial_strategy}
            return params
        if req.format is PostFormat.STORY:
            # Le storie non supportano didascalia né collaboratori.
            return {"media_type": "STORIES", url_key: item.url, **extra}
        raise MetaValidationError(f"Formato non gestito: {req.format.value}")

    async def _wait_finished(
        self, container_id: str, token: SecretToken, on_poll: PollCallback = _noop_poll
    ) -> None:
        deadline = self._clock() + self._timeout
        i = 0
        while True:
            st = await self._client.get_container_status(container_id, token)
            code = st.status_code
            if code in (ContainerStatus.FINISHED, ContainerStatus.PUBLISHED):
                return
            if code == ContainerStatus.ERROR:
                raise MetaContainerError(
                    f"Meta ha rifiutato il media durante l'elaborazione: {st.status or 'ERROR'}"
                )
            if code == ContainerStatus.EXPIRED:
                raise MetaContainerExpiredError("Il container è scaduto (24 h)")
            if self._clock() >= deadline:
                raise MetaContainerTimeoutError(
                    f"Il media non è pronto dopo {int(self._timeout)} s (stato {code or '?'})"
                )
            await on_poll()
            await self._sleep(self._poll[min(i, len(self._poll) - 1)])
            i += 1

    async def _publish_container(
        self, req: PublishRequest, state: PublishState, on_progress: ProgressCallback
    ) -> PublishResult:
        container_id = state.container_id
        assert container_id is not None
        state = replace(state, step=PublishStep.PUBLISH_SENT, publish_sent_at=utcnow())
        await on_progress(state)
        media_id = await self._client.publish(req.ig_user_id, req.token, container_id)
        # L'id del media va salvato SUBITO: se moriamo prima del permalink, al riavvio il post
        # risulta già pubblicato e non viene ripubblicato.
        state = replace(state, step=PublishStep.DONE, media_id=media_id)
        await on_progress(state)
        permalink = await self._permalink(media_id, req.token)
        log.info("published", post_id=req.post_id, media_id=media_id)
        return PublishResult(media_id=media_id, permalink=permalink)

    async def _permalink(self, media_id: str, token: SecretToken) -> str | None:
        try:
            return (await self._client.get_media(media_id, token)).permalink
        except MetaError as exc:
            # Il post è pubblicato comunque: il permalink è solo un extra.
            log.warning("permalink_unavailable", media_id=media_id, error=str(exc))
            return None

    # --- ripresa dopo un riavvio ------------------------------------------------

    async def _resume(
        self, req: PublishRequest, state: PublishState, on_progress: ProgressCallback
    ) -> PublishState | PublishResult:
        log.info("publish_resume", post_id=req.post_id, step=state.step.value)
        if state.step is PublishStep.DONE and state.media_id:
            permalink = await self._permalink(state.media_id, req.token)
            return PublishResult(media_id=state.media_id, permalink=permalink, reconciled=True)
        if state.step in (PublishStep.PUBLISH_SENT, PublishStep.DONE):
            found = await self._find_published(req, state)
            if found is not None:
                return PublishResult(media_id=found.id, permalink=found.permalink, reconciled=True)
        if not state.container_id:
            # Figli creati ma padre no: si riusa ciò che c'è (i figli scadono dopo 24 h).
            return state
        st = await self._client.get_container_status(state.container_id, req.token)
        code = st.status_code
        if code == ContainerStatus.PUBLISHED:
            found = await self._find_published(req, state)
            if found is None:
                raise MetaReconcileError(
                    "Il container risulta pubblicato ma il post non si trova: verifica a mano "
                    "sul profilo prima di riprovare"
                )
            return PublishResult(media_id=found.id, permalink=found.permalink, reconciled=True)
        if code == ContainerStatus.FINISHED:
            new = replace(state, step=PublishStep.CONTAINER_READY)
            await on_progress(new)
            return new
        if code == ContainerStatus.IN_PROGRESS:
            return replace(state, step=PublishStep.CONTAINER_CREATED)
        if code == ContainerStatus.ERROR:
            raise MetaContainerError(f"Container in errore: {st.status or 'ERROR'}")
        # EXPIRED o sconosciuto: si riparte da zero.
        await self.check_quota(req.ig_user_id, req.token)
        fresh = PublishState()
        await on_progress(fresh)
        return fresh

    async def _find_published(self, req: PublishRequest, state: PublishState) -> MediaInfo | None:
        if req.format is PostFormat.STORY:
            return None  # le storie non compaiono in /media
        sent_at = state.publish_sent_at or utcnow()
        since = sent_at - timedelta(minutes=2)
        recent = await self._client.list_recent_media(req.ig_user_id, req.token, limit=10)
        candidates: list[tuple[datetime | None, MediaInfo]] = []
        for media in recent:
            ts = _parse_ts(media.timestamp)
            same_caption = (media.caption or "").strip() == req.caption.strip()
            if same_caption and (ts is None or ts >= since):
                candidates.append((ts, media))
        if not candidates:
            return None
        # A parità di didascalia vince il media più vicino al momento dell'invio:
        # due post con la stessa didascalia entro 2 minuti non devono confondersi.
        candidates.sort(key=lambda c: abs((c[0] or sent_at) - sent_at))
        ts, found = candidates[0]
        log.info(
            "publish_reconciled",
            post_id=req.post_id,
            media_id=found.id,
            media_ts=ts.isoformat() if ts else None,
            sent_at=sent_at.isoformat(),
            candidates=len(candidates),
        )
        return found

    # --- dry-run ----------------------------------------------------------------

    async def _dry_run(self, req: PublishRequest, on_progress: ProgressCallback) -> PublishResult:
        """Verifiche reali in sola lettura (account, limite), pubblicazione simulata."""
        warnings: list[str] = []
        try:
            await self.check_quota(req.ig_user_id, req.token)
        except MetaQuotaError as exc:
            warnings.append(f"in produzione verrebbe rimandato: {exc}")
        fake = f"dryrun_{uuid.uuid4().hex[:12]}"
        await on_progress(PublishState(step=PublishStep.CONTAINER_READY, container_id=fake))
        await on_progress(PublishState(step=PublishStep.DONE, container_id=fake))
        log.info("dry_run_published", post_id=req.post_id, fake_media_id=fake)
        return PublishResult(media_id=fake, permalink=None, dry_run=True, warnings=tuple(warnings))


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        # Formato Meta: 2026-12-09T18:00:00+0000
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
