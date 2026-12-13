"""Upload dei media: POST /uploads, ricontrollo sul cambio formato, ritaglio, anteprima."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.db.models import MediaAsset
from app.domain.enums import PostFormat
from app.media.validate import MediaValidationError
from app.services.container import Services
from app.services.media import validate_for_format
from app.web.deps import PROTECTED, ServicesDep
from app.web.i18n import detect_locale

router = APIRouter(dependencies=PROTECTED)
UPLOAD_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".mp4", ".mov"}


def asset_json(
    sv: Services, asset: MediaAsset, fmt: PostFormat | None, locale: str = "it"
) -> dict[str, Any]:
    from app.web.i18n import translate

    problems: list[str] = []
    warnings: list[str] = []
    if fmt is not None:
        try:
            warnings = validate_for_format(asset, fmt)
        except MediaValidationError as exc:
            problems = exc.problems
    ratio_problem = any(p.startswith("Proporzioni") for p in problems)
    problems = [translate(locale, p) for p in problems]
    warnings = [translate(locale, w) for w in warnings]
    return {
        "ratio_problem": ratio_problem,
        "id": asset.id,
        "kind": asset.kind.value,
        "name": asset.original_filename,
        "width": asset.width,
        "height": asset.height,
        "duration_s": asset.duration_s,
        "size": asset.size_bytes,
        "url": f"/uploads/{asset.id}/file",
        "converted": bool((asset.validation or {}).get("converted")),
        "problems": problems,
        "warnings": warnings,
    }


class _UploadTooLarge(Exception):
    """Il file supera max_upload_mb durante la copia su disco."""


@router.post("/uploads")
async def upload(
    request: Request,
    sv: ServicesDep,
    file: Annotated[UploadFile, File()],
    format: Annotated[str, Form()] = "",
) -> JSONResponse:
    max_bytes = sv.settings.max_upload_mb * 1024 * 1024
    name = Path(file.filename or "file").name
    suffix = Path(name).suffix.lower()
    if suffix not in UPLOAD_EXT:
        return JSONResponse(
            {"error": "Formato non supportato: usa JPG, PNG, WEBP, HEIC, MP4 o MOV"},
            status_code=415,
        )
    dest = sv.media.temp_path(suffix)

    def _copy() -> None:
        # Cap durante la copia (cintura, oltre al BodyLimitMiddleware): con
        # Transfer-Encoding: chunked il content-length manca e il body arriva a chunk.
        total = 0
        with dest.open("wb") as out:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise _UploadTooLarge
                out.write(chunk)

    sem: asyncio.Semaphore = request.app.state.upload_semaphore
    try:
        async with sem:
            await asyncio.to_thread(_copy)
    except _UploadTooLarge:
        dest.unlink(missing_ok=True)
        return JSONResponse(
            {"error": f"File troppo grande (massimo {sv.settings.max_upload_mb} MB)"},
            status_code=413,
        )
    try:
        asset = await sv.media.ingest(dest, name)
    except MediaValidationError as exc:
        return JSONResponse({"error": "; ".join(exc.problems)}, status_code=422)
    finally:
        await file.close()
    try:
        fmt = PostFormat(format) if format else None
    except ValueError:
        fmt = None
    return JSONResponse(asset_json(sv, asset, fmt, detect_locale(request)))


@router.get("/uploads/check")
async def check_media(
    request: Request, sv: ServicesDep, format: str, ids: str = ""
) -> JSONResponse:
    """Ricontrolla i media già caricati quando cambia il formato nel form."""
    try:
        fmt = PostFormat(format)
    except ValueError:
        raise HTTPException(400) from None
    out: list[dict[str, Any]] = []
    async with sv.db.session() as s:
        for raw in ids.split(","):
            if raw.strip().isdigit():
                asset = await s.get(MediaAsset, int(raw))
                if asset is not None:
                    out.append(asset_json(sv, asset, fmt, detect_locale(request)))
    return JSONResponse({"items": out})


@router.post("/uploads/{asset_id}/crop")
async def crop_upload(
    request: Request,
    sv: ServicesDep,
    asset_id: int,
    format: Annotated[str, Form()] = "",
) -> JSONResponse:
    """Ritaglia un'immagine al rapporto ammesso dal formato scelto; restituisce la nuova asset."""
    try:
        fmt = PostFormat(format)
    except ValueError:
        return JSONResponse({"error": "Formato non valido"}, status_code=422)
    try:
        asset = await sv.media.crop_image(asset_id, fmt)
    except MediaValidationError as exc:
        return JSONResponse({"error": "; ".join(exc.problems)}, status_code=422)
    return JSONResponse(asset_json(sv, asset, fmt, detect_locale(request)))


@router.get("/uploads/{media_id}/file")
async def media_file(sv: ServicesDep, media_id: int) -> Response:
    """Anteprima per l'interfaccia: redirect a un URL firmato di breve durata."""
    async with sv.db.session() as s:
        asset = await s.get(MediaAsset, media_id)
    if asset is None or asset.deleted_at is not None:
        raise HTTPException(404)
    url = sv.store.public_url(asset.storage_key, 3600)
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, max-age=600"})
