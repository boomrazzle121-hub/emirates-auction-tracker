"""Optional image optimization (AVIF, with WebP fallback) when Pillow is present.

The tracker ships with no required third-party packages, so this module only
uses Pillow when it can be imported. Local runs without Pillow, test images
that do not shrink, and the CI workflow when the optimizer is disabled all keep
the validated original bytes.

AVIF at quality 50 is the default: on live Emirates Auction galleries it is
about 40-45% smaller than WebP at quality 78 (roughly 31-39 KB vs 55-64 KB at
960 px) at visually comparable quality. If Pillow was built without an AVIF
encoder, the same image is saved as WebP instead, so compression never
silently degrades to storing raw CDN JPEGs.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

logger = logging.getLogger("ea_tracker.images")

_OPTIMIZABLE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_FORMAT_INFO = {
    "webp": ("WEBP", "image/webp", "webp"),
    "avif": ("AVIF", "image/avif", "avif"),
}
_WEBP_FALLBACK_QUALITY = 70

_no_pillow_logged = False


@dataclass(frozen=True)
class OptimizedImage:
    body: bytes
    content_type: str
    ext: str


def _load_pil():
    try:
        from PIL import Image, ImageOps

        return Image, ImageOps
    except Exception:
        return None


def _warn_no_pillow() -> None:
    global _no_pillow_logged
    if not _no_pillow_logged:
        _no_pillow_logged = True
        logger.info(
            "Pillow is not installed; images will be stored as downloaded "
            "(pip install pillow enables AVIF/WebP optimization)"
        )


def _save_image(im, pil_format: str, quality: int) -> bytes:
    """Encode one in-memory image; separated so tests can simulate missing encoders."""
    out = io.BytesIO()
    if pil_format == "WEBP":
        im.save(out, "WEBP", quality=quality, method=6)
    elif pil_format == "AVIF":
        im.save(out, "AVIF", quality=quality)
    else:
        raise ValueError(f"unsupported format: {pil_format}")
    return out.getvalue()


def optimize_image(
    body: bytes,
    content_type: str,
    *,
    fmt: str = "avif",
    max_edge: int = 960,
    quality: int = 50,
) -> OptimizedImage | None:
    """Return a smaller AVIF/WebP rendition, or None to keep the original bytes.

    Never raises: missing Pillow, vector/animated formats, or decode errors
    return None so callers keep the already-validated original asset. When AVIF
    encoding is unavailable (older Pillow or a build without libavif), WebP is
    used as a fallback before giving up.
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype not in _OPTIMIZABLE_TYPES:
        return None
    info = _FORMAT_INFO.get((fmt or "avif").strip().lower())
    if info is None:
        return None
    pil = _load_pil()
    if pil is None:
        _warn_no_pillow()
        return None
    Image, ImageOps = pil
    quality = min(100, max(1, int(quality)))
    try:
        with Image.open(io.BytesIO(body)) as im:
            if getattr(im, "is_animated", False):
                return None
            im = ImageOps.exif_transpose(im)
            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            im = im.convert("RGBA" if has_alpha else "RGB")
            if max_edge > 0 and max(im.size) > max_edge:
                scale = max_edge / float(max(im.size))
                size = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
                im = im.resize(size, Image.Resampling.LANCZOS)
            pil_format, out_type, out_ext = info
            try:
                data = _save_image(im, pil_format, quality)
            except Exception as exc:
                if pil_format != "AVIF":
                    raise
                logger.debug("AVIF encoding unavailable (%s); falling back to WebP", type(exc).__name__)
                pil_format, out_type, out_ext = _FORMAT_INFO["webp"]
                data = _save_image(im, pil_format, _WEBP_FALLBACK_QUALITY)
    except Exception as exc:
        logger.debug("image optimization skipped (%s): %s", type(exc).__name__, exc)
        return None
    if not data or len(data) >= len(body):
        return None
    return OptimizedImage(body=data, content_type=out_type, ext=out_ext)
