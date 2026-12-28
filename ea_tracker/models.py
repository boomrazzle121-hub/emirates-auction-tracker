"""Plain data containers shared across the tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ListingItem:
    auction_type_id: int
    lot_id: str
    family: str
    url: str | None
    title: str
    subtitle: str | None = None
    currency: str | None = "AED"
    current_price: int | None = None
    price_str: str | None = None
    bids: int | None = None
    min_increment: int | None = None
    ends_at: str | None = None
    end_raw: str | None = None
    is_buy_now: bool = False
    classification_id: int | None = None
    year: int | None = None
    area_sqft: float | None = None
    emirate: str | None = None
    location: str | None = None
    plate_number: str | None = None
    plate_code: str | None = None
    plate_pattern: str | None = None
    main_image_url: str | None = None
    # Extra fields used by the "properties available for reopen" listing.
    description: str | None = None
    reopen_price: int | None = None
    reopen_price_str: str | None = None
    remove_at: str | None = None


@dataclass
class ParsedAsset:
    kind: str  # "image" or "document"
    position: int
    source_url: str
    download_url: str
    title: str | None = None
    filename: str | None = None


@dataclass
class ParsedDetail:
    auction_type_id: int
    lot_id: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    currency: str | None = "AED"
    price: int | None = None
    price_str: str | None = None
    bids: int | None = None
    min_increment: int | None = None
    ends_at: str | None = None
    end_raw: str | None = None
    classification_id: int | None = None
    year: int | None = None
    make: str | None = None
    model: str | None = None
    odometer_km: int | None = None
    odometer_raw: str | None = None
    area_sqft: float | None = None
    emirate: str | None = None
    location: str | None = None
    plate_number: str | None = None
    plate_code: str | None = None
    plate_pattern: str | None = None
    main_image_url: str | None = None
    specs: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    images: list[ParsedAsset] = field(default_factory=list)
    documents: list[ParsedAsset] = field(default_factory=list)


@dataclass
class UpsertResult:
    item_id: int
    is_new: bool
    changed: bool
    event: str = "listing"
    extended: bool = False
    reopened: bool = False


@dataclass
class DetailSaveResult:
    item_id: int
    is_new: bool
    assets_seen: int


@dataclass
class MediaStats:
    attempted: int = 0
    downloaded: int = 0
    failed: int = 0
    bytes_downloaded: int = 0
    reached_budget: bool = False
