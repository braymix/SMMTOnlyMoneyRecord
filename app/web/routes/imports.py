"""Import di un calendario CSV/YAML dall'interfaccia: anteprima, poi conferma.

Dal web sono ammessi solo media come URL https (niente percorsi sul server). Il contenuto del
file resta in un file temporaneo tra anteprima e conferma, legato alla sessione.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from app.services.container import Services
from app.services.importer import Importer, ImportFormatError
from app.web.deps import PROTECTED, ServicesDep
from app.web.security import flash
from app.web.templating import render

router = APIRouter(dependencies=PROTECTED)
MAX_IMPORT_BYTES = 1024 * 1024
SESSION_IMPORT = "import_token"


def _importer(sv: Services) -> Importer:
    return Importer(
        sv.db,
        sv.posts,
        sv.media,
        sv.http,
        default_timezone=sv.settings.default_timezone,
        allow_local_paths=False,
    )


def _stash_path(sv: Services, token: str) -> Path:
    return Path(sv.settings.data_dir) / "tmp" / f"import-{token}.txt"


def _kind(filename: str) -> str:
    return "csv" if filename.lower().endswith(".csv") else "yaml"


@router.get("/import")
async def import_form(request: Request) -> Response:
    return render(request, "import.html", {})


@router.post("/import/preview")
async def preview(
    request: Request,
    sv: ServicesDep,
    file: Annotated[UploadFile | None, File()] = None,
    content: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "yaml",
) -> Response:
    if file is not None and file.filename:
        raw = await file.read(MAX_IMPORT_BYTES + 1)
        kind = _kind(file.filename)
    else:
        raw = content.encode()
    if len(raw) > MAX_IMPORT_BYTES:
        return render(
            request, "import.html", {"error": "File troppo grande (massimo 1 MB)"}, status_code=413
        )
    try:
        text = raw.decode("utf-8-sig")
        plan = await _importer(sv).plan(text, kind)
    except UnicodeDecodeError:
        return render(
            request, "import.html", {"error": "Il file deve essere in UTF-8"}, status_code=422
        )
    except ImportFormatError as exc:
        return render(
            request, "import.html", {"error": str(exc), "content": content}, status_code=422
        )
    token = ""
    if plan.ok:
        token = secrets.token_urlsafe(16)
        path = _stash_path(sv, token)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{kind}\n{text}", encoding="utf-8")
        request.session[SESSION_IMPORT] = token
    return render(request, "import.html", {"plan": plan, "token": token, "content": content})


@router.post("/import/apply")
async def apply(request: Request, sv: ServicesDep, token: Annotated[str, Form()] = "") -> Response:
    expected = request.session.pop(SESSION_IMPORT, None)
    if not token or token != expected or not token.replace("-", "").replace("_", "").isalnum():
        flash(request, "Anteprima scaduta: ricarica il file", "error")
        return RedirectResponse("/import", status_code=303)
    path = _stash_path(sv, token)
    try:
        kind, _, text = path.read_text(encoding="utf-8").partition("\n")
    except FileNotFoundError:
        flash(request, "Anteprima scaduta: ricarica il file", "error")
        return RedirectResponse("/import", status_code=303)
    finally:
        path.unlink(missing_ok=True)
    importer = _importer(sv)
    try:
        plan = await importer.plan(text, kind)
        result = await importer.apply(plan)
    except ImportFormatError as exc:
        return render(request, "import.html", {"error": str(exc)}, status_code=422)
    sv.scheduler.wake()
    flash(request, "Importati {n} post", n=len(result.created_post_ids))
    return RedirectResponse("/posts?status=scheduled", status_code=303)
