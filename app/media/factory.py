"""Costruzione dello store dei media dalla configurazione."""

from __future__ import annotations

from pathlib import Path

from app.config import MediaBackend, Settings
from app.media.store import LocalMediaStore, MediaStore, S3CompatibleMediaStore, UrlSigner


def build_media_store(settings: Settings) -> MediaStore:
    if settings.media_backend is MediaBackend.S3:
        return S3CompatibleMediaStore(
            bucket=settings.s3_bucket,
            endpoint_url=settings.s3_endpoint_url,
            access_key_id=settings.s3_access_key_id.get_secret_value(),
            secret_access_key=settings.s3_secret_access_key.get_secret_value(),
            region=settings.s3_region,
        )
    return LocalMediaStore(
        root=Path(settings.data_dir) / "media",
        base_url=settings.public_base_url,
        signer=UrlSigner(settings.media_signing_key.get_secret_value()),
    )
