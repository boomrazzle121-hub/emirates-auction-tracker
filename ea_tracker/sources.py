"""Listing API payloads, paging, and normalization into ListingItem."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .config import (
    API_BASE,
    BUY_NOW_TYPES,
    PLATE_FAMILIES,
    PREVIOUS_PROPERTIES_SPEC,
    SOURCE_SPECS,
    WEB_BASE,
    SourceSpec,
    label_for_type,
    plate_emirate,
)
from .models import ListingItem
from .net import HttpClient
from .normalize import (
    absolute_url,
    as_scalar_str,
    clean_inline,
    clean_text,
    fallback_detail_url,
    parse_float,
    parse_int,
    parse_iso_utc,
    plate_image_url,
)

logger = logging.getLogger("ea_tracker.sources")

# The listing APIs accept large pages (verified up to 1000 vehicles in one
# response). Big pages mean fewer requests and fast closing-time polling.
DEFAULT_PAGE_SIZE = 1000

API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Source": "web",
    "Lang": "en",
    "Origin": WEB_BASE,
    "Referer": WEB_BASE + "/",
}


def _f(selected: list | None = None, *, strings: bool = False) -> dict[str, Any]:
    values = list(selected or [])
    if strings:
        values = [str(v) for v in values]
    return {"Filter": values, "IsSelected": bool(values)}


def build_payload(
    payload_kind: str, auction_type_id: int, page_index: int, page_size: int = DEFAULT_PAGE_SIZE
) -> dict[str, Any]:
    """Build the exact request body the site's Next.js client sends for each listing page."""
    page_size = max(1, int(page_size))
    if payload_kind == "vehicles":
        return {
            "VehicleFilterRequest": {
                "CategoryIds": _f(),
                "Types": _f(),
                "EndDates": _f(),
                "Makes": _f(strings=True),
                "Models": _f(strings=True),
                "Prices": {"Filter": [], "IsSelected": False},
                "Mileages": {"Filter": [], "IsSelected": False},
                "Years": {"Filter": [], "IsSelected": False},
                "SearchKey": "",
                "AuctionTypeId": int(auction_type_id),
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
    if payload_kind in ("properties", "properties_previous"):
        payload = {
            "PropertyFilterRequest": {
                "CategoryIds": _f(),
                "EmiratesIds": _f(),
                "GccIds": _f(),
                "EndDates": _f(),
                "Areas": {"Filter": [], "IsSelected": False},
                "Prices": {"From": "", "To": ""},
                "SearchKey": "",
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
        if payload_kind == "properties_previous":
            # Same /api/Properties endpoint as the /previousauctions page uses.
            payload["IsPrevious"] = True
        return payload
    if payload_kind == "surplus":
        return {
            "SurplusFilterRequest": {
                "Categories": _f(),
                "Providers": _f(),
                "City": _f(),
                "EndDates": _f(),
                "Prices": {"From": "", "To": ""},
                "SearchKey": "",
                "AuctionTypeId": int(auction_type_id),
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
    if payload_kind == "plates":
        return {
            "PlateFilterRequest": {
                "PlateTypeIds": _f(),
                "PlateNumberDigitsCount": _f(),
                "Codes": _f(),
                "Patterns": _f(),
                "EndDates": _f(),
                "Prices": {"From": "", "To": ""},
                "SearchKey": "",
                "IsExactSearch": False,
                "AuctionTypeId": int(auction_type_id),
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
    if payload_kind == "mobiles":
        return {
            "MobilePlansFilterRequest": {
                "AuctionTypeId": int(auction_type_id),
                "SearchKey": "",
                "CategoryIds": _f(),
                "MobileCodes": _f(strings=True),
                "Number_DigitsCount": _f(),
                "EndDates": _f(strings=True),
                "Prices": {"From": "", "To": ""},
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
    if payload_kind == "asset":
        return {
            "AssetFilterRequest": {
                "AuctionTypeId": int(auction_type_id),
                "SearchKey": "",
                "SkywardMembershipIds": _f(),
                "Codes": _f(strings=True),
                "EndDates": _f(strings=True),
                "Prices": {"From": "", "To": ""},
            },
            "PageSize": page_size,
            "PageIndex": int(page_index),
            "OrderByColumn": "",
            "IsDesc": False,
        }
    raise ValueError(f"Unknown payload kind: {payload_kind}")


@dataclass
class FetchOutcome:
    spec: SourceSpec
    status: str  # ok | inactive | auth_denied | failed
    items: list[ListingItem]
    http_status: int | None = None
    total_count: int | None = None
    error: str | None = None

    @property
    def complete(self) -> bool:
        return self.status in ("ok", "inactive")


def normalize_listing_item(raw: dict[str, Any], spec: SourceSpec) -> ListingItem | None:
    if not isinstance(raw, dict):
        return None
    # Prefer the auction item id used in sharing links. For some property
    # records `Lot` is the underlying property id, while detail pages use `Id`.
    lot = raw.get("Id")
    if lot in (None, "", 0):
        lot = raw.get("Lot")
    if lot in (None, "", 0):
        lot = raw.get("PropertyId")
    if lot in (None, ""):
        return None
    lot_id = str(lot).strip()
    type_id = spec.auction_type_id

    title = (
        clean_inline(raw.get("Title"))
        or clean_inline(raw.get("EventTitle"))
        or clean_inline(raw.get("FullTitle"))
        or clean_inline(raw.get("PhysicalTitle"))
    )
    plate_code = as_scalar_str(raw.get("PlateCode"))
    plate_number = as_scalar_str(raw.get("PlateNumber"))
    if not title and plate_number:
        title = f"Plate {plate_code or ''} {plate_number}".strip()
    if not title:
        title = f"{spec.label} lot {lot_id}"

    price_str = as_scalar_str(raw.get("CurrentPriceStr"))
    price = parse_int(price_str)
    if price is None:
        price = parse_int(raw.get("CurrentPrice"))
        if price is not None:
            price_str = f"{price:,}"

    bids = parse_int(raw.get("Bids")) if raw.get("Bids") is not None else None
    end_raw = as_scalar_str(raw.get("EndDate"))
    ends_at = parse_iso_utc(end_raw) if end_raw else None
    if ends_at is None and raw.get("EndDateTimestamp") is not None:
        ends_at = parse_iso_utc(raw.get("EndDateTimestamp"))
        if end_raw is None:
            end_raw = str(raw.get("EndDateTimestamp"))

    url = absolute_url(as_scalar_str(raw.get("SharingLink")))
    if not url:
        url = fallback_detail_url(type_id, lot_id, spec.family)

    main_image = as_scalar_str(raw.get("MainImage"))
    if not main_image:
        images = raw.get("Images")
        if isinstance(images, list) and images:
            first = images[0]
            if isinstance(first, str):
                main_image = first
            elif isinstance(first, dict):
                main_image = as_scalar_str(first.get("ImageLink") or first.get("Url"))
    if not main_image and type_id in (1, 2, 7, 12, 14, 15, 16, 18, 21, 22, 23, 25, 27, 28, 46, 47, 58):
        main_image = plate_image_url(raw)

    year = parse_int(raw.get("Year"))
    if year is not None and not (1900 <= year <= 2100):
        year = None

    emirate = as_scalar_str(raw.get("EmirateName"))
    if not emirate and spec.family in PLATE_FAMILIES:
        emirate = plate_emirate(type_id, main_image, spec.label)
    location = clean_inline(raw.get("Address"))

    # "Properties available for reopen" listing (IsPrevious=true): ended
    # properties whose auction can be reopened by bidding the ReOpenPrice.
    reopen_price = None
    reopen_price_str = as_scalar_str(raw.get("ReOpenPriceStr"))
    remove_at = None
    description = None
    if spec.payload_kind == "properties_previous" or raw.get("ReOpenPrice") is not None:
        reopen_price = parse_int(raw.get("ReOpenPrice"))
        if reopen_price is None:
            reopen_price = parse_int(reopen_price_str)
        if reopen_price is not None and not reopen_price_str:
            reopen_price_str = f"{reopen_price:,}"
        if raw.get("DateToRemoveTimestamp") is not None:
            remove_at = parse_iso_utc(raw.get("DateToRemoveTimestamp"))
        description = clean_text(raw.get("Description"))

    return ListingItem(
        auction_type_id=type_id,
        lot_id=lot_id,
        family=spec.family,
        url=url,
        title=title,
        subtitle=clean_inline(raw.get("FullSubTitle")),
        currency=as_scalar_str(raw.get("Currency")) or "AED",
        current_price=price,
        price_str=price_str,
        bids=bids,
        min_increment=parse_int(raw.get("MinIncrement")),
        ends_at=ends_at,
        end_raw=end_raw,
        is_buy_now=type_id in BUY_NOW_TYPES,
        classification_id=parse_int(raw.get("ClassificationId")),
        year=year,
        area_sqft=parse_float(raw.get("AreaInFoot")),
        emirate=emirate,
        location=location,
        plate_number=plate_number,
        plate_code=plate_code,
        plate_pattern=as_scalar_str(raw.get("PlatePattern")),
        main_image_url=absolute_url(main_image) if main_image else None,
        description=description,
        reopen_price=reopen_price,
        reopen_price_str=reopen_price_str,
        remove_at=remove_at,
    )


def fetch_source(
    http: HttpClient,
    spec: SourceSpec,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = 100,
) -> FetchOutcome:
    """Pull every page for one auction type. Never raises for HTTP/network problems."""
    url = API_BASE + spec.endpoint
    items: list[ListingItem] = []
    seen: set[str] = set()
    total_count: int | None = None
    page = 0
    while page < max_pages:
        payload = build_payload(spec.payload_kind, spec.auction_type_id, page, page_size)
        resp = http.post_json(url, payload, headers=API_HEADERS)
        status = resp.status

        if status == 204:
            if page == 0:
                return FetchOutcome(spec=spec, status="inactive", items=[], http_status=status)
            break
        if status in (401, 403):
            if page == 0:
                return FetchOutcome(
                    spec=spec,
                    status="auth_denied",
                    items=[],
                    http_status=status,
                    error=resp.error or f"HTTP {status}",
                )
            return FetchOutcome(
                spec=spec,
                status="failed",
                items=[],
                http_status=status,
                error=f"HTTP {status} on page {page}",
            )
        if status in (400, 404):
            body_code = None
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    body_code = parsed.get("Code")
            except Exception:
                parsed = None
            if page == 0:
                return FetchOutcome(
                    spec=spec,
                    status="inactive",
                    items=[],
                    http_status=status,
                    error=f"HTTP {status}" + (f" code {body_code}" if body_code is not None else ""),
                )
            return FetchOutcome(
                spec=spec,
                status="failed",
                items=[],
                http_status=status,
                error=f"HTTP {status} on page {page}",
            )
        if status != 200:
            return FetchOutcome(
                spec=spec,
                status="failed",
                items=[],
                http_status=status,
                error=resp.error or f"HTTP {status}",
            )
        if not resp.body:
            if page == 0:
                return FetchOutcome(spec=spec, status="ok", items=[], http_status=status, total_count=0)
            break
        try:
            data = resp.json()
        except Exception as exc:
            return FetchOutcome(
                spec=spec,
                status="failed",
                items=[],
                http_status=status,
                error=f"Invalid JSON: {exc}",
            )
        if not isinstance(data, dict):
            return FetchOutcome(
                spec=spec, status="failed", items=[], http_status=status, error="JSON root is not an object"
            )
        batch = data.get("Data")
        if batch is None or not isinstance(batch, list):
            if page == 0 and (data.get("Code") is not None or data.get("Title")):
                # e.g. {"Title": "Currently no auction running", "Code": 212}
                return FetchOutcome(
                    spec=spec,
                    status="inactive",
                    items=[],
                    http_status=status,
                    error=f"code {data.get('Code')}",
                )
            return FetchOutcome(
                spec=spec,
                status="failed",
                items=[],
                http_status=status,
                error="Response has no Data list",
            )
        if page == 0:
            total_count = parse_int(data.get("TotalCount"))
        if not batch:
            break
        for raw in batch:
            item = normalize_listing_item(raw, spec)
            if item is None or item.lot_id in seen:
                continue
            seen.add(item.lot_id)
            items.append(item)
        total_count = parse_int(data.get("TotalCount")) or total_count
        if total_count is not None and len(items) >= total_count:
            break
        if len(batch) < page_size and (total_count is None or len(items) >= total_count):
            break
        page += 1
    else:
        logger.warning("%s (%s): reached max_pages=%d", label_for_type(spec.auction_type_id), spec.endpoint, max_pages)
    return FetchOutcome(spec=spec, status="ok", items=items, http_status=200, total_count=total_count)


def fetch_previous_properties(http: HttpClient, *, page_size: int = DEFAULT_PAGE_SIZE) -> FetchOutcome:
    """Fetch the 'Properties available for Re Open' listing (ended properties that can reopen)."""
    return fetch_source(http, PREVIOUS_PROPERTIES_SPEC, page_size=page_size)


def pull_all_sources(http: HttpClient) -> list[FetchOutcome]:
    outcomes: list[FetchOutcome] = []
    for spec in SOURCE_SPECS:
        outcome = fetch_source(http, spec)
        outcomes.append(outcome)
        if outcome.status == "ok" and outcome.items:
            logger.info(
                "listing %-16s type=%-3d seen=%-4d total=%s",
                spec.family,
                spec.auction_type_id,
                len(outcome.items),
                outcome.total_count,
            )
        elif outcome.status == "failed":
            logger.warning(
                "listing FAILED %-16s type=%d: %s",
                spec.family,
                spec.auction_type_id,
                outcome.error,
            )
    return outcomes
