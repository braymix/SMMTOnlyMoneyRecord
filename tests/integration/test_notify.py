from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from app.config import Settings
from app.db.models import PushSubscription
from app.db.session import Database
from app.services.notify import (
    Notification,
    Notifier,
    PushGone,
    TelegramChannel,
    WebPushChannel,
    build_notifier,
)

N = Notification(title="✅ @gruppo: pubblicato", body="Nuovo singolo", url="/posts/1", tag="post-1")


async def _subs(db: Database, *endpoints: str) -> None:
    async with db.session() as s:
        for e in endpoints:
            s.add(PushSubscription(endpoint=e, p256dh="key", auth="auth"))
        await s.commit()


async def test_webpush_delivers_and_cleans_up(db: Database) -> None:
    await _subs(db, "https://push/ok", "https://push/gone", "https://push/flaky")
    delivered: list[tuple[str, dict[str, Any]]] = []

    def sender(sub: dict[str, Any], data: str) -> None:
        if sub["endpoint"].endswith("gone"):
            raise PushGone
        if sub["endpoint"].endswith("flaky"):
            raise RuntimeError("500")
        delivered.append((sub["endpoint"], json.loads(data)))

    ch = WebPushChannel(db, sender)
    await ch.send(N)
    assert delivered == [
        ("https://push/ok", {"title": N.title, "body": N.body, "url": "/posts/1", "tag": "post-1"})
    ]
    async with db.session() as s:
        subs = {x.endpoint: x for x in (await s.execute(select(PushSubscription))).scalars()}
    assert "https://push/gone" not in subs
    assert subs["https://push/flaky"].failures == 1
    assert subs["https://push/ok"].last_success_at is not None
    for _ in range(4):
        await ch.send(N)
    async with db.session() as s:
        remaining = {x.endpoint for x in (await s.execute(select(PushSubscription))).scalars()}
    assert remaining == {"https://push/ok"}  # dopo 5 fallimenti l'iscrizione viene tolta


@respx.mock
async def test_telegram() -> None:
    route = respx.post("https://api.telegram.org/botTOKEN123/sendMessage").respond(
        json={"ok": True}
    )
    async with httpx.AsyncClient() as http:
        ch = TelegramChannel(http, "TOKEN123", "42", "https://igautopost.185-91-127-214.sslip.io")
        await ch.send(N)
        body = json.loads(route.calls.last.request.content)
        assert body["chat_id"] == "42"
        assert "https://igautopost.185-91-127-214.sslip.io/posts/1" in body["text"]
        route.respond(403)
        with pytest.raises(RuntimeError, match="403"):
            await ch.send(N)


async def test_notifier_isolates_failures() -> None:
    got: list[str] = []

    class Broken:
        name = "broken"

        async def send(self, n: Notification) -> None:
            raise RuntimeError("down")

    class Ok:
        name = "ok"

        async def send(self, n: Notification) -> None:
            got.append(n.title)

    await Notifier([Broken(), Ok()]).send(N)
    assert got == [N.title]


async def test_build_notifier(settings: Settings, db: Database) -> None:
    async with httpx.AsyncClient() as http:
        assert build_notifier(settings, db, http).channels == []
        full = settings.model_copy(
            update={
                "vapid_public_key": "pub",
                "vapid_private_key": "priv",
                "telegram_bot_token": "t",
                "telegram_chat_id": "1",
            }
        )
        full = Settings(
            **{
                **full.model_dump(),
                "vapid_private_key": "priv",
                "telegram_bot_token": "t",
                "token_encryption_key": settings.fernet_keys[0],
                "session_secret": "s" * 48,
                "media_signing_key": "m" * 48,
                "meta_app_secret": "x",
                "_env_file": None,
            }
        )  # type: ignore[arg-type]
        names = [c.name for c in build_notifier(full, db, http).channels]
        assert names == ["webpush", "telegram"]


def test_pywebpush_sender_maps_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    import pywebpush

    from app.services.notify import pywebpush_sender

    calls: list[dict[str, Any]] = []

    def fake_webpush(**kw: Any) -> None:
        calls.append(kw)
        status = kw["subscription_info"]["endpoint"].rsplit("/", 1)[-1]
        if status != "200":
            raise pywebpush.WebPushException(
                "x", response=type("R", (), {"status_code": int(status)})()
            )

    monkeypatch.setattr(pywebpush, "webpush", fake_webpush)
    send = pywebpush_sender("privkey", "mailto:a@b.c")
    send({"endpoint": "https://p/200", "keys": {}}, "{}")
    assert calls[0]["vapid_claims"] == {"sub": "mailto:a@b.c"}
    with pytest.raises(PushGone):
        send({"endpoint": "https://p/410", "keys": {}}, "{}")
    with pytest.raises(RuntimeError, match="500"):
        send({"endpoint": "https://p/500", "keys": {}}, "{}")
