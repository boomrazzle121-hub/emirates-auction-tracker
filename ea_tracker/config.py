"""Static configuration and runtime settings."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

APP_VERSION = "1.0.0"
SCHEMA_VERSION = 1
PARSER_VERSION = 1

WEB_BASE = "https://www.emiratesauction.com"
API_BASE = "https://apiv8.emiratesauction.net"
SITE_UTC_OFFSET_HOURS = 4  # Asia/Dubai, no daylight saving

DEFAULT_REQUEST_DELAY = 0.2
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_IMAGE_WIDTH = 1280
DEFAULT_IMAGE_HEIGHT = 960
DEFAULT_MEDIA_RETENTION_DAYS = 0  # 0 = keep downloaded media forever
DEFAULT_MEDIA_ARCHIVE_CAP_GB = 8.5  # stop new media downloads near B2 free-tier limit; never delete
DEFAULT_IMAGE_FORMAT = "avif"
DEFAULT_IMAGE_QUALITY = 20
DEFAULT_IMAGE_MAX_EDGE = 360
DEFAULT_IMAGE_MODE = "cover"

# Number-plate lots are fully described by the listing API (number, code,
# pattern, price, bids). Their detail pages add nothing useful, and plate
# images are just a generated graphic of the text. Skip both to save storage.
PLATE_FAMILIES = frozenset({"plates_online", "plates_buy_now", "plates_physical"})
DETAIL_SKIP_FAMILIES = PLATE_FAMILIES
KNOWN_FAMILIES = frozenset(
    {
        "vehicles",
        "properties",
        "rentals",
        "surplus",
        "plates_online",
        "plates_buy_now",
        "plates_physical",
        "mobiles",
        "asset",
    }
)
# Store only one small cover image per property and per rental ("Spaces For
# Rent"); all other families' images are skipped (their documents are still
# downloaded). Override with EA_SKIP_IMAGE_FAMILIES / EA_IMAGE_MODE if you want
# a wider image archive.
DEFAULT_SKIP_IMAGE_FAMILIES = KNOWN_FAMILIES - {"properties", "rentals"}


def parse_family_list(raw: str | None, default: frozenset[str] = frozenset()) -> frozenset[str]:
    """Parse a comma-separated family list; blank keeps default, 'none' clears it."""
    if raw is None or not str(raw).strip():
        return default
    tokens = {part.strip().lower() for part in str(raw).split(",") if part.strip()}
    if tokens <= {"none", "off", "-"}:
        return frozenset()
    return frozenset(tokens)


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    contact: str = ""
    request_delay: float = DEFAULT_REQUEST_DELAY
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    image_width: int = DEFAULT_IMAGE_WIDTH
    image_height: int = DEFAULT_IMAGE_HEIGHT
    media_enabled: bool = True
    image_mode: str = DEFAULT_IMAGE_MODE  # "all" or "cover"
    media_public_url: str = ""
    optimize_images: bool = True
    image_format: str = DEFAULT_IMAGE_FORMAT  # "avif" (smallest) or "webp" (legacy fallback)
    image_max_edge: int = DEFAULT_IMAGE_MAX_EDGE  # longest stored edge in pixels; 0 = keep dimensions
    image_quality: int = DEFAULT_IMAGE_QUALITY  # 1-100; AVIF 20 at 360px keeps a compact permanent archive
    # Days to keep stored media after a lot ends/removes (0 = keep forever).
    # Only applied when object storage is configured; text history is always kept.
    media_retention_days: int = DEFAULT_MEDIA_RETENTION_DAYS
    # Permanent archive safety cap: once stored media reaches this many GB,
    # stop downloading new media instead of deleting anything. Text, price
    # history, and asset URLs keep accumulating forever. 0 = no cap.
    media_archive_cap_gb: float = DEFAULT_MEDIA_ARCHIVE_CAP_GB
    # Families whose gallery images are not downloaded (documents are kept).
    # Default skips plate families only; add "vehicles" for a tight-storage mode
    # that also skips cars & machinery photos.
    skip_image_families: frozenset[str] = DEFAULT_SKIP_IMAGE_FAMILIES

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ea.sqlite"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def health_path(self) -> Path:
        return self.data_dir / "health.json"

    @property
    def user_agent(self) -> str:
        suffix = f"; contact: {self.contact}" if self.contact else ""
        return f"EmiratesAuctionTracker/{APP_VERSION} (personal auction price archive{suffix})"

    @classmethod
    def from_env(
        cls,
        data_dir: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "Settings":
        env = os.environ if env is None else env
        raw_dir = data_dir if data_dir is not None else env.get("EA_DATA_DIR", "data")
        image_mode = (env.get("EA_IMAGE_MODE", DEFAULT_IMAGE_MODE) or DEFAULT_IMAGE_MODE).strip().lower()
        if image_mode not in ("all", "cover"):
            image_mode = "all"
        image_format = (env.get("EA_IMAGE_FORMAT", DEFAULT_IMAGE_FORMAT) or DEFAULT_IMAGE_FORMAT).strip().lower()
        if image_format not in ("webp", "avif"):
            image_format = DEFAULT_IMAGE_FORMAT
        raw_quality = env.get("EA_IMAGE_QUALITY")
        image_quality = DEFAULT_IMAGE_QUALITY if image_format == "avif" else 78
        if raw_quality is not None and str(raw_quality).strip() != "":
            image_quality = _env_int(env, "EA_IMAGE_QUALITY", image_quality)
        skip_images = parse_family_list(env.get("EA_SKIP_IMAGE_FAMILIES"), DEFAULT_SKIP_IMAGE_FAMILIES)
        return cls(
            data_dir=Path(raw_dir),
            contact=(env.get("EA_CONTACT", "") or "").strip(),
            request_delay=max(0.0, _env_float(env, "EA_REQUEST_DELAY", DEFAULT_REQUEST_DELAY)),
            timeout=max(5.0, _env_float(env, "EA_TIMEOUT", DEFAULT_TIMEOUT)),
            max_retries=max(1, _env_int(env, "EA_MAX_RETRIES", DEFAULT_MAX_RETRIES)),
            image_width=max(200, _env_int(env, "EA_IMAGE_WIDTH", DEFAULT_IMAGE_WIDTH)),
            image_height=max(150, _env_int(env, "EA_IMAGE_HEIGHT", DEFAULT_IMAGE_HEIGHT)),
            media_enabled=_env_bool(env, "EA_MEDIA_ENABLED", True),
            image_mode=image_mode,
            media_public_url=(env.get("EA_MEDIA_PUBLIC_URL", "") or "").rstrip("/"),
            optimize_images=_env_bool(env, "EA_OPTIMIZE_IMAGES", True),
            image_format=image_format,
            image_max_edge=max(0, _env_int(env, "EA_IMAGE_MAX_EDGE", DEFAULT_IMAGE_MAX_EDGE)),
            image_quality=min(100, max(1, image_quality)),
            media_retention_days=max(
                0, _env_int(env, "EA_MEDIA_RETENTION_DAYS", DEFAULT_MEDIA_RETENTION_DAYS)
            ),
            media_archive_cap_gb=max(
                0.0, _env_float(env, "EA_MEDIA_ARCHIVE_CAP_GB", DEFAULT_MEDIA_ARCHIVE_CAP_GB)
            ),
            skip_image_families=skip_images,
        )

    def with_overrides(self, **kwargs) -> "Settings":
        data = {
            "data_dir": self.data_dir,
            "contact": self.contact,
            "request_delay": self.request_delay,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "image_width": self.image_width,
            "image_height": self.image_height,
            "media_enabled": self.media_enabled,
            "image_mode": self.image_mode,
            "media_public_url": self.media_public_url,
            "optimize_images": self.optimize_images,
            "image_format": self.image_format,
            "image_max_edge": self.image_max_edge,
            "image_quality": self.image_quality,
            "media_retention_days": self.media_retention_days,
            "media_archive_cap_gb": self.media_archive_cap_gb,
            "skip_image_families": self.skip_image_families,
        }
        for key, value in kwargs.items():
            if value is None:
                continue
            if key == "data_dir":
                data[key] = Path(value)
            elif key == "skip_image_families":
                data[key] = (
                    parse_family_list(value, DEFAULT_SKIP_IMAGE_FAMILIES)
                    if isinstance(value, str)
                    else frozenset(str(v).strip().lower() for v in value if str(v).strip())
                )
            else:
                data[key] = value
        return Settings(**data)


# ---------------------------------------------------------------------------
# Auction sources
# ---------------------------------------------------------------------------

FAMILY_LABELS = {
    "vehicles": "Vehicles & Machinery",
    "properties": "Properties",
    "rentals": "Spaces For Rent",
    "surplus": "General Items & Special Auctions",
    "plates_online": "Number Plates - Online",
    "plates_buy_now": "Number Plates - Buy Now",
    "plates_physical": "Number Plates - Physical",
    "mobiles": "Etisalat Packages & #Tags",
    "asset": "Emirates Skywards",
}

CORE_FAMILIES = frozenset({"vehicles", "properties"})

AUCTION_TYPE_LABELS = {
    # Vehicles / machinery
    4: "Vehicles & Machinery",
    33: "Machinery (legacy)",
    50: "Vehicles - Physical",
    53: "Classic Cars",
    # Properties
    9: "Properties",
    # Surplus and special auctions
    5: "General Items",
    38: "Horses",
    39: "Spaces For Rent",
    40: "Jewellery & Watches",
    41: "General Items (Dubai Police)",
    45: "Expo 2020 Dubai",
    48: "DIFC",
    52: "Berth Leasing",
    59: "Dubai Customs",
    60: "Emirates Post",
    61: "Dubai Dates",
    64: "General Items (Abu Dhabi Police)",
    65: "Ships & Barges",
    68: "General Items (FJEO)",
    # Plates
    1: "Abu Dhabi Plates",
    2: "Abu Dhabi Plates (Physical)",
    7: "Umm Al Quwain Plates",
    12: "Fujairah Plates",
    14: "Fujairah Plates Buy Now",
    15: "Ras Al Khaimah Plates",
    16: "Ras Al Khaimah Plates Buy Now",
    18: "Umm Al Quwain Plates Buy Now",
    21: "Sharjah Plates",
    22: "Sharjah Plates (Physical)",
    23: "Sharjah Plates Buy Now",
    25: "Ajman Plates",
    27: "Ajman Plates Buy Now",
    28: "Ajman Plates (Physical)",
    46: "Dubai Plates",
    47: "Jet Ski Plates",
    58: "UAE Plates",
    # Plans / assets
    10: "Etisalat Plans (Physical)",
    11: "Etisalat Premium Packages",
    17: "Etisalat Plans Buy Now",
    63: "Emirates Skywards Memberships",
    122: "Etisalat #Tag",
    123: "Etisalat #Tag (Physical)",
    124: "Etisalat #Tag Buy Now",
}

# Types where a missing listing means "no longer for sale", not "auction ended".
BUY_NOW_TYPES = frozenset({14, 16, 18, 23, 27, 17, 124})


@dataclass(frozen=True)
class SourceSpec:
    family: str
    auction_type_id: int
    label: str
    endpoint: str
    payload_kind: str  # vehicles | properties | surplus | plates | mobiles | asset


# Only public auction types are listed here. Restricted/private sections
# (Kezad, Ajman University, etc.) are deliberately not probed.
_SOURCE_DEFS: list[tuple[str, int, str, str]] = [
    ("vehicles", 4, "/api/Vehicles", "vehicles"),
    ("vehicles", 33, "/api/Vehicles", "vehicles"),
    ("vehicles", 50, "/api/Vehicles", "vehicles"),
    ("vehicles", 53, "/api/Vehicles", "vehicles"),
    ("properties", 9, "/api/Properties", "properties"),
    ("surplus", 5, "/api/Surpluses", "surplus"),
    ("surplus", 38, "/api/Surpluses", "surplus"),
    ("rentals", 39, "/api/Surpluses", "surplus"),
    ("surplus", 40, "/api/Surpluses", "surplus"),
    ("surplus", 41, "/api/Surpluses", "surplus"),
    ("surplus", 45, "/api/Surpluses", "surplus"),
    ("surplus", 48, "/api/Surpluses", "surplus"),
    ("surplus", 52, "/api/Surpluses", "surplus"),
    ("surplus", 59, "/api/Surpluses", "surplus"),
    ("surplus", 60, "/api/Surpluses", "surplus"),
    ("surplus", 61, "/api/Surpluses", "surplus"),
    ("surplus", 64, "/api/Surpluses", "surplus"),
    ("surplus", 65, "/api/Surpluses", "surplus"),
    ("surplus", 68, "/api/Surpluses", "surplus"),
    ("plates_online", 1, "/api/Plates", "plates"),
    ("plates_online", 7, "/api/Plates", "plates"),
    ("plates_online", 12, "/api/Plates", "plates"),
    ("plates_online", 15, "/api/Plates", "plates"),
    ("plates_online", 21, "/api/Plates", "plates"),
    ("plates_online", 25, "/api/Plates", "plates"),
    ("plates_online", 46, "/api/Plates", "plates"),
    ("plates_online", 47, "/api/Plates", "plates"),
    ("plates_online", 58, "/api/Plates", "plates"),
    ("plates_buy_now", 14, "/api/PlatesBuyNow", "plates"),
    ("plates_buy_now", 16, "/api/PlatesBuyNow", "plates"),
    ("plates_buy_now", 18, "/api/PlatesBuyNow", "plates"),
    ("plates_buy_now", 23, "/api/PlatesBuyNow", "plates"),
    ("plates_buy_now", 27, "/api/PlatesBuyNow", "plates"),
    ("plates_physical", 2, "/api/PlatesPhysical", "plates"),
    ("plates_physical", 22, "/api/PlatesPhysical", "plates"),
    ("plates_physical", 28, "/api/PlatesPhysical", "plates"),
    ("mobiles", 10, "/api/Mobiles", "mobiles"),
    ("mobiles", 11, "/api/Mobiles", "mobiles"),
    ("mobiles", 17, "/api/Mobiles", "mobiles"),
    ("mobiles", 122, "/api/Mobiles", "mobiles"),
    ("mobiles", 123, "/api/Mobiles", "mobiles"),
    ("mobiles", 124, "/api/Mobiles", "mobiles"),
    ("asset", 63, "/api/asset", "asset"),
]

SOURCE_SPECS: tuple[SourceSpec, ...] = tuple(
    SourceSpec(
        family=family,
        auction_type_id=type_id,
        label=AUCTION_TYPE_LABELS.get(type_id, f"Auction type {type_id}"),
        endpoint=endpoint,
        payload_kind=payload_kind,
    )
    for family, type_id, endpoint, payload_kind in _SOURCE_DEFS
)

SOURCE_BY_TYPE: dict[int, SourceSpec] = {s.auction_type_id: s for s in SOURCE_SPECS}

# Properties whose auction ended can be reopened by bidding at least the
# advertised ReOpenPrice. They live in a separate "previous auctions" listing
# (/api/Properties with IsPrevious=true), not in the active properties list.
PREVIOUS_PROPERTIES_SPEC = SourceSpec(
    family="properties",
    auction_type_id=9,
    label="Properties - available for reopen",
    endpoint="/api/Properties",
    payload_kind="properties_previous",
)


_EMIRATE_NAMES = (
    "Abu Dhabi",
    "Dubai",
    "Sharjah",
    "Ajman",
    "Fujairah",
    "Ras Al Khaimah",
    "Umm Al Quwain",
)
_PLATE_CDN_EMIRATES = (
    ("fuj", "Fujairah"),
    ("rak", "Ras Al Khaimah"),
    ("umq", "Umm Al Quwain"),
    ("shj", "Sharjah"),
    ("ajm", "Ajman"),
    ("dxb", "Dubai"),
    ("dub", "Dubai"),
    ("abd", "Abu Dhabi"),
    ("abu", "Abu Dhabi"),
)


def plate_emirate(
    auction_type_id: int, main_image_url: str | None = None, label: str | None = None
) -> str | None:
    """Resolve a plate lot's emirate from its CDN prefix or auction-type label.

    Plate listing APIs omit ``EmirateName``; the generated plate image URL
    encodes the emirate (e.g. ``/PLATES/fujns/...`` = Fujairah), and the
    auction-type label names a single emirate for all buy-now types. Type 58
    ("UAE Plates") mixes emirates, so its CDN prefix is authoritative.
    """
    match = re.search(r"/plates/([a-z]+)", (main_image_url or "").lower())
    if match:
        for prefix, name in _PLATE_CDN_EMIRATES:
            if match.group(1).startswith(prefix):
                return name
    text = label or AUCTION_TYPE_LABELS.get(auction_type_id, "")
    for name in _EMIRATE_NAMES:
        if text.startswith(name):
            return name
    if "UAE Plates" in text or "Jet Ski" in text:
        return "UAE"
    return None


def family_for_type(type_id: int, default: str = "other") -> str:
    spec = SOURCE_BY_TYPE.get(type_id)
    return spec.family if spec else default


def label_for_type(type_id: int) -> str:
    return AUCTION_TYPE_LABELS.get(type_id, f"Auction type {type_id}")
