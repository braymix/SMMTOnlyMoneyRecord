"""Limiti Meta sui media, in un solo posto.

Fonte: https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
(verificata a dicembre 2026, API v27.0). Se Meta li cambia, si aggiorna solo questo file.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import PostFormat

MB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ImageLimits:
    max_bytes: int = 8 * MB
    min_width: int = 320
    max_width: int = 1440
    # Proporzioni larghezza/altezza ammesse (None = nessun vincolo).
    min_ratio: float | None = 4 / 5
    max_ratio: float | None = 1.91


@dataclass(frozen=True, slots=True)
class VideoLimits:
    max_bytes: int
    min_duration_s: float
    max_duration_s: float
    min_ratio: float
    max_ratio: float
    max_width: int = 1920
    min_fps: float = 23
    max_fps: float = 60
    max_video_bitrate: int = 25_000_000
    max_audio_sample_rate: int = 48_000
    max_audio_channels: int = 2
    containers: frozenset[str] = frozenset({"MPEG-4", "QuickTime"})
    video_codecs: frozenset[str] = frozenset({"AVC", "HEVC"})
    audio_codecs: frozenset[str] = frozenset({"AAC"})


FEED_IMAGE = ImageLimits()
# Storie: JPEG 8 MB, 9:16 consigliato ma nessun range obbligatorio.
STORY_IMAGE = ImageLimits(min_ratio=None, max_ratio=None)

REEL_VIDEO = VideoLimits(
    max_bytes=300 * MB, min_duration_s=3, max_duration_s=15 * 60, min_ratio=0.01, max_ratio=10
)
STORY_VIDEO = VideoLimits(
    max_bytes=100 * MB, min_duration_s=3, max_duration_s=60, min_ratio=0.1, max_ratio=10
)
# Video nei carousel: Meta non dà specifiche separate; si usano quelle dei video di feed
# (durata massima 60 s, proporzioni del feed).
CAROUSEL_VIDEO = VideoLimits(
    max_bytes=100 * MB, min_duration_s=3, max_duration_s=60, min_ratio=4 / 5, max_ratio=1.91
)


def image_limits(fmt: PostFormat) -> ImageLimits:
    return STORY_IMAGE if fmt is PostFormat.STORY else FEED_IMAGE


def video_limits(fmt: PostFormat) -> VideoLimits:
    if fmt is PostFormat.STORY:
        return STORY_VIDEO
    if fmt is PostFormat.CAROUSEL:
        return CAROUSEL_VIDEO
    return REEL_VIDEO


# Impostazioni di export consigliate, mostrate quando un video viene rifiutato.
VIDEO_EXPORT_HINT = (
    "Esporta il video in MP4, codec H.264, 1080×1920 (9:16), 30 fps, audio AAC 48 kHz stereo, "
    "bitrate video sotto i 25 Mbps."
)
