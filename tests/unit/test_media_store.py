from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config import MediaBackend, Settings
from app.media.factory import build_media_store
from app.media.store import (
    LocalMediaStore,
    MediaStoreError,
    S3CompatibleMediaStore,
    UrlSigner,
    new_key,
    safe_key,
)


def test_signer_roundtrip_expiry_and_tamper() -> None:
    s = UrlSigner("k" * 32)
    exp, sig = s.sign("2026/12/a.jpg", ttl_s=60, now=1000)
    assert exp == 1060
    assert s.verify("2026/12/a.jpg", exp, sig, now=1059)
    assert not s.verify("2026/12/a.jpg", exp, sig, now=1061)  # scaduto
    assert not s.verify("2026/12/b.jpg", exp, sig, now=1000)  # altra chiave
    assert not s.verify("2026/12/a.jpg", exp + 1000, sig, now=1000)  # scadenza manomessa
    assert not s.verify("2026/12/a.jpg", "x", sig, now=1000)
    assert not UrlSigner("altro-segreto").verify("2026/12/a.jpg", exp, sig, now=1000)
    with pytest.raises(MediaStoreError):
        UrlSigner("")


@pytest.mark.parametrize(
    "bad",
    [
        "../etc/passwd",
        "/abs/x/a.jpg",
        "2026/../../a.jpg",
        "a.jpg",
        "2026/12/a.exe",
        "2026/12/x/a.jpg",
    ],
)
def test_safe_key_rejects(bad: str) -> None:
    with pytest.raises(MediaStoreError):
        safe_key(bad)


def test_new_key() -> None:
    key = new_key(".JPEG")
    assert key.endswith(".jpg")
    assert safe_key(key) == key
    with pytest.raises(MediaStoreError):
        new_key(".png")


async def test_local_store_put_url_delete(tmp_path: Path) -> None:
    store = LocalMediaStore(
        tmp_path / "media", "https://igautopost.185-91-127-214.sslip.io", UrlSigner("k" * 32)
    )
    src = tmp_path / "in.jpg"
    src.write_bytes(b"\xff\xd8 jpeg data")
    obj = await store.put_file(src, ext=".jpg", mime="image/jpeg")
    assert obj.size_bytes == src.stat().st_size
    assert len(obj.sha256) == 64
    assert await store.exists(obj.key)
    url = store.public_url(obj.key, ttl_s=3600)
    parts = urlsplit(url)
    assert parts.netloc == "igautopost.185-91-127-214.sslip.io"
    assert parts.path == f"/media/{obj.key}"
    q = parse_qs(parts.query)
    assert store.verify(obj.key, q["exp"][0], q["sig"][0])
    assert not store.verify("../x", q["exp"][0], q["sig"][0])
    await store.delete(obj.key)
    assert not await store.exists(obj.key)
    await store.delete(obj.key)  # idempotente


class FakeS3:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.missing = False

    async def upload_file(
        self, path: str, bucket: str, key: str, ExtraArgs: dict[str, str]
    ) -> None:
        self.calls.append(("upload", (bucket, key, ExtraArgs)))

    async def delete_object(self, Bucket: str, Key: str) -> None:
        self.calls.append(("delete", (Bucket, Key)))

    async def head_object(self, Bucket: str, Key: str) -> None:
        if self.missing:
            raise RuntimeError("404")


class FakePresigner:
    def generate_presigned_url(self, op: str, Params: dict[str, str], ExpiresIn: int) -> str:
        return f"https://r2.example/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}&X-Amz-Signature=abc"


async def test_s3_store(tmp_path: Path) -> None:
    fake = FakeS3()

    @asynccontextmanager
    async def factory() -> Any:
        yield fake

    store = S3CompatibleMediaStore(
        bucket="bkt",
        endpoint_url="https://r2.example",
        access_key_id="a",
        secret_access_key="s",
        client_factory=factory,
        presign_client=FakePresigner(),
    )
    src = tmp_path / "v.mp4"
    src.write_bytes(b"video")
    obj = await store.put_file(src, ext=".mp4", mime="video/mp4")
    assert fake.calls[0] == ("upload", ("bkt", obj.key, {"ContentType": "video/mp4"}))
    assert store.public_url(obj.key, 600).startswith(
        f"https://r2.example/bkt/{obj.key}?X-Amz-Expires=600"
    )
    assert await store.exists(obj.key)
    fake.missing = True
    assert not await store.exists(obj.key)
    await store.delete(obj.key)
    assert fake.calls[-1] == ("delete", ("bkt", obj.key))


def test_factory(settings: Settings) -> None:
    assert isinstance(build_media_store(settings), LocalMediaStore)
    s3 = settings.model_copy(
        update={"media_backend": MediaBackend.S3, "s3_bucket": "b", "s3_endpoint_url": "https://e"}
    )
    assert isinstance(build_media_store(s3), S3CompatibleMediaStore)
