"""Costruzione di tutti i servizi a partire dalla configurazione (app web e CLI)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from app.auth.crypto import TokenCipher
from app.config import Settings
from app.db.session import Database
from app.domain.timeutil import utcnow
from app.media.factory import build_media_store
from app.media.store import MediaStore
from app.meta.client import InstagramClient
from app.meta.factory import build_http_client, build_instagram_client, build_publisher
from app.meta.publisher import Publisher
from app.scheduler.loop import Scheduler
from app.scheduler.runner import PublishRunner
from app.services.accounts import AccountService
from app.services.engagement import EngagementService
from app.services.media import MediaService, purge_media
from app.services.notify import Notifier, build_notifier
from app.services.posts import PostService


@dataclass
class Services:
    settings: Settings
    db: Database
    http: httpx.AsyncClient
    instagram: InstagramClient
    publisher: Publisher
    store: MediaStore
    notifier: Notifier
    accounts: AccountService
    media: MediaService
    posts: PostService
    runner: PublishRunner
    scheduler: Scheduler
    engagement: EngagementService

    async def aclose(self) -> None:
        await self.scheduler.stop()
        await self.http.aclose()
        await self.db.dispose()


def build_services(
    settings: Settings,
    *,
    http: httpx.AsyncClient | None = None,
    notifier: Notifier | None = None,
) -> Services:
    db = Database(settings.database_url)
    http = http or build_http_client(settings)
    ig = build_instagram_client(settings, http)
    publisher = build_publisher(settings, ig)
    store = build_media_store(settings)
    notifier = notifier or build_notifier(settings, db, http)
    accounts = AccountService(
        db,
        ig,
        TokenCipher(settings.fernet_keys),
        notifier,
        refresh_days_before=settings.token_refresh_days_before,
        default_timezone=settings.default_timezone,
    )
    media = MediaService(
        db,
        store,
        tmp_dir=Path(settings.data_dir) / "tmp",
        max_upload_bytes=settings.max_upload_mb * 1024 * 1024,
        url_ttl_s=settings.media_url_ttl_s,
    )
    posts = PostService(db, default_dry_run=settings.dry_run)
    runner = PublishRunner(db, publisher, media, accounts, notifier, http, settings)

    async def _purge() -> int:
        return await purge_media(
            db, store, now=utcnow(), retention_days=settings.media_retention_days
        )

    engagement = EngagementService(db, ig, accounts, notifier)
    scheduler = Scheduler(
        db,
        runner,
        settings,
        refresh_tokens=accounts.refresh_expiring,
        purge_media=_purge,
        engagement=engagement.run_due,
    )
    return Services(
        settings=settings,
        db=db,
        http=http,
        instagram=ig,
        publisher=publisher,
        store=store,
        notifier=notifier,
        accounts=accounts,
        media=media,
        posts=posts,
        runner=runner,
        scheduler=scheduler,
        engagement=engagement,
    )
