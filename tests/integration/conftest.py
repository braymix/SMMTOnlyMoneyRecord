"""Fixture per i test di servizi e scheduler: DB vero (SQLite temporaneo), Meta finto (respx)."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from PIL import Image

from app.auth.crypto import SecretToken
from app.config import Settings
from app.db.models import Account, MediaAsset
from app.domain.enums import AccountStatus, AccountType, MediaKind
from app.domain.timeutil import utcnow
from app.services.container import Services, build_services
from app.services.notify import Notification, Notifier
from tests.meta_fakes import BASE, IG_USER, TOKEN_VALUE


@dataclass
class FakeNotifier(Notifier):
    sent: list[Notification] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.channels = []

    async def send(self, n: Notification) -> None:
        self.sent.append(n)


@dataclass
class Clock:
    now: datetime = field(default_factory=utcnow)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def svc_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"meta_poll_intervals_s": (0.0,), "retry_base_s": 60, "publish_max_attempts": 3}
    )


@pytest.fixture
def meta() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        # Meta (e chiunque) può scaricare i media dell'app: HEAD sugli URL firmati.
        def head_media(request: httpx.Request) -> httpx.Response:
            ext = request.url.path.rsplit(".", 1)[-1]
            ctype = "image/jpeg" if ext == "jpg" else "video/mp4"
            return httpx.Response(200, headers={"content-type": ctype})

        router.head(
            url__regex=re.compile(r"https://test\.example\.org/media/.*"), name="media_head"
        ).mock(side_effect=head_media)
        yield router


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def services(
    svc_settings: Settings, migrated_url: str, meta: respx.MockRouter, clock: Clock
) -> AsyncIterator[Services]:
    sv = build_services(svc_settings, notifier=FakeNotifier())
    sv.runner._clock = clock
    sv.scheduler._clock = clock
    sv.posts._clock = clock
    sv.engagement._clock = clock
    yield sv
    await sv.aclose()


def mock_meta_ok(
    meta: respx.MockRouter, *, media_id: str = "M1", quota_usage: int = 0
) -> dict[str, respx.Route]:
    routes = {
        "me": meta.get(f"{BASE}/{IG_USER}").respond(
            json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
        ),
        "limit": meta.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
            json={
                "data": [
                    {
                        "quota_usage": quota_usage,
                        "config": {"quota_total": 50, "quota_duration": 86400},
                    }
                ]
            }
        ),
        "create": meta.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"}),
        "status": meta.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"}),
        "publish": meta.post(f"{BASE}/{IG_USER}/media_publish").respond(json={"id": media_id}),
        "media": meta.get(f"{BASE}/{media_id}").respond(
            json={"id": media_id, "permalink": f"https://www.instagram.com/p/{media_id}/"}
        ),
    }
    return routes


async def add_account(
    sv: Services,
    *,
    ig_user_id: str = IG_USER,
    name: str = "Gruppo",
    username: str = "gruppo",
    status: AccountStatus = AccountStatus.ACTIVE,
    expires_in_days: float = 50,
    refreshed_days_ago: float = 10,
) -> Account:
    now = utcnow()
    async with sv.db.session() as s:
        acc = Account(
            name=name,
            ig_user_id=ig_user_id,
            username=username,
            account_type=AccountType.BUSINESS,
            token_encrypted=sv.accounts._cipher.encrypt(SecretToken(TOKEN_VALUE)),
            token_last4=TOKEN_VALUE[-4:],
            token_expires_at=now + timedelta(days=expires_in_days),
            token_refreshed_at=now - timedelta(days=refreshed_days_ago),
            scopes=["instagram_business_basic", "instagram_business_content_publish"],
            status=status,
            created_at=now - timedelta(days=refreshed_days_ago),
        )
        s.add(acc)
        await s.commit()
        return acc


def jpeg_file(
    tmp: Path,
    size: tuple[int, int] = (1080, 1350),
    name: str = "foto.jpg",
    color: tuple[int, int, int] = (200, 40, 40),
) -> Path:
    path = tmp / name
    Image.new("RGB", size, color).save(path, "JPEG", quality=95)
    return path


async def add_image(sv: Services, tmp: Path, **kw: object) -> MediaAsset:
    src = jpeg_file(tmp, **kw)  # type: ignore[arg-type]
    return await sv.media.ingest(src, src.name)


async def add_video(
    sv: Services, tmp: Path, *, width: int = 1080, height: int = 1920, duration: float = 20
) -> MediaAsset:
    src = tmp / "clip.mp4"
    # Byte univoci: ogni asset deve avere sha256 diverso (vincolo uq_media_store_sha256).
    src.write_bytes(b"\x00\x00\x00 ftypmp42" + uuid.uuid4().bytes + bytes(range(256)) * 10)
    stored = await sv.store.put_file(src, ext=".mp4", mime="video/mp4")
    probe = {
        "container": "MPEG-4",
        "video_codec": "AVC",
        "width": width,
        "height": height,
        "rotation": 0,
        "fps": 30.0,
        "duration_s": duration,
        "video_bitrate": 8_000_000,
        "audio_codec": "AAC",
        "audio_sample_rate": 48000,
        "audio_channels": 2,
        "streamable": True,
        "scan_type": "Progressive",
    }
    async with sv.db.session() as s:
        asset = MediaAsset(
            kind=MediaKind.VIDEO,
            store="local",
            storage_key=stored.key,
            original_filename="clip.mp4",
            mime="video/mp4",
            size_bytes=stored.size_bytes,
            width=width,
            height=height,
            duration_s=duration,
            codec="AVC",
            sha256=stored.sha256,
            validation={"probe": probe},
        )
        s.add(asset)
        await s.commit()
        return asset
