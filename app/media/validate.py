"""Validazione e preparazione dei media prima della pubblicazione.

Politica (decisione D8, massima qualità):
  - un JPEG già conforme passa INTATTO, byte per byte;
  - PNG / HEIC / WebP / MPO, o JPEG non conformi (profilo colore non sRGB, rotazione EXIF,
    più largo di 1440 px, oltre 8 MB) vengono convertiti UNA volta: JPEG qualità 95, chroma
    4:4:4, conversione in sRGB, rotazione applicata, ridimensionamento Lanczos a 1440 px;
  - proporzioni fuori range -> rifiuto con indicazione del crop; il ritaglio è solo
    manuale (pulsante nel form), mai automatico;
  - i video non vengono MAI ricodificati: se non sono conformi, rifiuto con le impostazioni
    di export consigliate.

Se la validazione fallisce il post va in `failed` senza chiamare Meta.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError

from app.domain.enums import MediaKind, PostFormat
from app.media.limits import (
    MB,
    VIDEO_EXPORT_HINT,
    ImageLimits,
    VideoLimits,
    image_limits,
    video_limits,
)
from app.net import guard_public_resolution

try:  # HEIC/HEIF dall'iPhone
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

JPEG_QUALITY_STEPS = (95, 93, 90, 88, 85)
IMAGE_MIME = "image/jpeg"
VIDEO_MIMES = {".mp4": "video/mp4", ".mov": "video/quicktime"}

# Decompression bomb: il default di PIL (~179 MP) può decomprimere oltre 1 GB di RAM contro
# il limite del container (768 MB). 60 MP è un margine ampio sopra i 1440 px di Meta.
Image.MAX_IMAGE_PIXELS = 60_000_000

# Tolleranza sul rapporto di aspetto nei controlli (4:5, 1.91:1, ritaglio…).
RATIO_TOLERANCE = 0.005


class MediaValidationError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


@dataclass
class PreparedImage:
    path: Path
    width: int
    height: int
    size_bytes: int
    converted: bool
    notes: list[str] = field(default_factory=list)
    mime: str = IMAGE_MIME
    ext: str = ".jpg"


# --- immagini ------------------------------------------------------------------------

_SRGB = ImageCms.createProfile("sRGB")
_SRGB_BYTES = ImageCms.ImageCmsProfile(_SRGB).tobytes()


def _ratio_text(r: float) -> str:
    f = Fraction(r).limit_denominator(20)
    return f"{f.numerator}:{f.denominator}"


def check_ratio(width: int, height: int, limits: ImageLimits | VideoLimits) -> str | None:
    lo, hi = limits.min_ratio, limits.max_ratio
    if lo is None or hi is None or height == 0:
        return None
    ratio = width / height
    if ratio < lo - RATIO_TOLERANCE:
        target_h = int(width / lo)
        return (
            f"Proporzioni {width}×{height} troppo verticali per il feed (minimo 4:5): "
            f"ritaglia a {width}×{target_h} (4:5)"
        )
    if ratio > hi + RATIO_TOLERANCE:
        target_w = int(height * hi)
        return (
            f"Proporzioni {width}×{height} troppo orizzontali (massimo 1.91:1): "
            f"ritaglia a {target_w}×{height}"
        )
    return None


def target_ratio_for(width: int, height: int, limits: ImageLimits) -> float | None:
    """Se le proporzioni sono fuori range, il rapporto a cui ritagliare (il più vicino)."""
    lo, hi = limits.min_ratio, limits.max_ratio
    if lo is None or hi is None or height == 0:
        return None
    ratio = width / height
    if ratio < lo - RATIO_TOLERANCE:
        return lo
    if ratio > hi + RATIO_TOLERANCE:
        return hi
    return None


def crop_image(src: Path, out_dir: Path, fmt: PostFormat, target_ratio: float) -> PreparedImage:
    """Ritaglio centrale a `target_ratio`, poi la stessa pipeline di `prepare_image`.

    Il ritaglio è sempre manuale (l'utente lo chiede dal form): qui si applica al centro.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as img:
        img2 = ImageOps.exif_transpose(img)
        w, h = img2.size
        cur = w / h if h else target_ratio
        if abs(cur - target_ratio) <= RATIO_TOLERANCE:
            cropped_path = src
        else:
            if cur > target_ratio:  # troppo larga: si restringe la larghezza
                new_w = max(1, round(h * target_ratio))
                left = (w - new_w) // 2
                box = (left, 0, left + new_w, h)
            else:  # troppo alta: si restringe l'altezza
                new_h = max(1, round(w / target_ratio))
                top = (h - new_h) // 2
                box = (0, top, w, top + new_h)
            cropped_path = out_dir / "cropped.jpg"
            img2.crop(box).save(cropped_path, "JPEG", quality=95)
    # STORY non ha vincoli di proporzioni: prepare_image converte senza rifiutarla.
    prep = prepare_image(cropped_path, out_dir, PostFormat.STORY)
    prep.notes.append(f"ritagliata a {_ratio_text(target_ratio)} da {w}×{h}")
    return prep


def _is_srgb(img: Image.Image) -> bool:
    icc = img.info.get("icc_profile")
    if not icc:
        return True  # senza profilo: si assume sRGB
    try:
        desc = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(icc)))
    except (OSError, ImageCms.PyCMSError):
        return False
    return "srgb" in desc.lower().replace(" ", "")


def _to_srgb(img: Image.Image) -> Image.Image:
    icc = img.info.get("icc_profile")
    if img.mode not in ("RGB", "RGBA", "L", "LA", "P", "CMYK", "I;16"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    if icc and not _is_srgb(img):
        src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        if img.mode not in ("RGB", "CMYK"):
            img = img.convert("RGB")
        try:
            converted = ImageCms.profileToProfile(
                img, src, _SRGB, renderingIntent=ImageCms.Intent.PERCEPTUAL, outputMode="RGB"
            )
        except ImageCms.PyCMSError:
            # Profilo incompatibile o corrotto: si tengono i valori così come sono.
            converted = None
        if converted is not None:
            img = converted
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return img.convert("RGB") if img.mode != "RGB" else img


def prepare_image(src: Path, out_dir: Path, fmt: PostFormat) -> PreparedImage:
    limits = image_limits(fmt)
    max_px = Image.MAX_IMAGE_PIXELS
    try:
        img: Image.Image = Image.open(src)
        if max_px is not None and img.width * img.height > max_px:
            raise MediaValidationError(
                [f"Immagine troppo grande: {img.width}x{img.height} px (max {max_px} px)"]
            )
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise MediaValidationError(
            ["File immagine non leggibile o formato non supportato"]
        ) from exc

    orientation = img.getexif().get(0x0112, 1)
    w, h = img.size
    if orientation in (5, 6, 7, 8):
        w, h = h, w

    problems: list[str] = []
    if w < limits.min_width:
        problems.append(f"Immagine troppo piccola: larga {w} px (minimo {limits.min_width})")
    ratio_problem = check_ratio(w, h, limits)
    if ratio_problem:
        problems.append(ratio_problem)
    if problems:
        raise MediaValidationError(problems)

    size = src.stat().st_size
    reasons: list[str] = []
    if img.format != "JPEG":
        reasons.append(f"formato {img.format or '?'} convertito in JPEG")
    if orientation not in (None, 1):
        reasons.append("rotazione EXIF applicata")
    if not _is_srgb(img):
        reasons.append("profilo colore convertito in sRGB")
    if w > limits.max_width:
        reasons.append(f"ridimensionata da {w} a {limits.max_width} px di larghezza")
    if size > limits.max_bytes:
        reasons.append("ricompressa per stare sotto 8 MB")
    if img.mode not in ("RGB", "L"):
        reasons.append(f"modalità colore {img.mode} convertita in RGB")

    if not reasons:
        return PreparedImage(path=src, width=w, height=h, size_bytes=size, converted=False)

    out = ImageOps.exif_transpose(img) or img
    out = _to_srgb(out)
    if out.width > limits.max_width:
        new_h = round(out.height * limits.max_width / out.width)
        out = out.resize((limits.max_width, new_h), Image.Resampling.LANCZOS)

    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{src.stem}.prepared.jpg"
    for quality in JPEG_QUALITY_STEPS:
        _save_jpeg(out, dest, quality)
        if dest.stat().st_size <= limits.max_bytes:
            break
    else:
        raise MediaValidationError(
            ["Impossibile portare l'immagine sotto 8 MB senza perdere qualità"]
        )
    if quality != JPEG_QUALITY_STEPS[0]:
        reasons.append(f"qualità JPEG {quality}")
    return PreparedImage(
        path=dest,
        width=out.width,
        height=out.height,
        size_bytes=dest.stat().st_size,
        converted=True,
        notes=reasons,
    )


def _save_jpeg(img: Image.Image, dest: Path, quality: int) -> None:
    opts: dict[str, Any] = {"quality": quality, "subsampling": 0, "icc_profile": _SRGB_BYTES}
    try:
        # optimize: tabelle di Huffman ottimali, file più piccolo a parità di qualità.
        img.save(dest, "JPEG", optimize=True, **opts)
    except OSError:
        # libjpeg a volte rifiuta optimize su immagini grandi e molto dettagliate.
        img.save(dest, "JPEG", optimize=False, **opts)


# --- video -----------------------------------------------------------------------------


@dataclass(frozen=True)
class VideoProbe:
    container: str | None
    video_codec: str | None
    width: int | None
    height: int | None
    rotation: float = 0
    fps: float | None = None
    duration_s: float | None = None
    video_bitrate: int | None = None
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    streamable: bool | None = None
    scan_type: str | None = None

    @property
    def display_size(self) -> tuple[int, int] | None:
        if not self.width or not self.height:
            return None
        if round(abs(self.rotation)) % 180 == 90:
            return self.height, self.width
        return self.width, self.height


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).split("/")[0].split()[0])
    except (TypeError, ValueError):
        return None


def probe_video(path: Path) -> VideoProbe:
    from pymediainfo import MediaInfo

    info = MediaInfo.parse(str(path))
    general = next((t for t in info.tracks if t.track_type == "General"), None)
    video = next((t for t in info.tracks if t.track_type == "Video"), None)
    audio = next((t for t in info.tracks if t.track_type == "Audio"), None)
    if general is None or video is None:
        raise MediaValidationError(["Il file non contiene una traccia video leggibile"])
    duration_ms = _num(general.duration) or _num(video.duration)
    return VideoProbe(
        container=general.format,
        video_codec=video.format,
        width=int(_num(video.width) or 0) or None,
        height=int(_num(video.height) or 0) or None,
        rotation=_num(video.rotation) or 0,
        fps=_num(video.frame_rate),
        duration_s=duration_ms / 1000 if duration_ms else None,
        video_bitrate=int(_num(video.bit_rate) or 0) or None,
        audio_codec=audio.format if audio else None,
        audio_sample_rate=int(_num(audio.sampling_rate) or 0) or None if audio else None,
        audio_channels=int(_num(audio.channel_s) or 0) or None if audio else None,
        streamable=(str(general.isstreamable).lower() == "yes") if general.isstreamable else None,
        scan_type=video.scan_type,
    )


@dataclass
class VideoCheck:
    warnings: list[str] = field(default_factory=list)


def check_video(probe: VideoProbe, size_bytes: int, fmt: PostFormat) -> VideoCheck:
    limits = video_limits(fmt)
    problems: list[str] = []
    warnings: list[str] = []

    if probe.container not in limits.containers:
        problems.append(f"Contenitore {probe.container or '?'} non supportato (serve MP4 o MOV)")
    if probe.video_codec not in limits.video_codecs:
        problems.append(
            f"Codec video {probe.video_codec or '?'} non supportato (serve H.264 o HEVC)"
        )
    if size_bytes > limits.max_bytes:
        problems.append(
            f"File troppo grande: {size_bytes / MB:.0f} MB (massimo {limits.max_bytes // MB} MB)"
        )
    d = probe.duration_s
    if d is None:
        problems.append("Durata del video non leggibile")
    elif not limits.min_duration_s <= d <= limits.max_duration_s:
        problems.append(
            f"Durata {d:.1f} s fuori dai limiti ({limits.min_duration_s:.0f}–"
            f"{limits.max_duration_s:.0f} s)"
        )
    size = probe.display_size
    if size is None:
        problems.append("Dimensioni del video non leggibili")
    else:
        w, h = size
        if max(w, h) > limits.max_width:
            problems.append(f"Risoluzione troppo alta ({w}×{h}): massimo 1920 px sul lato lungo")
        ratio = w / h
        if not limits.min_ratio - RATIO_TOLERANCE <= ratio <= limits.max_ratio + RATIO_TOLERANCE:
            problems.append(
                f"Proporzioni {_ratio_text(ratio)} non ammesse per questo formato "
                f"(da {_ratio_text(limits.min_ratio)} a {_ratio_text(limits.max_ratio)})"
            )
    if probe.fps is not None and not limits.min_fps <= probe.fps <= limits.max_fps + 0.01:
        problems.append(f"Frame rate {probe.fps:g} fps fuori dai limiti (23–60 fps)")
    if probe.video_bitrate and probe.video_bitrate > limits.max_video_bitrate:
        problems.append(
            f"Bitrate video {probe.video_bitrate / 1e6:.0f} Mbps troppo alto (massimo 25 Mbps)"
        )
    if probe.audio_codec is not None:
        if probe.audio_codec not in limits.audio_codecs:
            problems.append(f"Codec audio {probe.audio_codec} non supportato (serve AAC)")
        if probe.audio_sample_rate and probe.audio_sample_rate > limits.max_audio_sample_rate:
            problems.append(f"Audio a {probe.audio_sample_rate} Hz: massimo 48 kHz")
        if probe.audio_channels and probe.audio_channels > limits.max_audio_channels:
            problems.append(f"Audio con {probe.audio_channels} canali: massimo stereo")
    if probe.scan_type and probe.scan_type.lower() not in ("progressive", ""):
        problems.append("Video interlacciato: serve progressivo")

    if probe.streamable is False:
        warnings.append(
            "Il video non è ottimizzato per lo streaming (moov atom in coda): Meta di solito "
            "lo accetta, ma se fallisce riesportalo con «ottimizza per il web»"
        )
    if fmt is not PostFormat.CAROUSEL and size and abs(size[0] / size[1] - 9 / 16) > 0.02:
        warnings.append("Per Reel e storie il formato consigliato è 9:16 (1080×1920)")

    if problems:
        raise MediaValidationError([*problems, VIDEO_EXPORT_HINT])
    return VideoCheck(warnings=warnings)


def validate_video_file(path: Path, fmt: PostFormat) -> tuple[VideoProbe, VideoCheck]:
    probe = probe_video(path)
    return probe, check_video(probe, path.stat().st_size, fmt)


def video_mime(path: Path) -> str:
    mime = VIDEO_MIMES.get(path.suffix.lower())
    if mime is None:
        raise MediaValidationError(["Video non supportato: serve un file .mp4 o .mov"])
    return mime


# --- compatibilità formato / media -------------------------------------------------------


def check_kind_for_format(kind: MediaKind, fmt: PostFormat) -> None:
    if fmt is PostFormat.REEL and kind is not MediaKind.VIDEO:
        raise MediaValidationError(["Un Reel richiede un video"])
    if fmt is PostFormat.PHOTO and kind is not MediaKind.IMAGE:
        raise MediaValidationError(["Un post foto richiede un'immagine (per i video usa Reel)"])


# --- URL pubblico ----------------------------------------------------------------------------


async def check_public_url(http: httpx.AsyncClient, url: str, kind: MediaKind) -> None:
    """Verifica che Meta possa scaricare il media: HEAD, con fallback a GET di 1 byte."""
    expected = "image/" if kind is MediaKind.IMAGE else "video/"
    try:
        # guard_public_resolution: anche i redirect seguiti da httpx ri-risolvono il DNS,
        # e il connect non deve mai finire su un IP privato (DNS rebinding).
        with guard_public_resolution():
            resp = await http.head(url, follow_redirects=True, timeout=15)
            if resp.status_code in (403, 405, 501):
                resp = await http.get(
                    url, headers={"Range": "bytes=0-0"}, follow_redirects=True, timeout=15
                )
    except httpx.HTTPError as exc:
        raise MediaValidationError(
            [f"URL pubblico del media non raggiungibile ({type(exc).__name__})"]
        ) from None
    if resp.status_code not in (200, 206):
        raise MediaValidationError(
            [f"URL pubblico del media non raggiungibile (HTTP {resp.status_code})"]
        )
    ctype = resp.headers.get("content-type", "")
    if not ctype.startswith(expected):
        raise MediaValidationError([f"Il media pubblico ha un tipo inatteso ({ctype or '?'})"])
