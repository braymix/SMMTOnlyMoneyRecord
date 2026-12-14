"""Notifiche: Web Push alla PWA (canale principale) e Telegram (opzionale).

Best effort: un canale che fallisce non blocca la pubblicazione né gli altri canali.
Il contenuto è breve e senza dati sensibili (niente token, niente URL firmati).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from sqlalchemy import delete, select, update

from app.config import Settings
from app.db.models import PushSubscription
from app.db.session import Database
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.net import ensure_public_https, guard_public_resolution

log = get_logger("notify")


@dataclass(frozen=True, slots=True)
class Notification:
    title: str
    body: str
    url: str = "/"
    tag: str = "ig-autopost"


class Channel(Protocol):
    name: str

    async def send(self, n: Notification) -> None: ...


class Notifier:
    def __init__(self, channels: Sequence[Channel] = ()) -> None:
        self.channels = list(channels)

    async def send(self, n: Notification) -> None:
        for ch in self.channels:
            try:
                await ch.send(n)
            except Exception as exc:  # un canale rotto non deve fermare nulla
                log.warning("notify_failed", channel=ch.name, error=type(exc).__name__)


# --- Telegram -------------------------------------------------------------------


class TelegramChannel:
    name = "telegram"

    def __init__(
        self, http: httpx.AsyncClient, bot_token: str, chat_id: str, base_url: str
    ) -> None:
        self._http = http
        self._token = bot_token
        self._chat_id = chat_id
        self._base_url = base_url.rstrip("/")

    async def send(self, n: Notification) -> None:
        link = n.url if n.url.startswith("http") else f"{self._base_url}{n.url}"
        resp = await self._http.post(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            json={
                "chat_id": self._chat_id,
                "text": f"{n.title}\n{n.body}\n{link}",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if resp.is_error:
            raise RuntimeError(f"Telegram HTTP {resp.status_code}")


# --- Web Push -------------------------------------------------------------------


class WebPushSender(Protocol):
    def __call__(self, subscription: dict[str, Any], data: str) -> None: ...


class PushGone(Exception):
    """Iscrizione non più valida (404/410): va rimossa."""


def pywebpush_sender(private_key: str, subject: str) -> WebPushSender:
    from pywebpush import WebPushException, webpush

    def send(subscription: dict[str, Any], data: str) -> None:
        # L'endpoint è validato già in subscribe, ma va ricontrollato a ogni invio:
        # pywebpush (requests) ri-risolve il DNS e segue i redirect senza rivalidarli.
        ensure_public_https(str(subscription.get("endpoint", "")))
        try:
            with guard_public_resolution():
                webpush(
                    subscription_info=subscription,
                    data=data,
                    vapid_private_key=private_key,
                    vapid_claims={"sub": subject},
                    ttl=24 * 3600,
                    timeout=10,
                )
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (404, 410):
                raise PushGone from None
            raise RuntimeError(f"push HTTP {status}") from None

    return send


class WebPushChannel:
    name = "webpush"
    MAX_FAILURES = 5

    def __init__(self, db: Database, sender: WebPushSender) -> None:
        self._db = db
        self._sender = sender

    async def send(self, n: Notification) -> None:
        payload = json.dumps({"title": n.title, "body": n.body, "url": n.url, "tag": n.tag})
        async with self._db.session() as s:
            subs = (await s.execute(select(PushSubscription))).scalars().all()
        for sub in subs:
            info = {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}}
            try:
                # pywebpush è sincrono (requests): in un thread per non bloccare il loop.
                await asyncio.to_thread(self._sender, info, payload)
            except PushGone:
                await self._remove(sub.id)
            except Exception:
                await self._failed(sub.id)
            else:
                await self._ok(sub.id)

    async def _remove(self, sub_id: int) -> None:
        async with self._db.session() as s:
            await s.execute(delete(PushSubscription).where(PushSubscription.id == sub_id))
            await s.commit()
        log.info("push_subscription_removed", subscription_id=sub_id)

    async def _failed(self, sub_id: int) -> None:
        async with self._db.session() as s:
            await s.execute(
                update(PushSubscription)
                .where(PushSubscription.id == sub_id)
                .values(failures=PushSubscription.failures + 1)
            )
            await s.execute(
                delete(PushSubscription).where(
                    PushSubscription.id == sub_id,
                    PushSubscription.failures >= self.MAX_FAILURES,
                )
            )
            await s.commit()

    async def _ok(self, sub_id: int) -> None:
        async with self._db.session() as s:
            await s.execute(
                update(PushSubscription)
                .where(PushSubscription.id == sub_id)
                .values(failures=0, last_success_at=utcnow())
            )
            await s.commit()


def build_notifier(settings: Settings, db: Database, http: httpx.AsyncClient) -> Notifier:
    channels: list[Channel] = []
    if settings.push_enabled:
        channels.append(
            WebPushChannel(
                db,
                pywebpush_sender(
                    settings.vapid_private_key.get_secret_value(), settings.vapid_subject
                ),
            )
        )
    if settings.telegram_enabled:
        channels.append(
            TelegramChannel(
                http,
                settings.telegram_bot_token.get_secret_value(),
                settings.telegram_chat_id,
                settings.public_base_url,
            )
        )
    return Notifier(channels)
