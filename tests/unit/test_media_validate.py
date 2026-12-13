from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from PIL import Image, ImageCms

from app.domain.enums import MediaKind, PostFormat
from app.media import validate as v
from app.media.limits import MB
from app.media.validate import (
    MediaValidationError,
    VideoProbe,
    check_kind_for_format,
    check_public_url,
    check_video,
    crop_image,
    prepare_image,
    target_ratio_for,
)


def make_image(
    path: Path, size: tuple[int, int], fmt: str = "JPEG", mode: str = "RGB", **save: Any
) -> Path:
    img = Image.new(mode, size, (200, 30, 30) if mode == "RGB" else None)
    if mode == "RGB":
        # un po' di dettaglio, così la compressione è realistica
        for x in range(0, size[0], 7):
            img.putpixel((x, x % size[1]), (10, 200, 10))
    img.save(path, fmt, **save)
    return path


# --- immagini ------------------------------------------------------------------------


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_prepare_image_rejects_decompression_bomb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Con MAX_IMAGE_PIXELS basso, un'immagine grande in pixel viene rifiutata subito."""
    monkeypatch.setattr(v.Image, "MAX_IMAGE_PIXELS", 100)
    # 110 px: sopra MAX (100) ma sotto 2*MAX, così non scatta il raise di PIL in Image.open
    src = make_image(tmp_path / "big.png", (11, 10), fmt="PNG")
    with pytest.raises(MediaValidationError, match="troppo grande"):
        prepare_image(src, tmp_path / "out", PostFormat.PHOTO)


def test_conforming_jpeg_passes_untouched(tmp_path: Path) -> None:
    src = make_image(tmp_path / "ok.jpg", (1080, 1350), quality=97)
    before = src.read_bytes()
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted is False
    assert prep.path == src
    assert src.read_bytes() == before
    assert (prep.width, prep.height) == (1080, 1350)


def test_png_converted_to_high_quality_jpeg(tmp_path: Path) -> None:
    src = make_image(tmp_path / "a.png", (1080, 1080), "PNG")
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted
    assert prep.path.suffix == ".jpg"
    assert "formato PNG convertito in JPEG" in prep.notes
    out = Image.open(prep.path)
    assert out.format == "JPEG"
    # chroma 4:4:4 (nessun sottocampionamento): fattori 1x1 su tutti i canali
    assert out.layer[0][1:3] == (1, 1)  # type: ignore[attr-defined]
    assert (
        ImageCms.getProfileDescription(
            ImageCms.ImageCmsProfile(io.BytesIO(out.info["icc_profile"]))
        )
        .lower()
        .startswith("srgb")
    )


def test_rgba_png_gets_white_background(tmp_path: Path) -> None:
    src = tmp_path / "t.png"
    Image.new("RGBA", (800, 800), (0, 0, 0, 0)).save(src)
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert Image.open(prep.path).convert("RGB").getpixel((10, 10)) == (255, 255, 255)


def test_wide_image_resized_with_lanczos(tmp_path: Path) -> None:
    src = make_image(tmp_path / "big.jpg", (4000, 3000))
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert (prep.width, prep.height) == (1440, 1080)
    assert any("ridimensionata da 4000 a 1440" in n for n in prep.notes)


def test_exif_rotation_applied_and_ratio_checked_after_rotation(tmp_path: Path) -> None:
    src = tmp_path / "rot.jpg"
    img = Image.new("RGB", (1350, 1080), (1, 2, 3))
    exif = Image.Exif()
    exif[0x0112] = 6  # ruotata di 90°
    img.save(src, "JPEG", exif=exif)
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted
    assert (prep.width, prep.height) == (1080, 1350)
    assert "rotazione EXIF applicata" in prep.notes


def _renamed_rgb_profile() -> bytes:
    """Un profilo RGB valido ma non sRGB (come Display P3 dell'iPhone)."""
    raw = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    for enc in ("utf-16-be", "ascii"):
        raw = raw.replace("sRGB".encode(enc), "DiP3".encode(enc))
    return raw


def test_non_srgb_profile_is_converted(tmp_path: Path) -> None:
    src = tmp_path / "p3.jpg"
    make_image(src, (1080, 1080), icc_profile=_renamed_rgb_profile())
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted
    assert "profilo colore convertito in sRGB" in prep.notes
    out = Image.open(prep.path)
    desc = ImageCms.getProfileDescription(
        ImageCms.ImageCmsProfile(io.BytesIO(out.info["icc_profile"]))
    )
    assert "srgb" in desc.lower()


def test_incompatible_profile_does_not_crash(tmp_path: Path) -> None:
    src = tmp_path / "lab.jpg"
    lab = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
    make_image(src, (1080, 1080), icc_profile=lab)
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted
    assert Image.open(prep.path).format == "JPEG"


def test_heic_from_iphone(tmp_path: Path) -> None:
    pytest.importorskip("pillow_heif")
    src = tmp_path / "IMG_0001.heic"
    try:
        Image.new("RGB", (1080, 1350), (90, 90, 200)).save(src, "HEIF")
    except (KeyError, OSError):
        pytest.skip("encoder HEIF non disponibile")
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.converted
    assert Image.open(prep.path).format == "JPEG"


@pytest.mark.parametrize(
    ("size", "match"),
    [
        ((1080, 1920), "troppo verticali.*ritaglia a 1080×1350"),
        ((2000, 1000), "troppo orizzontali.*ritaglia a 1910×1000"),
        ((300, 300), "troppo piccola"),
    ],
)
def test_feed_rejections(tmp_path: Path, size: tuple[int, int], match: str) -> None:
    src = make_image(tmp_path / "x.jpg", size)
    with pytest.raises(MediaValidationError, match=match):
        prepare_image(src, tmp_path / "out", PostFormat.PHOTO)


def test_story_accepts_vertical(tmp_path: Path) -> None:
    src = make_image(tmp_path / "s.jpg", (1080, 1920))
    assert prepare_image(src, tmp_path / "out", PostFormat.STORY).converted is False


def test_unreadable_file(tmp_path: Path) -> None:
    src = tmp_path / "x.jpg"
    src.write_bytes(b"not an image")
    with pytest.raises(MediaValidationError, match="non leggibile"):
        prepare_image(src, tmp_path / "out", PostFormat.PHOTO)


def test_oversized_jpeg_recompressed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    src = tmp_path / "noise.jpg"
    Image.frombytes("RGB", (1200, 1200), os.urandom(1200 * 1200 * 3)).save(src, "JPEG", quality=100)
    small = v.ImageLimits(max_bytes=src.stat().st_size // 2)
    monkeypatch.setattr(v, "image_limits", lambda fmt: small)
    prep = prepare_image(src, tmp_path / "out", PostFormat.PHOTO)
    assert prep.size_bytes <= small.max_bytes
    tiny = v.ImageLimits(max_bytes=1000)
    monkeypatch.setattr(v, "image_limits", lambda fmt: tiny)
    with pytest.raises(MediaValidationError, match="8 MB"):
        prepare_image(src, tmp_path / "out2", PostFormat.PHOTO)


# --- video --------------------------------------------------------------------------------

GOOD_REEL = VideoProbe(
    container="MPEG-4",
    video_codec="AVC",
    width=1080,
    height=1920,
    fps=30,
    duration_s=25,
    video_bitrate=12_000_000,
    audio_codec="AAC",
    audio_sample_rate=48000,
    audio_channels=2,
    streamable=True,
    scan_type="Progressive",
)


def test_good_reel() -> None:
    assert check_video(GOOD_REEL, 50 * MB, PostFormat.REEL).warnings == []


def test_rotated_phone_video_uses_display_size() -> None:
    probe = VideoProbe(**{**GOOD_REEL.__dict__, "width": 1920, "height": 1080, "rotation": 90.0})
    assert probe.display_size == (1080, 1920)
    assert check_video(probe, MB, PostFormat.REEL).warnings == []


@pytest.mark.parametrize(
    ("changes", "fmt", "size", "match"),
    [
        ({"container": "Matroska"}, PostFormat.REEL, MB, "Contenitore Matroska"),
        ({"video_codec": "VP9"}, PostFormat.REEL, MB, "Codec video VP9"),
        ({"duration_s": 2.0}, PostFormat.REEL, MB, "Durata 2.0 s"),
        ({"duration_s": None}, PostFormat.REEL, MB, "Durata del video non leggibile"),
        ({"duration_s": 61.0}, PostFormat.STORY, MB, "Durata 61.0 s"),
        ({}, PostFormat.REEL, 301 * MB, "troppo grande"),
        ({}, PostFormat.STORY, 101 * MB, "troppo grande"),
        ({"width": 2160, "height": 3840}, PostFormat.REEL, MB, "Risoluzione troppo alta"),
        ({"width": None}, PostFormat.REEL, MB, "Dimensioni"),
        ({}, PostFormat.CAROUSEL, MB, "Proporzioni 9:16"),
        ({"fps": 120.0}, PostFormat.REEL, MB, "Frame rate 120"),
        ({"video_bitrate": 40_000_000}, PostFormat.REEL, MB, "Bitrate video 40 Mbps"),
        ({"audio_codec": "Opus"}, PostFormat.REEL, MB, "Codec audio Opus"),
        ({"audio_sample_rate": 96000}, PostFormat.REEL, MB, "96000 Hz"),
        ({"audio_channels": 6}, PostFormat.REEL, MB, "6 canali"),
        ({"scan_type": "Interlaced"}, PostFormat.REEL, MB, "interlacciato"),
    ],
)
def test_video_rejections(changes: dict[str, Any], fmt: PostFormat, size: int, match: str) -> None:
    probe = VideoProbe(**{**GOOD_REEL.__dict__, **changes})
    with pytest.raises(MediaValidationError, match=match) as err:
        check_video(probe, size, fmt)
    assert "H.264" in err.value.problems[-1]  # suggerimento di export sempre presente


def test_video_warnings_and_no_audio() -> None:
    probe = VideoProbe(
        **{
            **GOOD_REEL.__dict__,
            "streamable": False,
            "width": 1080,
            "height": 1350,
            "audio_codec": None,
        }
    )
    warnings = check_video(probe, MB, PostFormat.REEL).warnings
    assert any("streaming" in w for w in warnings)
    assert any("9:16" in w for w in warnings)


def test_probe_video_maps_mediainfo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tracks = [
        SimpleNamespace(
            track_type="General", format="MPEG-4", duration=25000.0, isstreamable="Yes"
        ),
        SimpleNamespace(
            track_type="Video",
            format="AVC",
            width=1920,
            height=1080,
            rotation="90.000",
            frame_rate="29.970",
            duration=25000,
            bit_rate=15000000,
            scan_type="Progressive",
        ),
        SimpleNamespace(track_type="Audio", format="AAC", sampling_rate=48000, channel_s=2),
    ]
    import pymediainfo

    monkeypatch.setattr(
        pymediainfo.MediaInfo, "parse", staticmethod(lambda p: SimpleNamespace(tracks=tracks))
    )
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x" * 100)
    probe, check = v.validate_video_file(f, PostFormat.REEL)
    assert probe.display_size == (1080, 1920)
    assert probe.fps == pytest.approx(29.97)
    assert probe.duration_s == 25
    assert probe.streamable is True
    assert check.warnings == []
    monkeypatch.setattr(
        pymediainfo.MediaInfo, "parse", staticmethod(lambda p: SimpleNamespace(tracks=tracks[:1]))
    )
    with pytest.raises(MediaValidationError, match="traccia video"):
        v.probe_video(f)


def test_video_mime_and_kind() -> None:
    assert v.video_mime(Path("a.MOV")) == "video/quicktime"
    with pytest.raises(MediaValidationError):
        v.video_mime(Path("a.avi"))
    with pytest.raises(MediaValidationError, match="Reel"):
        check_kind_for_format(MediaKind.IMAGE, PostFormat.REEL)
    with pytest.raises(MediaValidationError, match="foto"):
        check_kind_for_format(MediaKind.VIDEO, PostFormat.PHOTO)
    check_kind_for_format(MediaKind.VIDEO, PostFormat.CAROUSEL)


# --- URL pubblico ------------------------------------------------------------------------------

URL = "https://igautopost.185-91-127-214.sslip.io/media/2026/12/a.jpg?exp=1&sig=x"


@respx.mock
async def test_public_url_ok_and_fallback() -> None:
    async with httpx.AsyncClient() as http:
        respx.head(URL).respond(200, headers={"content-type": "image/jpeg"})
        await check_public_url(http, URL, MediaKind.IMAGE)
        respx.head(URL).respond(405)
        respx.get(URL).respond(206, headers={"content-type": "image/jpeg"})
        await check_public_url(http, URL, MediaKind.IMAGE)


@respx.mock
@pytest.mark.parametrize(
    ("response", "match"),
    [
        (httpx.Response(404), "HTTP 404"),
        (httpx.Response(200, headers={"content-type": "text/html"}), "tipo inatteso"),
    ],
)
async def test_public_url_failures(response: httpx.Response, match: str) -> None:
    respx.head(URL).mock(return_value=response)
    async with httpx.AsyncClient() as http:
        with pytest.raises(MediaValidationError, match=match):
            await check_public_url(http, URL, MediaKind.IMAGE)


@respx.mock
async def test_public_url_network_error() -> None:
    respx.head(URL).mock(side_effect=httpx.ConnectError("dns"))
    async with httpx.AsyncClient() as http:
        with pytest.raises(MediaValidationError, match="ConnectError"):
            await check_public_url(http, URL, MediaKind.VIDEO)


# --- ritaglio proporzioni ------------------------------------------------------------


def test_target_ratio_for() -> None:
    from app.media.limits import image_limits

    lim = image_limits(PostFormat.PHOTO)
    assert target_ratio_for(1000, 2000, lim) == lim.min_ratio  # troppo alta -> 4:5
    assert target_ratio_for(2400, 1000, lim) == lim.max_ratio  # troppo larga -> 1.91:1
    assert target_ratio_for(1080, 1350, lim) is None  # già a posto


def test_crop_image_tall_to_45(tmp_path: Path) -> None:
    src = make_image(tmp_path / "tall.jpg", (1000, 2000), quality=95)
    prep = crop_image(src, tmp_path / "out", PostFormat.PHOTO, 4 / 5)
    assert (prep.width, prep.height) == (1000, 1250)
    assert any("ritagliata a 4:5" in n for n in prep.notes)


def test_crop_image_wide_to_191(tmp_path: Path) -> None:
    src = make_image(tmp_path / "wide.jpg", (2400, 1000), quality=95)
    prep = crop_image(src, tmp_path / "out", PostFormat.PHOTO, 1.91)
    assert abs(prep.width / prep.height - 1.91) < 0.01
    assert any("ritagliata" in n for n in prep.notes)
