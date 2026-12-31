"""Download listing images and documents into a content-addressed media store."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Iterable

from .config import WEB_BASE, Settings, family_for_type
from .images import optimize_image
from .models import MediaStats, ParsedDetail
from .net import HttpClient
from .normalize import utc_now_iso
from .store import Store

logger = logging.getLogger("ea_tracker.media")

IMAGE_MAX_BYTES = 25 * 1024 * 1024
DOCUMENT_MAX_BYTES = 60 * 1024 * 1024

_IMAGE_EXT_BY_TYPE = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/avif": "avif",
    "image/heic": "heic",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.ms-excel": "xls",
    "application/zip": "zip",
    "application/octet-stream": "bin",
}
_DOC_ALLOWED_TYPES = frozenset(
    {
        "application/pdf",
        "application/octet-stream",
        "application/msword",
        "application/vnd.ms-excel",
        "application/zip",
        "application/x-zip-compressed",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
)


def _looks_like_html(body: bytes) -> bool:
    head = body[:1024].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head[:200]


def _sniff(body: bytes, declared_type: str | None, kind: str, url: str) -> tuple[str | None, str | None]:
    """Return (content_type, extension) when the bytes are a valid asset, else (None, error)."""
    if not body:
        return None, "empty response body"
    if _looks_like_html(body):
        return None, "server returned HTML instead of the file"
    declared = (declared_type or "").split(";")[0].strip().lower()

    if body.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp", "webp"
    if len(body) >= 12 and body[4:8] == b"ftyp":
        brand = body[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif", "avif"
        if brand in (b"heic", b"heix", b"hevc", b"mif1"):
            return "image/heic", "heic"
    head = body[:512].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml", "svg"

    if kind == "image":
        if declared.startswith("image/") and declared in _IMAGE_EXT_BY_TYPE:
            ext = _IMAGE_EXT_BY_TYPE[declared]
            return declared, ext
        return None, f"not a recognized image (content-type={declared or 'missing'})"

    # Documents: accept known binary document types even when magic isn't covered above.
    if declared in _DOC_ALLOWED_TYPES:
        ext = _IMAGE_EXT_BY_TYPE.get(declared, "bin")
        if declared == "application/octet-stream":
            url_ext = _ext_from_url(url)
            if url_ext in ("pdf", "doc", "docx", "xls", "xlsx", "zip", "csv", "txt"):
                ext = url_ext
            if ext == "pdf":
                return None, "declared PDF but missing %PDF header"
        return declared, ext
    if body.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "application/msword", "doc"
    if body.startswith(b"PK\x03\x04"):
        url_ext = _ext_from_url(url) or "zip"
        return "application/zip", url_ext
    return None, f"not a recognized document (content-type={declared or 'missing'})"


def _ext_from_url(url: str) -> str | None:
    m = re.search(r"\.([A-Za-z0-9]{2,5})(?:[?#].*)?$", url or "")
    return m.group(1).lower() if m else None


def apply_image_policy(
    detail: ParsedDetail, skip_families: Iterable[str], image_mode: str = "all"
) -> int:
    """Drop gallery images of skipped families in place; documents are always kept.

    In ``cover`` mode only the first image (position 0) survives. Plate lots
    carry their full data as text (number, code, pattern, price), so their
    generated plate graphic is not worth storing. Returns images dropped.
    """
    fams = {str(f).strip().lower() for f in skip_families if str(f).strip()}
    before = len(detail.images)
    family = family_for_type(detail.auction_type_id)
    if family in fams:
        detail.images = []
    elif (image_mode or "all").strip().lower() == "cover":
        detail.images = [img for img in detail.images if img.position == 0]
    return before - len(detail.images)


def download_pending(
    store: Store,
    http: HttpClient,
    settings: Settings,
    *,
    max_files: int = 250,
    max_mb: int = 250,
    image_mode: str | None = None,
) -> MediaStats:
    mode = (image_mode or settings.image_mode or "all").strip().lower()
    if mode not in ("all", "cover"):
        mode = "all"
    max_files = max(0, int(max_files))
    max_bytes = max(0, int(max_mb)) * 1024 * 1024
    fetch_limit = 100000 if max_files == 0 else max(1000, max_files * 6 + 50)
    cap_bytes = max(0.0, float(settings.media_archive_cap_gb)) * 1024 * 1024 * 1024
    used_bytes = int(
        store.conn.execute(
            "SELECT COALESCE(SUM(bytes), 0) FROM assets WHERE status = 'downloaded'"
        ).fetchone()[0]
    )
    stats = MediaStats()
    if cap_bytes > 0:
        if used_bytes >= cap_bytes:
            logger.info(
                "media: permanent archive cap reached (%.2f GB of %.2f GB); keeping all stored files, pausing new downloads",
                used_bytes / (1024**3),
                settings.media_archive_cap_gb,
            )
            stats.reached_budget = True
            return stats
        max_bytes = min(max_bytes, int(cap_bytes - used_bytes)) if max_bytes > 0 else int(cap_bytes - used_bytes)
    rows = store.pending_assets_for_download(
        mode, limit=fetch_limit, skip_image_families=settings.skip_image_families
    )
    if not rows:
        logger.info("media: nothing pending")
        return stats

    for asset in rows:
        if max_files > 0 and stats.attempted >= max_files:
            stats.reached_budget = True
            break
        if max_bytes > 0 and stats.bytes_downloaded >= max_bytes:
            stats.reached_budget = True
            break
        stats.attempted += 1
        kind = asset["kind"]
        asset_id = int(asset["id"])
        url = asset["download_url"] or asset["source_url"]
        limit_bytes = IMAGE_MAX_BYTES if kind == "image" else DOCUMENT_MAX_BYTES
        resp = http.get(
            url,
            headers={"Referer": WEB_BASE + "/", "Accept": "*/*"},
            max_bytes=limit_bytes,
        )
        now_iso = utc_now_iso()
        if resp.status != 200:
            err = resp.error or f"HTTP {resp.status}"
            logger.debug("media failed id=%s %s: %s", asset_id, kind, err)
            with store.conn:
                store.mark_asset_failed(asset_id, err, now_iso)
            stats.failed += 1
            continue
        content_type, ext_or_error = _sniff(resp.body, resp.headers.get("content-type"), kind, url)
        if content_type is None:
            with store.conn:
                store.mark_asset_failed(asset_id, ext_or_error or "invalid asset", now_iso)
            stats.failed += 1
            logger.debug("media rejected id=%s: %s", asset_id, ext_or_error)
            continue
        ext = ext_or_error or "bin"
        body = resp.body
        if kind == "image" and settings.optimize_images:
            optimized = optimize_image(
                body,
                content_type,
                fmt=settings.image_format,
                max_edge=settings.image_max_edge,
                quality=settings.image_quality,
            )
            if optimized is not None:
                body = optimized.body
                content_type = optimized.content_type
                ext = optimized.ext
        sha = hashlib.sha256(body).hexdigest()
        rel_path = f"media/{sha[:2]}/{sha}.{ext}"
        dest = settings.data_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists() or dest.stat().st_size != len(body):
            tmp = dest.with_name(dest.name + ".part")
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, dest)
        stats.bytes_downloaded += len(body)
        with store.conn:
            store.mark_asset_downloaded(
                asset_id,
                sha256=sha,
                stored_path=rel_path,
                content_type=content_type,
                size=len(body),
                now_iso=now_iso,
            )
        stats.downloaded += 1
        if stats.attempted % 50 == 0:
            logger.info(
                "media: attempted=%d downloaded=%d failed=%d bytes=%.1fMB",
                stats.attempted,
                stats.downloaded,
                stats.failed,
                stats.bytes_downloaded / (1024 * 1024),
            )

    logger.info(
        "media: attempted=%d downloaded=%d failed=%d bytes=%.2fMB%s",
        stats.attempted,
        stats.downloaded,
        stats.failed,
        stats.bytes_downloaded / (1024 * 1024),
        " (budget reached)" if stats.reached_budget else "",
    )
    return stats
