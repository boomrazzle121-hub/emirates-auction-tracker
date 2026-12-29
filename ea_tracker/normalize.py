"""Small, dependency-free normalization helpers."""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlparse

from .config import SITE_UTC_OFFSET_HOURS, WEB_BASE

SITE_TZ = timezone(timedelta(hours=SITE_UTC_OFFSET_HOURS))
_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"

_HTML_BREAK_RE = re.compile(r"(?is)<(?:br\s*/?|/p|/div|/li|/tr|/h[1-6])>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_SCRIPT_RE = re.compile(r"(?is)<(script|style)[^>]*>.*?</\1>")
_MULTI_SPACE_RE = re.compile(r"[ \t\f\v\u00a0]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_IMAGE_TEMPLATE_RE = re.compile(r"w_\[w\],h_\[h\]")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(_ISO_FMT)


def utc_now_iso() -> str:
    return to_utc_iso(utc_now())


def parse_iso_utc(value) -> str | None:
    """Convert an API date or epoch timestamp into a sortable UTC ISO string."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        try:
            return to_utc_iso(datetime.fromtimestamp(ts, tz=timezone.utc))
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{10}(\.\d+)?", s) or re.fullmatch(r"\d{13}", s):
        return parse_iso_utc(float(s))
    try:
        if s.endswith("Z") or s.endswith("z"):
            dt = datetime.fromisoformat(s[:-1] + "+00:00")
        else:
            dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SITE_TZ)
    return to_utc_iso(dt)


def parse_int(value) -> int | None:
    """Parse '67,700 AED' or 67700 into 67700. Returns None when there is no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    s = str(value).strip()
    if not s:
        return None
    m = re.search(r"-?\d[\d,]*", s)
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def clean_inline(value) -> str | None:
    """Strip tags and collapse all whitespace onto one line."""
    if value is None:
        return None
    text = strip_html(str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def strip_html(value) -> str:
    """Turn a small HTML fragment from listing content into readable text."""
    if value is None:
        return ""
    text = str(value)
    text = _SCRIPT_RE.sub(" ", text)
    text = _HTML_BREAK_RE.sub("\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def clean_text(value) -> str | None:
    """Readable multi-line text, preserving paragraph breaks but dropping junk lines."""
    if value is None:
        return None
    text = strip_html(str(value))
    lines = [line.strip() for line in text.split("\n") if line.strip() and line.strip() != "|"]
    text = "\n".join(lines).strip()
    return text or None


def as_scalar_str(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        s = str(value).strip()
        return s or None
    return None


def absolute_url(url: str | None, base: str = WEB_BASE) -> str | None:
    if not url:
        return None
    # Some CMS document filenames contain stray tabs/newlines which urllib
    # rejects as invalid URL control characters.
    u = re.sub(r"[\x00-\x1f\x7f]", "", str(url)).strip()
    if not u:
        return None
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return base.rstrip("/") + u
    return u


def full_size_image_url(url: str, width: int = 1280, height: int = 960) -> str:
    """Ask the CDN for a reasonably sized original instead of the placeholder template."""
    if not url:
        return url
    u = str(url).strip()
    if _IMAGE_TEMPLATE_RE.search(u):
        return _IMAGE_TEMPLATE_RE.sub(f"w_{int(width)},h_{int(height)}", u, count=1)
    m = re.search(r"t_,w_\d+,h_\d+", u)
    if m:
        return u[: m.start()] + f"t_,w_{int(width)},h_{int(height)}" + u[m.end() :]
    return u


def safe_filename(name: str | None, fallback: str, max_len: int = 120) -> str:
    candidate = unquote(str(name or "")).strip()
    candidate = candidate.replace("\\", "/").split("/")[-1]
    candidate = re.sub(r"\s+", "_", candidate)
    candidate = _UNSAFE_FILENAME_RE.sub("_", candidate).strip(" ._")
    if not candidate:
        candidate = fallback
    if len(candidate) > max_len:
        stem, dot, ext = candidate.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            candidate = stem[: max_len - len(ext) - 1] + "." + ext
        else:
            candidate = candidate[:max_len]
    return candidate


def filename_from_url(url: str, fallback: str) -> str:
    try:
        path = urlparse(url).path
    except ValueError:
        path = ""
    base = unquote(path.rstrip("/").split("/")[-1]) if path else ""
    return safe_filename(base, fallback)


def plate_image_url(raw: dict, size: str = "300") -> str | None:
    """Plates have no gallery, but the site renders a generated PNG from these parts."""
    suffix = as_scalar_str(raw.get("cdnSuffixShortPlate"))
    code = as_scalar_str(raw.get("PlateCode"))
    number = as_scalar_str(raw.get("PlateNumber"))
    if not (suffix and code and number):
        return None
    return (
        "https://cdn.emiratesauction.com/PLATES/"
        f"{quote(suffix, safe='')}/{quote(str(size), safe='')}/"
        f"{quote(code, safe='')}/{quote(number, safe='')}.png"
    )


def fallback_detail_url(auction_type_id: int, lot_id: str, family: str | None = None) -> str:
    lot = quote(str(lot_id), safe="")
    if auction_type_id == 4 or family == "vehicles":
        return f"{WEB_BASE}/auctions/vehicles/{lot}/{auction_type_id}"
    if auction_type_id == 9 or family == "properties":
        return f"{WEB_BASE}/auctions/properties/{lot}/{auction_type_id}"
    if family == "plates_online":
        return f"{WEB_BASE}/auctions/plates/online/{lot}/{auction_type_id}"
    if family == "plates_buy_now":
        return f"{WEB_BASE}/auctions/plates/buy-now/{lot}/{auction_type_id}"
    if family == "plates_physical":
        return f"{WEB_BASE}/auctions/plates/physical/{lot}/{auction_type_id}"
    if auction_type_id == 39:
        return f"{WEB_BASE}/auctions/for-rent/{lot}/{auction_type_id}"
    return f"{WEB_BASE}/auctions/surplus/{lot}/{auction_type_id}"
