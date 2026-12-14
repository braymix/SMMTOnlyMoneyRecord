"""Route pubblica dei media locali: `/media/<key>?exp=…&sig=…`.

È esente dal login perché Meta deve scaricare i file, ma richiede una firma HMAC valida e non
scaduta. Supporta HEAD e Range (FileResponse), che Meta usa per i video.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from app.media.store import LocalMediaStore, MediaStoreError

router = APIRouter()

_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


@router.api_route("/media/{key:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_media(
    request: Request,
    key: str,
    exp: str = Query(default=""),
    sig: str = Query(default=""),
) -> FileResponse:
    store = getattr(request.app.state, "media_store", None)
    if not isinstance(store, LocalMediaStore):
        raise HTTPException(status_code=404)
    if not store.verify(key, exp, sig):
        # Stessa risposta per firma errata, scaduta o chiave inesistente.
        raise HTTPException(status_code=403)
    try:
        path = store.path_for(key)
    except MediaStoreError:
        raise HTTPException(status_code=404) from None
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        path,
        media_type=_MIME.get(path.suffix.lower(), "application/octet-stream"),
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Robots-Tag": "noindex",
            # inline (non attachment): il media va visualizzato, non scaricato; il nome è
            # derivato dall'estensione già validata da safe_key.
            "Content-Disposition": f'inline; filename="media{path.suffix.lower()}"',
        },
    )
