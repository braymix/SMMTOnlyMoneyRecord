"""Import di un calendario da CSV o YAML.

Due fasi:
  1. `plan`  : legge il file, controlla ogni riga (account, formato, orario, media) e produce
               un report riga per riga. Nessun effetto collaterale.
  2. `apply` : scarica/acquisisce i media e crea i post. Tutto o niente: se un media fallisce,
               nessun post viene creato e i file già acquisiti restano orfani (li pulisce il job).

YAML:
    timezone: Europe/Rome          # facoltativo
    posts:
      - account: gruppo            # nome, @username o ig_user_id (anche lista per più account)
        format: reel               # photo | carousel | reel | story
        at: 2026-12-24 18:30       # ora locale
        caption: "..."
        media: [teaser.mp4]        # path relativi al file, oppure URL https
        dry_run: false
        is_ai_generated: false
        share_to_feed: true
        collaborators: [amico1, amico2]   # post condiviso, max 3 (non per le storie)
        first_comment: "#hashtag ..."     # pubblicato subito dopo il post
        comments_disabled: false
        tags:                      # persone taggate: una lista per ogni media, nell'ordine
          - ["@mario", {username: lucia, x: 0.3, y: 0.6}]
        # con un solo media basta una lista semplice: tags: ["@mario", "@lucia"]
        # foto del feed senza x/y: tag al centro della foto

CSV: account,format,scheduled_at,caption,media,dry_run,is_ai_generated,share_to_feed,
     collaborators,first_comment,comments_disabled
     (più account separati da ';', più media separati da '|', collaboratori da ';').
     I tag delle persone si indicano solo nel YAML.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

from app.db.session import Database
from app.domain.enums import PostFormat
from app.domain.timeutil import NonExistentTimeError, parse_local, utcnow
from app.media.validate import MediaValidationError
from app.meta.options import (
    ItemOptions,
    PostOptions,
    UserTag,
    check_options,
    parse_usernames,
    tags_from_json,
    tags_need_position,
)
from app.net import UnsafeUrlError, ensure_public_https, guard_public_resolution
from app.services.accounts import find_account
from app.services.media import MediaService, kind_from_filename
from app.services.posts import Mode, PostError, PostInput, PostService

MAX_ROWS = 500
# Cap dei download remoti: derivato dal limite reale di upload (un file più grande
# verrebbe comunque rifiutato da MediaService.ingest, meglio non scaricarlo).


class ImportFormatError(ValueError):
    pass


@dataclass
class RowPlan:
    line: int
    account_refs: list[str]
    account_ids: list[int] = field(default_factory=list)
    format: PostFormat | None = None
    scheduled_at: datetime | None = None
    caption: str = ""
    media: list[str] = field(default_factory=list)
    dry_run: bool = False
    is_ai_generated: bool = False
    share_to_feed: bool = True
    collaborators: list[str] = field(default_factory=list)
    first_comment: str = ""
    comments_disabled: bool = False
    user_tags: list[list[UserTag]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class ImportPlan:
    rows: list[RowPlan]
    base_dir: Path | None = None

    @property
    def ok(self) -> bool:
        return bool(self.rows) and all(r.ok for r in self.rows)

    @property
    def valid_rows(self) -> list[RowPlan]:
        return [r for r in self.rows if r.ok]


@dataclass
class ImportResult:
    created_post_ids: list[int]


def _bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "si", "sì", "yes", "y", "x"}


def _list(value: Any, sep: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).split(sep) if p.strip()]


def _tags(value: Any, n_media: int) -> list[list[UserTag]]:
    """`tags` del YAML -> una lista di tag per ogni media."""
    if not value:
        return []
    if not isinstance(value, list):
        raise ValueError("«tags» deve essere una lista")
    flat = all(not isinstance(v, list) for v in value)
    groups = [value] if flat and n_media <= 1 else value
    if flat and n_media > 1:
        raise ValueError("con più media «tags» va indicato come una lista per ogni media")
    out: list[list[UserTag]] = []
    for group in groups:
        items = group if isinstance(group, list) else [group]
        raw = [{"username": v} if isinstance(v, str) else v for v in items]
        out.append(tags_from_json(raw))
    if len(out) > n_media:
        raise ValueError(f"tag indicati per {len(out)} media, ma i media sono {n_media}")
    return out


def _check_row_options(row: RowPlan, fmt: PostFormat) -> None:
    """Controlla tag/collaboratori/commenti senza scaricare i media (tipo dal nome del file)."""
    kinds = [kind_from_filename(urlsplit(r).path or r) for r in row.media]
    for i, tags in enumerate(row.user_tags):
        if not tags_need_position(fmt, kinds[i]):
            continue
        fixed = [
            t if t.x is not None and t.y is not None else UserTag(t.username, 0.5, 0.5)
            for t in tags
        ]
        if fixed != tags:
            row.warnings.append(f"media {i + 1}: tag senza posizione messi al centro della foto")
        row.user_tags[i] = fixed
    items = [
        ItemOptions(kind, tuple(row.user_tags[i]) if i < len(row.user_tags) else ())
        for i, kind in enumerate(kinds)
    ]
    opts = PostOptions(
        collaborators=tuple(row.collaborators),
        first_comment=row.first_comment,
        comments_disabled=row.comments_disabled,
    )
    row.errors += check_options(fmt, items, opts)


def parse_records(content: str, kind: str) -> tuple[list[dict[str, Any]], str | None]:
    """Restituisce (righe, timezone del file)."""
    kind = kind.lower().lstrip(".")
    if kind in {"yaml", "yml"}:
        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise ImportFormatError(f"YAML non valido: {exc}") from None
        if isinstance(data, list):
            return [dict(r) for r in data if isinstance(r, dict)], None
        if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
            raise ImportFormatError("Il YAML deve contenere una lista `posts:`")
        rows = [r for r in data["posts"] if isinstance(r, dict)]
        if len(rows) != len(data["posts"]):
            raise ImportFormatError("Ogni elemento di `posts` deve essere un oggetto")
        tz = data.get("timezone")
        return rows, str(tz) if tz else None
    if kind == "csv":
        sample = content[:2048]
        try:
            dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(content), dialect=dialect)
        if not reader.fieldnames or "account" not in [f.strip() for f in reader.fieldnames]:
            raise ImportFormatError("Il CSV deve avere un'intestazione con almeno `account`")
        return [{(k or "").strip(): v for k, v in row.items()} for row in reader], None
    raise ImportFormatError("Formato non supportato: usa .csv, .yaml o .yml")


class Importer:
    def __init__(
        self,
        db: Database,
        posts: PostService,
        media: MediaService,
        http: httpx.AsyncClient,
        *,
        default_timezone: str = "Europe/Rome",
        allow_local_paths: bool = False,
    ) -> None:
        self._db = db
        self._posts = posts
        self._media = media
        self._http = http
        self._tz = default_timezone
        self._allow_local = allow_local_paths

    async def plan(self, content: str, kind: str, base_dir: Path | None = None) -> ImportPlan:
        records, file_tz = parse_records(content, kind)
        if not records:
            raise ImportFormatError("Il file non contiene righe")
        if len(records) > MAX_ROWS:
            raise ImportFormatError(f"Troppe righe ({len(records)}): massimo {MAX_ROWS}")
        tz = file_tz or self._tz
        rows: list[RowPlan] = []
        line_offset = 2 if kind.lower().lstrip(".") == "csv" else 1
        async with self._db.session() as s:
            for i, rec in enumerate(records):
                row = RowPlan(line=i + line_offset, account_refs=_list(rec.get("account"), ";"))
                if not row.account_refs:
                    row.errors.append("account mancante")
                for ref in row.account_refs:
                    acc = await find_account(s, ref)
                    if acc is None:
                        row.errors.append(f"account «{ref}» non trovato")
                    else:
                        row.account_ids.append(acc.id)
                fmt_raw = str(rec.get("format") or "").strip().lower()
                try:
                    row.format = PostFormat(fmt_raw)
                except ValueError:
                    row.errors.append(
                        f"formato «{fmt_raw}» non valido (photo, carousel, reel, story)"
                    )
                when_raw = rec.get("at") or rec.get("scheduled_at")
                if not when_raw:
                    row.errors.append("data e ora mancanti")
                else:
                    try:
                        conv = parse_local(str(when_raw), tz)
                        row.scheduled_at = conv.utc
                        if conv.ambiguous:
                            row.warnings.append(
                                "orario ambiguo (cambio ora): usata la prima occorrenza"
                            )
                        if conv.utc < utcnow():
                            row.errors.append("data nel passato")
                    except (NonExistentTimeError, ValueError) as exc:
                        row.errors.append(str(exc))
                row.caption = str(rec.get("caption") or "")
                row.media = _list(rec.get("media"), "|")
                if not row.media:
                    row.errors.append("nessun media indicato")
                for ref in row.media:
                    problem = self._check_media_ref(ref, base_dir)
                    if problem:
                        row.errors.append(problem)
                row.dry_run = _bool(rec.get("dry_run"), False)
                row.is_ai_generated = _bool(rec.get("is_ai_generated"), False)
                row.share_to_feed = _bool(rec.get("share_to_feed"), True)
                row.collaborators = parse_usernames(_list(rec.get("collaborators"), ";"))
                row.first_comment = str(rec.get("first_comment") or "").strip()
                row.comments_disabled = _bool(rec.get("comments_disabled"), False)
                try:
                    row.user_tags = _tags(rec.get("tags"), len(row.media))
                except ValueError as exc:
                    row.errors.append(str(exc))
                if row.format is not None and row.media:
                    _check_row_options(row, row.format)
                rows.append(row)
        return ImportPlan(rows=rows, base_dir=base_dir)

    def _check_media_ref(self, ref: str, base_dir: Path | None) -> str | None:
        parts = urlsplit(ref)
        if parts.scheme in {"http", "https"}:
            if parts.scheme != "https":
                return f"«{ref}»: serve un URL https"
            try:
                ensure_public_https(ref)
            except UnsafeUrlError as exc:
                return str(exc)
            return None
        if not self._allow_local:
            return f"«{ref}»: dall'interfaccia web si possono importare solo URL https"
        path = (base_dir or Path.cwd()) / ref
        if not path.is_file():
            return f"file «{ref}» non trovato"
        return None

    async def apply(self, plan: ImportPlan) -> ImportResult:
        if not plan.ok:
            raise ImportFormatError("Correggi le righe con errori prima di importare")
        # 1) tutti i media, prima di creare qualunque post
        media_ids: dict[str, int] = {}
        for row in plan.rows:
            for ref in row.media:
                if ref not in media_ids:
                    media_ids[ref] = await self._ingest(ref, plan.base_dir, row.line)
        # 2) validazione completa di tutte le righe (formato/media), poi creazione
        inputs = [
            PostInput(
                account_ids=row.account_ids,
                format=row.format or PostFormat.PHOTO,
                media_ids=[media_ids[r] for r in row.media],
                caption=row.caption,
                scheduled_at=row.scheduled_at,
                mode=Mode.SCHEDULE,
                dry_run=row.dry_run,
                is_ai_generated=row.is_ai_generated,
                share_to_feed=row.share_to_feed,
                collaborators=row.collaborators,
                first_comment=row.first_comment,
                comments_disabled=row.comments_disabled,
                item_tags=row.user_tags,
            )
            for row in plan.rows
        ]
        try:
            posts = await self._posts.create_many(inputs)
        except PostError as exc:
            raise ImportFormatError(f"import annullato: {exc}") from None
        created = [p.id for p in posts]
        return ImportResult(created_post_ids=created)

    async def _ingest(self, ref: str, base_dir: Path | None, line: int) -> int:
        try:
            if urlsplit(ref).scheme == "https":
                name = Path(urlsplit(ref).path).name or "media"
                tmp = self._media.temp_path(Path(name).suffix or ".bin")
                await self._download(ref, tmp)
            else:
                src = (base_dir or Path.cwd()) / ref
                name = src.name
                tmp = self._media.temp_path(src.suffix)
                tmp.write_bytes(src.read_bytes())
            kind_from_filename(name)
            asset = await self._media.ingest(tmp, name)
        except MediaValidationError as exc:
            raise ImportFormatError(f"riga {line}, media «{ref}»: {exc}") from None
        except httpx.HTTPError as exc:
            raise ImportFormatError(
                f"riga {line}, media «{ref}»: download fallito ({type(exc).__name__})"
            ) from None
        return asset.id

    async def _download(self, url: str, dest: Path) -> None:
        # Redirect seguiti a mano: ogni salto deve essere https e pubblico (niente SSRF
        # verso 127.0.0.1, reti private o i metadata cloud via Location).
        size = 0
        for _ in range(5):
            url = self._public(url)
            # guard_public_resolution: la connessione reale non deve ri-risolvere a IP privati
            # (DNS rebinding) anche se il check URL è passato. Il guard avvolge anche l'ingresso
            # in async with, che è dove avviene il connect TCP.
            with guard_public_resolution():
                async with self._http.stream(
                    "GET", url, follow_redirects=False, timeout=60
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            raise MediaValidationError(["redirect senza intestazione Location"])
                        url = str(httpx.URL(url).join(location))
                        continue
                    if resp.status_code != 200:
                        raise MediaValidationError([f"download HTTP {resp.status_code}"])
                    with dest.open("wb") as f:
                        async for chunk in resp.aiter_bytes():
                            size += len(chunk)
                            if size > self._media.max_upload_bytes:
                                raise MediaValidationError(["file remoto troppo grande"])
                            f.write(chunk)
                    return
        raise MediaValidationError(["troppi redirect"])

    @staticmethod
    def _public(url: str) -> str:
        try:
            return ensure_public_https(url)
        except UnsafeUrlError as exc:
            raise MediaValidationError([str(exc)]) from None
