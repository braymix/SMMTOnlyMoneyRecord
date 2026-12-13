"""Media: acquisizione degli upload e validazione per formato.

Flusso:
  1. upload -> file temporaneo in /data/tmp
  2. `ingest`: immagine preparata (conversione solo se serve) o video analizzato
     (metadati salvati in `validation.probe`), poi salvata nello store -> MediaAsset
  3. alla creazione del post e PRIMA della pubblicazione: `validate_for_format`
     (proporzioni e limiti dipendono dal formato: feed, Reel, storia, carousel)
     + controllo che l'URL pubblico sia raggiungibile.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import CompoundSelect, func, or_, select, union

from app.db.models import MediaAsset, Post, PostMedia
from app.db.session import Database
from app.domain.enums import MediaKind, PostFormat, PostStatus
from app.logs import get_logger
from app.media.limits import MB, image_limits
from app.media.store import MediaStore, file_sha256
from app.media.validate import (
    MediaValidationError,
    VideoProbe,
    check_kind_for_format,
    check_public_url,
    check_ratio,
    check_video,
    crop_image,
    prepare_image,
    probe_video,
    target_ratio_for,
    video_mime,
)

log = get_logger("media")

VIDEO_EXT = {".mp4", ".mov", ".m4v"}


def kind_from_filename(filename: str) -> MediaKind:
    return MediaKind.VIDEO if Path(filename).suffix.lower() in VIDEO_EXT else MediaKind.IMAGE


class MediaService:
    def __init__(
        self,
        db: Database,
        store: MediaStore,
        *,
        tmp_dir: Path,
        max_upload_bytes: int,
        url_ttl_s: int = 86400,
    ) -> None:
        self._db = db
        self.store = store
        self._tmp = tmp_dir
        self._tmp.mkdir(parents=True, exist_ok=True)
        self._max = max_upload_bytes
        self._ttl = url_ttl_s

    def temp_path(self, suffix: str) -> Path:
        fd, name = tempfile.mkstemp(dir=self._tmp, suffix=suffix.lower())
        os.close(fd)
        return Path(name)

    async def ingest(self, src: Path, original_filename: str) -> MediaAsset:
        """Valida e archivia un file caricato. Il file sorgente viene cancellato alla fine."""
        try:
            size = (await asyncio.to_thread(src.stat)).st_size
            if size > self._max:
                raise MediaValidationError(
                    [f"File troppo grande: {size / MB:.0f} MB (massimo {self._max // MB} MB)"]
                )
            if size == 0:
                raise MediaValidationError(["File vuoto"])
            kind = kind_from_filename(original_filename)
            if kind is MediaKind.VIDEO:
                return await self._ingest_video(src, original_filename)
            return await self._ingest_image(src, original_filename)
        finally:
            await asyncio.to_thread(src.unlink, missing_ok=True)

    async def _ingest_image(self, src: Path, original: str) -> MediaAsset:
        work = Path(tempfile.mkdtemp(dir=self._tmp))
        try:
            # Limiti delle storie: niente vincolo di proporzioni qui, lo si controlla per formato.
            prep = await asyncio.to_thread(prepare_image, src, work, PostFormat.STORY)
            digest = await asyncio.to_thread(file_sha256, prep.path)
            existing = await self._find_by_hash(digest)
            if existing is not None:
                return existing
            stored = await self.store.put_file(prep.path, ext=".jpg", mime=prep.mime)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        asset = MediaAsset(
            kind=MediaKind.IMAGE,
            store=self.store.name,
            storage_key=stored.key,
            original_filename=original[:255],
            mime=prep.mime,
            size_bytes=stored.size_bytes,
            width=prep.width,
            height=prep.height,
            sha256=stored.sha256,
            validation={"converted": prep.converted, "notes": prep.notes},
        )
        return await self._save(asset)

    async def _ingest_video(self, src: Path, original: str) -> MediaAsset:
        ext = Path(original).suffix.lower()
        if ext == ".m4v":
            ext = ".mp4"
        mime = video_mime(Path(f"x{ext}"))
        probe = await asyncio.to_thread(probe_video, src)
        digest = await asyncio.to_thread(file_sha256, src)
        existing = await self._find_by_hash(digest)
        if existing is not None:
            return existing
        stored = await self.store.put_file(src, ext=ext, mime=mime)
        size = probe.display_size or (None, None)
        asset = MediaAsset(
            kind=MediaKind.VIDEO,
            store=self.store.name,
            storage_key=stored.key,
            original_filename=original[:255],
            mime=mime,
            size_bytes=stored.size_bytes,
            width=size[0],
            height=size[1],
            duration_s=probe.duration_s,
            codec=probe.video_codec,
            sha256=stored.sha256,
            validation={"probe": asdict(probe)},
        )
        return await self._save(asset)

    async def _find_by_hash(self, digest: str) -> MediaAsset | None:
        async with self._db.session() as s:
            return (
                (
                    await s.execute(
                        select(MediaAsset).where(
                            MediaAsset.sha256 == digest,
                            MediaAsset.deleted_at.is_(None),
                            MediaAsset.store == self.store.name,
                        )
                    )
                )
                .scalars()
                .first()
            )

    async def _save(self, asset: MediaAsset) -> MediaAsset:
        async with self._db.session() as s:
            s.add(asset)
            await s.commit()
        log.info("media_ingested", media_id=asset.id, kind=asset.kind.value, size=asset.size_bytes)
        return asset

    # --- ritaglio proporzioni ---------------------------------------------------------------

    async def crop_image(self, asset_id: int, fmt: PostFormat) -> MediaAsset:
        """Ritaglia (al centro) un'immagine al rapporto ammesso dal formato; nuova asset."""
        async with self._db.session() as s:
            asset = await s.get(MediaAsset, asset_id)
        if asset is None or asset.deleted_at is not None:
            raise MediaValidationError(["Media non trovato"])
        if asset.kind is not MediaKind.IMAGE:
            raise MediaValidationError(["Si può ritagliare solo un'immagine (i video no)"])
        limits = image_limits(fmt)
        target = target_ratio_for(asset.width or 0, asset.height or 0, limits)
        if target is None:
            raise MediaValidationError(
                ["Le proporzioni sono già entro i limiti per questo formato"]
            )
        work = Path(tempfile.mkdtemp(dir=self._tmp))
        try:
            src = await self.store.get_file(asset.storage_key, work)
            prep = await asyncio.to_thread(crop_image, src, work, fmt, target)
            stored = await self.store.put_file(prep.path, ext=".jpg", mime=prep.mime)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        cropped = MediaAsset(
            kind=MediaKind.IMAGE,
            store=self.store.name,
            storage_key=stored.key,
            original_filename=asset.original_filename,
            mime=prep.mime,
            size_bytes=stored.size_bytes,
            width=prep.width,
            height=prep.height,
            sha256=stored.sha256,
            validation={
                "converted": True,
                "notes": prep.notes,
                "cropped_from": asset.id,
            },
        )
        return await self._save(cropped)

    # --- validazione per formato ----------------------------------------------------------

    def public_url(self, asset: MediaAsset) -> str:
        return self.store.public_url(asset.storage_key, self._ttl)

    async def check_reachable(self, http: httpx.AsyncClient, asset: MediaAsset) -> None:
        if asset.deleted_at is not None or not await self.store.exists(asset.storage_key):
            raise MediaValidationError(
                [f"Il file {asset.original_filename or asset.id} non c'è più"]
            )
        await check_public_url(http, self.public_url(asset), asset.kind)


def validate_for_format(asset: MediaAsset, fmt: PostFormat) -> list[str]:
    """Controlla un media già archiviato per un formato. Restituisce gli avvisi."""
    check_kind_for_format(asset.kind, fmt)
    if asset.kind is MediaKind.IMAGE:
        if asset.width and asset.height:
            problem = check_ratio(asset.width, asset.height, image_limits(fmt))
            if problem:
                raise MediaValidationError([problem])
        return []
    raw = (asset.validation or {}).get("probe")
    if not raw:
        raise MediaValidationError(["Metadati del video mancanti: ricarica il file"])
    probe = VideoProbe(**raw)
    return check_video(probe, asset.size_bytes, fmt).warnings


async def purge_media(
    db: Database,
    store: MediaStore,
    *,
    now: datetime,
    retention_days: int,
    orphan_days: int = 2,
) -> int:
    """Cancella i file non più necessari (il disco del server è condiviso).

    - media usati solo da post `published`/`cancelled` aggiornati da più di `retention_days`;
    - media caricati e mai usati in un post da più di `orphan_days`.
    I media di post `failed`, `draft` o in coda restano (si possono ancora riprovare).
    """
    keep_statuses = (
        PostStatus.DRAFT,
        PostStatus.SCHEDULED,
        PostStatus.PUBLISHING,
        PostStatus.FAILED,
    )
    old = now - timedelta(days=retention_days)
    orphan_cutoff = now - timedelta(days=orphan_days)
    async with db.session() as s:
        # published_at e non updated_at: l'aggiornamento delle statistiche tocca il post
        # ma non deve allungare la vita dei file.
        keep = or_(
            Post.status.in_(keep_statuses),
            func.coalesce(Post.published_at, Post.updated_at) > old,
        )
        in_use: CompoundSelect[tuple[int]] = union(
            select(PostMedia.media_asset_id).join(Post).where(keep),
            select(Post.cover_media_id).where(keep, Post.cover_media_id.is_not(None)),
        )
        linked: CompoundSelect[tuple[int]] = union(
            select(PostMedia.media_asset_id),
            select(Post.cover_media_id).where(Post.cover_media_id.is_not(None)),
        )
        candidates = (
            (
                await s.execute(
                    select(MediaAsset).where(
                        MediaAsset.deleted_at.is_(None),
                        MediaAsset.id.not_in(in_use),
                        or_(MediaAsset.id.in_(linked), MediaAsset.created_at < orphan_cutoff),
                    )
                )
            )
            .scalars()
            .all()
        )
        for asset in candidates:
            await store.delete(asset.storage_key)
            asset.deleted_at = now
        await s.commit()
    if candidates:
        log.info("media_purged", count=len(candidates))
    return len(candidates)
