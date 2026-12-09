from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from app.db.models import MediaAsset, Post
from app.domain.enums import MediaKind, PostFormat, PostStatus
from app.domain.timeutil import utcnow
from app.media.validate import MediaValidationError
from app.services.container import Services
from app.services.media import kind_from_filename, purge_media, validate_for_format
from app.services.posts import Mode, PostInput
from tests.integration.conftest import add_account, add_image, add_video, jpeg_file


async def test_ingest_image_dedup_and_cleanup(services: Services, tmp_path: Path) -> None:
    src = jpeg_file(tmp_path)
    a = await services.media.ingest(src, "foto.jpg")
    assert not src.exists()  # il temporaneo viene sempre cancellato
    assert a.kind is MediaKind.IMAGE
    assert (a.width, a.height) == (1080, 1350)
    assert a.validation["converted"] is False
    b = await services.media.ingest(jpeg_file(tmp_path), "copia.jpg")
    assert b.id == a.id  # stesso contenuto: stesso asset


async def test_ingest_png_converted(services: Services, tmp_path: Path) -> None:
    from PIL import Image

    src = tmp_path / "x.png"
    Image.new("RGB", (2000, 2000), (3, 4, 5)).save(src)
    asset = await services.media.ingest(src, "x.png")
    assert asset.mime == "image/jpeg"
    assert asset.width == 1440
    assert asset.validation["converted"] is True
    assert asset.storage_key.endswith(".jpg")


async def test_ingest_limits(services: Services, tmp_path: Path) -> None:
    empty = tmp_path / "vuoto.jpg"
    empty.write_bytes(b"")
    with pytest.raises(MediaValidationError, match="vuoto"):
        await services.media.ingest(empty, "vuoto.jpg")
    services.media._max = 10
    big = jpeg_file(tmp_path)
    with pytest.raises(MediaValidationError, match="troppo grande"):
        await services.media.ingest(big, "big.jpg")
    assert not big.exists()


async def test_ingest_video(
    services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pymediainfo

    tracks = [
        SimpleNamespace(
            track_type="General", format="MPEG-4", duration=15000.0, isstreamable="Yes"
        ),
        SimpleNamespace(
            track_type="Video",
            format="AVC",
            width=1080,
            height=1920,
            rotation=None,
            frame_rate="30.000",
            duration=15000,
            bit_rate=9000000,
            scan_type="Progressive",
        ),
        SimpleNamespace(track_type="Audio", format="AAC", sampling_rate=48000, channel_s=2),
    ]
    monkeypatch.setattr(
        pymediainfo.MediaInfo, "parse", staticmethod(lambda p: SimpleNamespace(tracks=tracks))
    )
    src = tmp_path / "clip.MOV"
    src.write_bytes(b"fake video bytes")
    asset = await services.media.ingest(src, "clip.MOV")
    assert asset.kind is MediaKind.VIDEO
    assert asset.mime == "video/quicktime"
    assert asset.duration_s == 15
    assert validate_for_format(asset, PostFormat.REEL) == []
    with pytest.raises(MediaValidationError, match="Proporzioni"):
        validate_for_format(asset, PostFormat.CAROUSEL)


def test_kind_from_filename() -> None:
    assert kind_from_filename("a.MP4") is MediaKind.VIDEO
    assert kind_from_filename("a.heic") is MediaKind.IMAGE


async def test_video_without_probe_rejected(services: Services, tmp_path: Path) -> None:
    vid = await add_video(services, tmp_path)
    vid.validation = {}
    with pytest.raises(MediaValidationError, match="Metadati"):
        validate_for_format(vid, PostFormat.REEL)


async def test_check_reachable_missing_file(services: Services, tmp_path: Path) -> None:
    img = await add_image(services, tmp_path)
    await services.store.delete(img.storage_key)
    with pytest.raises(MediaValidationError, match="non c'è più"):
        await services.media.check_reachable(services.http, img)


async def test_purge_media(services: Services, tmp_path: Path) -> None:
    acc = await add_account(services)
    published = await add_image(services, tmp_path, name="p.jpg", color=(220, 20, 20))
    failed = await add_image(services, tmp_path, name="f.jpg", color=(20, 220, 20))
    queued = await add_image(services, tmp_path, name="q.jpg", color=(20, 20, 220))
    orphan = await add_image(services, tmp_path, name="o.jpg", color=(220, 220, 20))
    assert len({published.id, failed.id, queued.id, orphan.id}) == 4
    for asset, status in (
        (published, PostStatus.PUBLISHED),
        (failed, PostStatus.FAILED),
        (queued, PostStatus.SCHEDULED),
    ):
        [post] = await services.posts.create(
            PostInput(
                account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[asset.id], mode=Mode.NOW
            )
        )
        async with services.db.session() as s:
            await s.execute(
                update(Post)
                .where(Post.id == post.id)
                .values(status=status, updated_at=utcnow() - timedelta(days=10))
            )
            await s.commit()
    async with services.db.session() as s:
        await s.execute(
            update(MediaAsset)
            .where(MediaAsset.id == orphan.id)
            .values(created_at=utcnow() - timedelta(days=3))
        )
        await s.commit()

    n = await purge_media(services.db, services.store, now=utcnow(), retention_days=7)
    assert n == 2
    assert not await services.store.exists(published.storage_key)
    assert not await services.store.exists(orphan.storage_key)
    assert await services.store.exists(failed.storage_key)
    assert await services.store.exists(queued.storage_key)
    assert await purge_media(services.db, services.store, now=utcnow(), retention_days=7) == 0


async def test_purge_keeps_reel_cover_while_post_queued_and_uses_published_at(
    services: Services, tmp_path: Path
) -> None:
    acc = await add_account(services)
    video = await add_video(services, tmp_path)
    cover = await add_image(services, tmp_path, name="c.jpg", size=(1080, 1920))
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=PostFormat.REEL,
            media_ids=[video.id],
            mode=Mode.NOW,
            cover_media_id=cover.id,
        )
    )
    old = utcnow() - timedelta(days=10)
    async with services.db.session() as s:
        await s.execute(update(MediaAsset).values(created_at=old))
        await s.execute(update(Post).where(Post.id == post.id).values(updated_at=old))
        await s.commit()
    # in coda: la copertina resta anche se "vecchia"
    assert await purge_media(services.db, services.store, now=utcnow(), retention_days=7) == 0
    # pubblicato da 10 giorni, ma aggiornato ieri (statistiche): conta la pubblicazione
    async with services.db.session() as s:
        await s.execute(
            update(Post)
            .where(Post.id == post.id)
            .values(
                status=PostStatus.PUBLISHED,
                published_at=old,
                updated_at=utcnow() - timedelta(days=1),
            )
        )
        await s.commit()
    assert await purge_media(services.db, services.store, now=utcnow(), retention_days=7) == 2
    assert not await services.store.exists(cover.storage_key)
