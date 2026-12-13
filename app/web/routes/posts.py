"""Post: elenco, calendario, nuovo, dettaglio, modifica, azioni; upload dei media."""

from __future__ import annotations

import asyncio
import calendar as cal
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.models import Account, Event, MediaAsset, Post, PublishAttempt
from app.domain.enums import AccountStatus, PostFormat, PostStatus
from app.domain.state import is_cancellable, is_editable
from app.domain.timeutil import (
    NonExistentTimeError,
    local_day_bounds_utc,
    parse_local,
    utc_to_local,
    utcnow,
)
from app.logs import get_logger
from app.media.validate import MediaValidationError
from app.meta.options import TRIAL_STRATEGIES, UserTag, parse_usernames, tags_from_json
from app.services.container import Services
from app.services.media import validate_for_format
from app.services.posts import Mode, PostError, PostInput, load_options
from app.web.deps import PROTECTED, ServicesDep
from app.web.i18n import detect_locale
from app.web.security import flash, verify_csrf
from app.web.templating import render

log = get_logger("web.posts")
router = APIRouter(dependencies=PROTECTED)
PAGE = 30
UPLOAD_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".mp4", ".mov"}


# --- form -----------------------------------------------------------------------------------


@dataclass
class PostForm:
    """Valori del form così come inviati: servono per ri-mostrare il form dopo un errore."""

    account_ids: list[int] = field(default_factory=list)
    format: str = PostFormat.PHOTO.value
    media_ids: list[int] = field(default_factory=list)
    caption: str = ""
    mode: str = Mode.SCHEDULE.value
    date: str = ""
    time: str = ""
    dry_run: bool = False
    is_ai_generated: bool = False
    share_to_feed: bool = True
    # opzioni Instagram (item_tags/alt_texts allineati a media_ids)
    item_tags: list[str] = field(default_factory=list)
    alt_texts: list[str] = field(default_factory=list)
    collaborators: str = ""
    first_comment: str = ""
    comments_disabled: bool = False
    cover_media_id: str = ""
    thumb_offset_s: str = ""
    audio_name: str = ""
    trial_strategy: str = ""

    def item_tags_at(self, i: int) -> str:
        return self.item_tags[i] if i < len(self.item_tags) else "[]"

    def alt_text_at(self, i: int) -> str:
        return self.alt_texts[i] if i < len(self.alt_texts) else ""


def _parse_tags(raw: str) -> list[UserTag]:
    try:
        return tags_from_json(json.loads(raw or "[]"))
    except (ValueError, TypeError):
        return []


def form_dependency(
    account_ids: Annotated[list[int] | None, Form()] = None,
    format: Annotated[str, Form()] = PostFormat.PHOTO.value,
    media_ids: Annotated[list[int] | None, Form()] = None,
    caption: Annotated[str, Form()] = "",
    mode: Annotated[str, Form()] = Mode.SCHEDULE.value,
    date: Annotated[str, Form()] = "",
    time: Annotated[str, Form()] = "",
    dry_run: Annotated[bool, Form()] = False,
    is_ai_generated: Annotated[bool, Form()] = False,
    share_to_feed: Annotated[bool, Form()] = False,
    item_tags: Annotated[list[str] | None, Form()] = None,
    alt_texts: Annotated[list[str] | None, Form()] = None,
    collaborators: Annotated[str, Form()] = "",
    first_comment: Annotated[str, Form()] = "",
    comments_disabled: Annotated[bool, Form()] = False,
    cover_media_id: Annotated[str, Form()] = "",
    thumb_offset_s: Annotated[str, Form()] = "",
    audio_name: Annotated[str, Form()] = "",
    trial_strategy: Annotated[str, Form()] = "",
) -> PostForm:
    return PostForm(
        account_ids=account_ids or [],
        format=format,
        media_ids=media_ids or [],
        caption=caption.replace("\r\n", "\n"),
        mode=mode,
        date=date.strip(),
        time=time.strip(),
        dry_run=dry_run,
        is_ai_generated=is_ai_generated,
        share_to_feed=share_to_feed,
        item_tags=item_tags or [],
        alt_texts=[a.replace("\r\n", "\n") for a in alt_texts or []],
        collaborators=collaborators.strip(),
        first_comment=first_comment.replace("\r\n", "\n").strip(),
        comments_disabled=comments_disabled,
        cover_media_id=cover_media_id.strip(),
        thumb_offset_s=thumb_offset_s.strip().replace(",", "."),
        audio_name=audio_name.strip(),
        trial_strategy=trial_strategy.strip(),
    )


FormDep = Annotated[PostForm, Depends(form_dependency)]


def to_input(form: PostForm, tz: str) -> tuple[PostInput, list[str]]:
    problems: list[str] = []
    notes: list[str] = []
    try:
        fmt = PostFormat(form.format)
    except ValueError:
        problems.append("Formato non valido")
        fmt = PostFormat.PHOTO
    try:
        mode = Mode(form.mode)
    except ValueError:
        problems.append("Scelta non valida")
        mode = Mode.SCHEDULE
    when: datetime | None = None
    if form.date and form.time:
        try:
            conv = parse_local(f"{form.date} {form.time}", tz)
            when = conv.utc
            if conv.ambiguous:
                notes.append(
                    "L'orario cade nell'ora del cambio all'ora solare: è stato usato il primo "
                    "dei due (ora legale)."
                )
        except NonExistentTimeError as exc:
            problems.append(str(exc))
        except ValueError:
            problems.append("Data o ora non valida")
    elif mode is Mode.SCHEDULE and (form.date or form.time):
        problems.append("Indica sia la data sia l'ora")
    reel = fmt is PostFormat.REEL
    thumb_ms: int | None = None
    if reel and form.thumb_offset_s:
        try:
            thumb_ms = round(float(form.thumb_offset_s) * 1000)
        except ValueError:
            problems.append("Secondo del fotogramma di copertina non valido")
    cover_id = int(form.cover_media_id) if reel and form.cover_media_id.isdigit() else None
    trial = form.trial_strategy if reel and form.trial_strategy else None
    if trial is not None and trial not in TRIAL_STRATEGIES:
        problems.append("Modalità del reel di prova non valida")
    if problems:
        raise PostError(problems)
    data = PostInput(
        account_ids=form.account_ids,
        format=fmt,
        media_ids=form.media_ids,
        caption=form.caption,
        scheduled_at=when,
        mode=mode,
        dry_run=form.dry_run,
        is_ai_generated=form.is_ai_generated,
        share_to_feed=form.share_to_feed if fmt is PostFormat.REEL else True,
        item_tags=[_parse_tags(form.item_tags_at(i)) for i in range(len(form.media_ids))],
        alt_texts=[form.alt_text_at(i) for i in range(len(form.media_ids))],
        collaborators=parse_usernames(form.collaborators) if fmt is not PostFormat.STORY else [],
        first_comment=form.first_comment if fmt is not PostFormat.STORY else "",
        comments_disabled=form.comments_disabled and fmt is not PostFormat.STORY,
        cover_media_id=cover_id,
        thumb_offset_ms=thumb_ms if cover_id is None else None,
        audio_name=form.audio_name if reel else "",
        trial_strategy=trial,
    )
    return data, notes


def form_from_post(post: Post, tz: str) -> PostForm:
    local = utc_to_local(post.scheduled_at, tz) if post.scheduled_at else None
    return PostForm(
        account_ids=[post.account_id],
        format=post.format.value,
        media_ids=[link.media_asset_id for link in post.media_links],
        caption=post.caption,
        mode=Mode.DRAFT.value if post.status is PostStatus.DRAFT else Mode.SCHEDULE.value,
        date=local.strftime("%Y-%m-%d") if local else "",
        time=local.strftime("%H:%M") if local else "",
        dry_run=post.dry_run,
        is_ai_generated=post.is_ai_generated,
        share_to_feed=post.share_to_feed,
        item_tags=[json.dumps(link.user_tags or []) for link in post.media_links],
        alt_texts=[link.alt_text for link in post.media_links],
        collaborators=", ".join(post.collaborators or []),
        first_comment=post.first_comment,
        comments_disabled=post.comments_disabled,
        cover_media_id=str(post.cover_media_id or ""),
        thumb_offset_s=(
            f"{post.thumb_offset_ms / 1000:g}" if post.thumb_offset_ms is not None else ""
        ),
        audio_name=post.audio_name,
        trial_strategy=post.trial_strategy or "",
    )


async def _form_context(sv: Services, form: PostForm) -> dict[str, Any]:
    async with sv.db.session() as s:
        accounts = (
            (
                await s.execute(
                    select(Account)
                    .where(Account.status != AccountStatus.DISABLED)
                    .order_by(Account.name)
                )
            )
            .scalars()
            .all()
        )
        # (asset, tag JSON, alt text): gli indici del form restano allineati ai media.
        items: list[tuple[MediaAsset, str, str]] = []
        for i, mid in enumerate(form.media_ids):
            asset = await s.get(MediaAsset, mid)
            if asset is not None and asset.deleted_at is None:
                tags = [t.as_json() for t in _parse_tags(form.item_tags_at(i))]
                items.append((asset, json.dumps(tags), form.alt_text_at(i)))
        cover = None
        if form.cover_media_id.isdigit():
            cover = await s.get(MediaAsset, int(form.cover_media_id))
            if cover is not None and cover.deleted_at is not None:
                cover = None
    return {
        "form": form,
        "accounts": accounts,
        "media_items": items,
        "cover": cover,
        "formats": list(PostFormat),
        "trial_strategies": TRIAL_STRATEGIES,
    }


def _go(request: Request, url: str) -> Response:
    """Redirect che funziona sia con un form normale sia con HTMX."""
    if request.headers.get("hx-request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


# --- elenco e calendario ------------------------------------------------------------------


@router.get("/posts")
async def list_posts(
    request: Request,
    sv: ServicesDep,
    status: str = "",
    account: str = "",
    page: int = 1,
) -> Response:
    page = max(page, 1)
    account_id = int(account) if account.isdigit() else None
    q = select(Post).options(*load_options())
    if status in PostStatus.__members__.values():
        st = PostStatus(status)
        q = q.where(Post.status == st)
        q = q.order_by(
            Post.published_at.desc() if st is PostStatus.PUBLISHED else Post.scheduled_at
        )
    else:
        q = q.order_by(Post.created_at.desc())
    if account_id:
        q = q.where(Post.account_id == account_id)
    async with sv.db.session() as s:
        rows = (await s.execute(q.offset((page - 1) * PAGE).limit(PAGE + 1))).scalars().all()
        accounts = (await s.execute(select(Account).order_by(Account.name))).scalars().all()
    return render(
        request,
        "posts.html",
        {
            "posts": rows[:PAGE],
            "has_more": len(rows) > PAGE,
            "page": page,
            "status": status,
            "account": account_id,
            "accounts": accounts,
        },
    )


def _month(value: str, tz: str) -> date:
    try:
        y, m = value.split("-")
        return date(int(y), int(m), 1)
    except ValueError:
        today = utc_to_local(utcnow(), tz).date()
        return today.replace(day=1)


@router.get("/calendar")
async def calendar_view(request: Request, sv: ServicesDep, month: str = "") -> Response:
    tz = sv.settings.default_timezone
    first = _month(month, tz)
    days_in_month = cal.monthrange(first.year, first.month)[1]
    last = first.replace(day=days_in_month)
    start_utc, _ = local_day_bounds_utc(first, tz)
    _, end_utc = local_day_bounds_utc(last, tz)
    when = func.coalesce(Post.published_at, Post.scheduled_at)
    async with sv.db.session() as s:
        posts = (
            (
                await s.execute(
                    select(Post)
                    .options(selectinload(Post.account))
                    .where(when >= start_utc, when < end_utc, Post.status != PostStatus.CANCELLED)
                    .order_by(when)
                )
            )
            .scalars()
            .all()
        )
    by_day: dict[date, list[Post]] = {}
    for p in posts:
        moment = p.published_at or p.scheduled_at
        assert moment is not None
        by_day.setdefault(utc_to_local(moment, tz).date(), []).append(p)
    # Griglia lun-dom, con i giorni del mese prima/dopo vuoti.
    lead = first.weekday()
    cells: list[date | None] = [None] * lead + [
        first + timedelta(days=i) for i in range(days_in_month)
    ]
    cells += [None] * (-len(cells) % 7)
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = last + timedelta(days=1)
    return render(
        request,
        "calendar.html",
        {
            "first": first,
            "weeks": [cells[i : i + 7] for i in range(0, len(cells), 7)],
            "by_day": by_day,
            "agenda": sorted(by_day.items()),
            "today": utc_to_local(utcnow(), tz).date(),
            "prev": prev_month.strftime("%Y-%m"),
            "next": next_month.strftime("%Y-%m"),
        },
    )


# --- nuovo / modifica ---------------------------------------------------------------------


@router.get("/posts/new")
async def new_post(request: Request, sv: ServicesDep, date: str = "") -> Response:
    form = PostForm(date=date, time="18:00" if date else "")
    return render(request, "post_form.html", {**await _form_context(sv, form), "post": None})


@router.post("/posts")
async def create_post(request: Request, sv: ServicesDep, form: FormDep) -> Response:
    try:
        data, notes = to_input(form, sv.settings.default_timezone)
        posts = await sv.posts.create(data)
    except PostError as exc:
        ctx = await _form_context(sv, form)
        return render(
            request,
            "post_form.html",
            {**ctx, "post": None, "problems": exc.problems},
            status_code=422,
        )
    for note in [*notes, *data.warnings]:
        flash(request, note, "warn")
    n = len(posts)
    if data.mode is Mode.NOW:
        sv.scheduler.wake()
        flash(
            request, "Pubblicazione avviata" if n == 1 else f"Pubblicazione avviata su {n} account"
        )
    elif data.mode is Mode.DRAFT:
        flash(request, "Bozza salvata" if n == 1 else "Bozze salvate: {n}", n=n)
    else:
        flash(request, "Post programmato" if n == 1 else "Post programmato su {n} account", n=n)
    return _go(request, f"/posts/{posts[0].id}" if n == 1 else "/posts?status=")


@router.get("/posts/{post_id}")
async def post_detail(request: Request, sv: ServicesDep, post_id: int) -> Response:
    async with sv.db.session() as s:
        post = (
            await s.execute(select(Post).options(*load_options()).where(Post.id == post_id))
        ).scalar_one_or_none()
        if post is None:
            raise HTTPException(404)
        attempts = (
            (
                await s.execute(
                    select(PublishAttempt)
                    .where(PublishAttempt.post_id == post_id)
                    .order_by(PublishAttempt.started_at.desc())
                )
            )
            .scalars()
            .all()
        )
        events = (
            (
                await s.execute(
                    select(Event)
                    .where(Event.post_id == post_id)
                    .order_by(Event.ts.desc(), Event.id.desc())
                    .limit(30)
                )
            )
            .scalars()
            .all()
        )
        siblings = (
            (
                await s.execute(
                    select(Post)
                    .options(selectinload(Post.account))
                    .where(Post.batch_id == post.batch_id, Post.id != post.id)
                )
            )
            .scalars()
            .all()
        )
    ctx = {
        "post": post,
        "attempts": attempts,
        "events": events,
        "siblings": siblings,
        "editable": is_editable(post.status),
        "cancellable": is_cancellable(post.status),
    }
    if request.headers.get("hx-target") == "post-status":
        return render(request, "partials/post_status.html", ctx)
    return render(request, "post_detail.html", ctx)


@router.get("/posts/{post_id}/edit")
async def edit_post(request: Request, sv: ServicesDep, post_id: int) -> Response:
    post = await sv.posts.get(post_id)
    if post is None:
        raise HTTPException(404)
    if not is_editable(post.status):
        flash(request, "Questo post non è più modificabile", "error")
        return RedirectResponse(f"/posts/{post_id}", status_code=303)
    form = form_from_post(post, sv.settings.default_timezone)
    return render(request, "post_form.html", {**await _form_context(sv, form), "post": post})


@router.post("/posts/{post_id}")
async def update_post(request: Request, sv: ServicesDep, post_id: int, form: FormDep) -> Response:
    post = await sv.posts.get(post_id)
    if post is None:
        raise HTTPException(404)
    try:
        data, notes = to_input(form, sv.settings.default_timezone)
        await sv.posts.update(post_id, data)
    except PostError as exc:
        form.account_ids = [post.account_id]
        ctx = await _form_context(sv, form)
        return render(
            request,
            "post_form.html",
            {**ctx, "post": post, "problems": exc.problems},
            status_code=422,
        )
    for note in [*notes, *data.warnings]:
        flash(request, note, "warn")
    if data.mode is Mode.NOW:
        sv.scheduler.wake()
    flash(request, "Modifiche salvate")
    return _go(request, f"/posts/{post_id}")


# --- azioni ---------------------------------------------------------------------------------


async def _action(request: Request, sv: Services, post_id: int, name: str) -> Response:
    try:
        if name == "cancel":
            await sv.posts.cancel(post_id)
            flash(request, "Post annullato")
        elif name == "retry":
            await sv.posts.retry(post_id)
            sv.scheduler.wake()
            flash(request, "Nuovo tentativo avviato")
        else:
            await sv.posts.publish_now(post_id)
            sv.scheduler.wake()
            flash(request, "Pubblicazione avviata")
    except PostError as exc:
        if "inesistente" in str(exc):
            raise HTTPException(404) from exc
        flash(request, str(exc), "error")
    return _go(request, f"/posts/{post_id}")


@router.post("/posts/{post_id}/cancel")
async def cancel_post(request: Request, sv: ServicesDep, post_id: int) -> Response:
    return await _action(request, sv, post_id, "cancel")


@router.post("/posts/{post_id}/retry")
async def retry_post(request: Request, sv: ServicesDep, post_id: int) -> Response:
    return await _action(request, sv, post_id, "retry")


@router.post("/posts/{post_id}/publish-now")
async def publish_now(request: Request, sv: ServicesDep, post_id: int) -> Response:
    return await _action(request, sv, post_id, "now")


@router.post("/posts/{post_id}/insights")
async def refresh_insights(request: Request, sv: ServicesDep, post_id: int) -> Response:
    """Aggiornamento manuale delle statistiche (risponde col partial per HTMX)."""
    post = await sv.posts.get(post_id)
    if post is None:
        raise HTTPException(404)
    if post.status is PostStatus.PUBLISHED and post.ig_media_id and not post.dry_run:
        await sv.engagement.refresh_insights(post_id)
        post = await sv.posts.get(post_id)
    if request.headers.get("hx-request") != "true":
        return RedirectResponse(f"/posts/{post_id}", status_code=303)
    return render(request, "partials/insights.html", {"post": post})


# --- upload ---------------------------------------------------------------------------------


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


@router.post("/uploads/{asset_id}/crop", dependencies=[Depends(verify_csrf)])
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
