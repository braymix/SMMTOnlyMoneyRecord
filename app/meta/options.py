"""Opzioni di pubblicazione oltre a media e didascalia: tag, collaboratori, opzioni reel, commenti.

Regole prese dal riferimento Meta `POST /<IG_ID>/media` (v27.0):
- `user_tags`: immagini, video, storie. x/y (0..1) obbligatori per le immagini del feed,
  facoltativi nelle storie, non previsti per i video/reel (solo username).
- `collaborators`: fino a 3 username, solo foto del feed, caroselli e reel (non storie).
  Per la *pubblicazione* la documentazione non dice se valga con Instagram Login: se Meta lo
  rifiuta, l'errore arriva con il suo messaggio.
- `alt_text`: solo immagini (singole o elementi di carosello), max 1000 caratteri.
- `cover_url`, `thumb_offset`, `audio_name`, `trial_params`: solo reel.
- Primo commento e commenti disattivati: dopo la pubblicazione, non per le storie.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.domain.enums import MediaKind, PostFormat

MAX_COLLABORATORS = 3
MAX_TAGS_PER_MEDIA = 20  # Meta: max 20 @tag per media (errore 2207040)
ALT_TEXT_MAX = 1000
COMMENT_MAX = 2200
AUDIO_NAME_MAX = 200
COVER_MAX_BYTES = 8 * 1024 * 1024
TRIAL_STRATEGIES = ("MANUAL", "SS_PERFORMANCE")
COLLAB_FORMATS = frozenset({PostFormat.PHOTO, PostFormat.CAROUSEL, PostFormat.REEL})
_USERNAME = re.compile(r"^[A-Za-z0-9._]{1,30}$")


@dataclass(frozen=True, slots=True)
class UserTag:
    username: str
    x: float | None = None
    y: float | None = None

    def as_param(self, with_position: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"username": self.username}
        if with_position and self.x is not None and self.y is not None:
            out.update(x=round(self.x, 4), y=round(self.y, 4))
        return out

    def as_json(self) -> dict[str, Any]:
        return self.as_param(with_position=True)


def normalize_username(raw: str) -> str:
    return raw.strip().lstrip("@").strip()


def valid_username(name: str) -> bool:
    return bool(_USERNAME.fullmatch(name)) and not name.startswith(".") and ".." not in name


def parse_usernames(raw: str | Iterable[str]) -> list[str]:
    """'@a, b c' -> ['a', 'b', 'c'] (senza duplicati, ordine mantenuto)."""
    parts = re.split(r"[\s,;]+", raw) if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for p in parts:
        name = normalize_username(p)
        if name and name.lower() not in (o.lower() for o in out):
            out.append(name)
    return out


def tags_from_json(raw: Any) -> list[UserTag]:
    """Da JSON salvato o inviato dal form; ignora le voci senza username."""
    tags: list[UserTag] = []
    if not isinstance(raw, list):
        return tags
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = normalize_username(str(item.get("username") or ""))
        if not name:
            continue
        x, y = item.get("x"), item.get("y")
        tags.append(
            UserTag(
                name,
                float(x) if isinstance(x, int | float) else None,
                float(y) if isinstance(y, int | float) else None,
            )
        )
    return tags


def tags_need_position(fmt: PostFormat, kind: MediaKind) -> bool:
    return kind is MediaKind.IMAGE and fmt in (PostFormat.PHOTO, PostFormat.CAROUSEL)


def tags_allow_position(fmt: PostFormat, kind: MediaKind) -> bool:
    return kind is MediaKind.IMAGE or fmt is PostFormat.STORY


@dataclass(frozen=True)
class ItemOptions:
    kind: MediaKind
    user_tags: Sequence[UserTag] = ()
    alt_text: str = ""


@dataclass(frozen=True)
class PostOptions:
    collaborators: Sequence[str] = ()
    first_comment: str = ""
    comments_disabled: bool = False
    has_cover: bool = False
    thumb_offset_ms: int | None = None
    audio_name: str = ""
    trial_strategy: str | None = None


def check_options(
    fmt: PostFormat,
    items: Sequence[ItemOptions],
    opts: PostOptions,
    *,
    video_duration_s: float | None = None,
) -> list[str]:
    """Problemi bloccanti, in italiano. Lista vuota = tutto a posto."""
    problems: list[str] = []
    many = len(items) > 1
    for i, item in enumerate(items, 1):
        prefix = f"Elemento {i}: " if many else ""
        if len(item.user_tags) > MAX_TAGS_PER_MEDIA:
            problems.append(f"{prefix}massimo {MAX_TAGS_PER_MEDIA} persone taggate")
        seen: set[str] = set()
        for tag in item.user_tags:
            if not valid_username(tag.username):
                problems.append(f"{prefix}username non valido: «{tag.username}»")
            if tag.username.lower() in seen:
                problems.append(f"{prefix}@{tag.username} è taggato due volte")
            seen.add(tag.username.lower())
            has_pos = tag.x is not None and tag.y is not None
            if tags_need_position(fmt, item.kind) and not has_pos:
                problems.append(f"{prefix}tocca la foto nel punto in cui taggare @{tag.username}")
            if has_pos and not (0 <= (tag.x or 0) <= 1 and 0 <= (tag.y or 0) <= 1):
                problems.append(f"{prefix}posizione del tag @{tag.username} fuori dalla foto")
        if item.alt_text:
            if item.kind is not MediaKind.IMAGE or fmt is PostFormat.STORY:
                problems.append(f"{prefix}il testo alternativo vale solo per le foto del feed")
            elif len(item.alt_text) > ALT_TEXT_MAX:
                problems.append(f"{prefix}testo alternativo troppo lungo (max {ALT_TEXT_MAX})")

    if opts.collaborators:
        if fmt not in COLLAB_FORMATS:
            problems.append("Le storie non possono avere collaboratori")
        if len(opts.collaborators) > MAX_COLLABORATORS:
            problems.append(f"Massimo {MAX_COLLABORATORS} collaboratori")
        problems += [
            f"Username collaboratore non valido: «{c}»"
            for c in opts.collaborators
            if not valid_username(c)
        ]

    if fmt is PostFormat.STORY and (opts.first_comment or opts.comments_disabled):
        problems.append("Le storie non hanno commenti")
    if len(opts.first_comment) > COMMENT_MAX:
        problems.append(f"Primo commento troppo lungo (max {COMMENT_MAX} caratteri)")

    reel_only = {
        "copertina": opts.has_cover,
        "fotogramma di copertina": opts.thumb_offset_ms is not None,
        "nome dell'audio": bool(opts.audio_name),
        "reel di prova": opts.trial_strategy is not None,
    }
    if fmt is not PostFormat.REEL:
        used = [name for name, on in reel_only.items() if on]
        if used:
            problems.append("Solo per i reel: " + ", ".join(used))
    else:
        if opts.thumb_offset_ms is not None:
            if opts.thumb_offset_ms < 0:
                problems.append("Il fotogramma di copertina non può essere negativo")
            elif video_duration_s and opts.thumb_offset_ms > video_duration_s * 1000:
                problems.append("Il fotogramma di copertina è oltre la fine del video")
        if len(opts.audio_name) > AUDIO_NAME_MAX:
            problems.append(f"Nome dell'audio troppo lungo (max {AUDIO_NAME_MAX})")
        if opts.trial_strategy is not None and opts.trial_strategy not in TRIAL_STRATEGIES:
            problems.append("Modalità del reel di prova non valida")
    return problems


def item_params(
    fmt: PostFormat, kind: MediaKind, tags: Sequence[UserTag], alt: str
) -> dict[str, Any]:
    """Parametri extra per il container di un'immagine/video (singolo o elemento di carosello)."""
    out: dict[str, Any] = {}
    if tags:
        with_pos = tags_allow_position(fmt, kind)
        out["user_tags"] = [t.as_param(with_pos) for t in tags]
    if alt and kind is MediaKind.IMAGE and fmt is not PostFormat.STORY:
        out["alt_text"] = alt
    return out
