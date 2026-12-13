"""Archiviazione dei media e URL pubblici per Meta.

- `LocalMediaStore`: file nel volume `/data/media`, serviti dall'app su `/media/<key>` con
  URL firmato (HMAC-SHA256, scadenza). È l'unica route pubblica oltre a /health e alla callback.
- `S3CompatibleMediaStore`: R2 / S3 / B2 con URL presigned. Dipendenza opzionale (`--extra s3`).

Meta riceve solo URL pubblici; il browser non chiama mai Meta.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import quote, urlencode

from app.domain.timeutil import utcnow

ALLOWED_EXT = {".jpg", ".jpeg", ".mp4", ".mov"}


class MediaStoreError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    size_bytes: int
    sha256: str


class MediaStore(Protocol):
    name: str

    async def put_file(self, src: Path, *, ext: str, mime: str) -> StoredObject: ...
    async def get_file(self, key: str, dest_dir: Path) -> Path: ...
    def public_url(self, key: str, ttl_s: int) -> str: ...
    async def delete(self, key: str) -> None: ...
    async def exists(self, key: str) -> bool: ...


def new_key(ext: str, now: datetime | None = None) -> str:
    ext = ext.lower()
    if ext not in ALLOWED_EXT:
        raise MediaStoreError(f"estensione non ammessa: {ext}")
    now = now or utcnow()
    return f"{now:%Y/%m}/{uuid.uuid4().hex}{'.jpg' if ext == '.jpeg' else ext}"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# --- firma degli URL -------------------------------------------------------------


class UrlSigner:
    def __init__(self, secret: str) -> None:
        if not secret:
            raise MediaStoreError("MEDIA_SIGNING_KEY mancante")
        self._secret = secret.encode()

    def _mac(self, key: str, exp: int) -> str:
        msg = f"{key}\n{exp}".encode()
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def sign(self, key: str, ttl_s: int, now: float | None = None) -> tuple[int, str]:
        exp = int((now if now is not None else time.time()) + ttl_s)
        return exp, self._mac(key, exp)

    def verify(self, key: str, exp: int | str, sig: str, now: float | None = None) -> bool:
        try:
            exp_i = int(exp)
        except (TypeError, ValueError):
            return False
        if exp_i < (now if now is not None else time.time()):
            return False
        return hmac.compare_digest(self._mac(key, exp_i), sig or "")


def safe_key(key: str) -> str:
    """Rifiuta path traversal e chiavi anomale. Formato atteso: AAAA/MM/<hex>.<ext>."""
    p = PurePosixPath(key)
    if p.is_absolute() or ".." in p.parts or len(p.parts) != 3 or p.suffix not in ALLOWED_EXT:
        raise MediaStoreError("chiave media non valida")
    return str(p)


# --- store locale ----------------------------------------------------------------


class LocalMediaStore:
    name = "local"

    def __init__(self, root: Path, base_url: str, signer: UrlSigner) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._base_url = base_url.rstrip("/")
        self._signer = signer

    def path_for(self, key: str) -> Path:
        return self.root / safe_key(key)

    async def put_file(self, src: Path, *, ext: str, mime: str) -> StoredObject:
        key = new_key(ext)
        dest = self.path_for(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # hash + copia in thread: con file fino a 300 MB l'event loop resta libero
        digest, size = await asyncio.to_thread(self._store_copy, src, dest)
        return StoredObject(key=key, size_bytes=size, sha256=digest)

    def _store_copy(self, src: Path, dest: Path) -> tuple[str, int]:
        digest = file_sha256(src)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with src.open("rb") as f_in, tmp.open("wb") as f_out:
            shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
        tmp.replace(dest)
        return digest, dest.stat().st_size

    async def get_file(self, key: str, dest_dir: Path) -> Path:
        src = self.path_for(key)
        if not src.is_file():
            raise MediaStoreError("oggetto mancante")
        return await asyncio.to_thread(self._copy_to, src, dest_dir)

    def _copy_to(self, src: Path, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / ("src" + src.suffix)
        shutil.copyfile(src, dest)
        return dest

    def public_url(self, key: str, ttl_s: int) -> str:
        key = safe_key(key)
        exp, sig = self._signer.sign(key, ttl_s)
        return f"{self._base_url}/media/{quote(key)}?{urlencode({'exp': exp, 'sig': sig})}"

    def verify(self, key: str, exp: str, sig: str) -> bool:
        try:
            key = safe_key(key)
        except MediaStoreError:
            return False
        return self._signer.verify(key, exp, sig)

    async def delete(self, key: str) -> None:
        self.path_for(key).unlink(missing_ok=True)

    async def exists(self, key: str) -> bool:
        return self.path_for(key).is_file()


# --- store S3 compatibile ----------------------------------------------------------


class S3CompatibleMediaStore:
    """R2 / S3 / B2. `client_factory` restituisce un context manager async di aioboto3."""

    name = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        client_factory: Any = None,
        presign_client: Any = None,
    ) -> None:
        self.bucket = bucket
        self._cfg = {
            "endpoint_url": endpoint_url,
            "aws_access_key_id": access_key_id,
            "aws_secret_access_key": secret_access_key,
            "region_name": region,
        }
        self._client_factory = client_factory
        self._presign_client = presign_client

    def _client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            import aioboto3
        except ImportError as exc:  # pragma: no cover - dipende dagli extra installati
            raise MediaStoreError("MEDIA_BACKEND=s3 richiede `uv sync --extra s3`") from exc
        return aioboto3.Session().client("s3", **self._cfg)

    def _presigner(self) -> Any:
        if self._presign_client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover
                raise MediaStoreError("MEDIA_BACKEND=s3 richiede `uv sync --extra s3`") from exc
            self._presign_client = boto3.client("s3", **self._cfg)
        return self._presign_client

    async def put_file(self, src: Path, *, ext: str, mime: str) -> StoredObject:
        key = new_key(ext)
        digest = file_sha256(src)
        size = src.stat().st_size  # noqa: ASYNC240 - stat locale, istantanea
        async with self._client() as s3:
            await s3.upload_file(str(src), self.bucket, key, ExtraArgs={"ContentType": mime})
        return StoredObject(key=key, size_bytes=size, sha256=digest)

    def public_url(self, key: str, ttl_s: int) -> str:
        # La firma presigned è un calcolo locale: nessuna chiamata di rete.
        url: str = self._presigner().generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=ttl_s
        )
        return url

    async def get_file(self, key: str, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - mkdir idempotente
        dest = dest_dir / ("src" + Path(key).suffix)
        async with self._client() as s3:
            await s3.download_file(self.bucket, key, str(dest))
        return dest

    async def delete(self, key: str) -> None:
        async with self._client() as s3:
            await s3.delete_object(Bucket=self.bucket, Key=key)

    async def exists(self, key: str) -> bool:
        async with self._client() as s3:
            try:
                await s3.head_object(Bucket=self.bucket, Key=key)
            except Exception:
                return False
            return True
