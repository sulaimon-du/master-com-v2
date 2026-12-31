"""Upload image pipeline: validate, strip metadata, re-encode to WebP.

Pure functions: no database, storage or settings. Callers map ``ImageError.code``
to user-facing text; the exception messages never contain user data.
"""

import io
import math
import threading
import warnings
from dataclasses import dataclass
from typing import BinaryIO, Literal

from PIL import Image, ImageOps

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# 24 MP (6000 x 4000) for PNG and WebP: they decode at full size, about 72 MB as RGB (week 12,
# A5). A JPEG decodes through `draft()` at 1/2 to 1/8 scale, so it may be larger: 50 MP covers
# "full resolution" phone shots (review M2) and still decodes to a few MB.
MAX_PIXELS = 24_000_000
JPEG_MAX_PIXELS = 50_000_000
PORTFOLIO_LONG_SIDE = 1600
THUMB_LONG_SIDE = 400
AVATAR_SIZE = 400
WEBP_QUALITY = 80

# Pillow's own guard is a second line of defence behind our explicit per-format check.
Image.MAX_IMAGE_PIXELS = JPEG_MAX_PIXELS

# "busy": no decode slot came free in time (review M3); the user may simply retry.
ErrorCode = Literal["type", "size", "pixels", "unreadable", "busy"]

_CHUNK = 64 * 1024

# At most two images decode at once in this process, whatever the threadpool size: a decoded
# image is tens of MB and the web container is small (week 12, A5 / audit-3 I3).
_SLOTS = threading.BoundedSemaphore(2)
# A waiting upload holds a threadpool thread, so it waits at most this long (review M3).
SLOT_TIMEOUT = 20.0


class ImageError(Exception):
    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code)
        self.code: ErrorCode = code


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes
    width: int
    height: int


def read_limited(stream: BinaryIO) -> bytes:
    """Read at most MAX_UPLOAD_BYTES; fail as soon as the stream exceeds it."""
    buf = bytearray()
    while chunk := stream.read(_CHUNK):
        buf.extend(chunk)
        if len(buf) > MAX_UPLOAD_BYTES:
            raise ImageError("size")
    return bytes(buf)


def _sniff(data: bytes) -> bool:
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def _to_rgb(img: Image.Image) -> Image.Image:
    """Flatten any mode (alpha, palette, 16-bit, CMYK) to RGB on a white ground."""
    if img.mode == "RGB":
        return img  # no copy
    if img.mode in ("I;16", "I;16L", "I;16B", "I"):
        img = img.point(lambda v: v / 256).convert("L")
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        base = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(base, rgba).convert("RGB")
    return img.convert("RGB")


def _encode(img: Image.Image) -> ProcessedImage:
    buf = io.BytesIO()
    # No exif/icc_profile/xmp passed, so none is written.
    img.save(buf, "WEBP", quality=WEBP_QUALITY)
    return ProcessedImage(buf.getvalue(), img.width, img.height)


def _decode(data: bytes, side: int, *, cover: bool = False) -> Image.Image:
    """Validate and decode to an upright RGB image with no metadata.

    The output needs a long side of `side` (or, with `cover`, a short side of `side`). A JPEG is
    decoded at the smallest DCT scale (1/2, 1/4, 1/8) that still gives that much, so the result
    looks the same but the decoded image takes up to 64 times less memory.
    """
    if not _sniff(data):
        raise ImageError("type")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data))
            limit = JPEG_MAX_PIXELS if img.format == "JPEG" else MAX_PIXELS
            if img.width * img.height > limit:
                raise ImageError("pixels")
            ratio = side / (min(img.size) if cover else max(img.size))
            if ratio < 1:  # JPEG only; a no-op for the other formats
                img.draft(None, (math.ceil(img.width * ratio), math.ceil(img.height * ratio)))
            img.load()
            ImageOps.exif_transpose(img, in_place=True)
            return _to_rgb(img)
    except ImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageError("pixels") from None
    except Exception:
        raise ImageError("unreadable") from None


def _guard(fn, data: bytes):
    try:
        return fn(data)
    except ImageError:
        raise
    except Exception:
        raise ImageError("unreadable") from None


def _portfolio(data: bytes) -> tuple[ProcessedImage, ProcessedImage]:
    # Resized in place, then the thumbnail comes from the (small) full size: no second
    # full-resolution copy.
    full = _decode(data, PORTFOLIO_LONG_SIDE)
    full.thumbnail((PORTFOLIO_LONG_SIDE, PORTFOLIO_LONG_SIDE), Image.Resampling.LANCZOS)
    thumb = full.copy()
    thumb.thumbnail((THUMB_LONG_SIDE, THUMB_LONG_SIDE), Image.Resampling.LANCZOS)
    return _encode(full), _encode(thumb)


def _avatar(data: bytes) -> ProcessedImage:
    img = _decode(data, AVATAR_SIZE, cover=True)
    square = ImageOps.fit(
        img, (AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS, centering=(0.5, 0.5)
    )
    return _encode(square)


def _slot() -> None:
    """Take a decode slot, or give up after SLOT_TIMEOUT seconds with `busy`."""
    if not _SLOTS.acquire(timeout=SLOT_TIMEOUT):
        raise ImageError("busy")


def process_portfolio(data: bytes) -> tuple[ProcessedImage, ProcessedImage]:
    """Return (full, thumbnail): long side 1600 / 400, never upscaled."""
    _slot()
    try:
        return _guard(_portfolio, data)
    finally:
        _SLOTS.release()


def process_avatar(data: bytes) -> ProcessedImage:
    """Return a 400x400 centre-cropped WebP."""
    _slot()
    try:
        return _guard(_avatar, data)
    finally:
        _SLOTS.release()
