"""Parse lot detail pages from the server-rendered Next.js payload."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from .config import WEB_BASE
from .models import ParsedAsset, ParsedDetail
from .normalize import (
    absolute_url,
    as_scalar_str,
    clean_inline,
    clean_text,
    filename_from_url,
    full_size_image_url,
    parse_float,
    parse_int,
    parse_iso_utc,
    plate_image_url,
    safe_filename,
)

_NEXT_DATA_RE = re.compile(
    r"<script[^>]*\bid=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)


class DetailParseError(ValueError):
    """The page loaded but its embedded data could not be understood."""


def parse_next_data(html: str) -> dict[str, Any]:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        raise DetailParseError("__NEXT_DATA__ script not found")
    try:
        data = json.loads(m.group(1))
    except Exception as exc:
        raise DetailParseError(f"invalid __NEXT_DATA__ JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise DetailParseError("__NEXT_DATA__ root is not an object")
    return data


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _section_title(sec: dict) -> str:
    return clean_inline(sec.get("Title")) or ""


def _is_http_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _join_unique(parts: list[str | None]) -> str | None:
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        key = p.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return ", ".join(out) or None


def _image_url_from_obj(obj: Any) -> str | None:
    if isinstance(obj, str):
        return as_scalar_str(obj)
    if isinstance(obj, dict):
        return as_scalar_str(
            obj.get("ImageLink_Details")
            or obj.get("ImageLink")
            or obj.get("ImageLink_List")
            or obj.get("Url")
        )
    return None


def _document_url_from_group(group: dict) -> str | None:
    for key in ("Link", "PdfLink", "PDFLink", "FileLink", "File", "Url"):
        value = as_scalar_str(group.get(key))
        if value:
            return value
    return None


def parse_detail_html(
    html: str,
    url: str,
    *,
    image_width: int = 1280,
    image_height: int = 960,
) -> ParsedDetail | None:
    """Return a ParsedDetail, or None when the page has no lot details (e.g. it ended)."""
    next_data = parse_next_data(html)
    page_props = _as_dict(_as_dict(next_data.get("props")).get("pageProps"))
    fallback = page_props.get("fallback")
    if not isinstance(fallback, dict):
        return None
    details = fallback.get("detailsData")
    if not isinstance(details, dict):
        return None
    Data = details.get("Data")
    if not isinstance(Data, dict):
        return None

    type_id = parse_int(details.get("AuctionTypeId"))
    if type_id is None:
        raise DetailParseError("detailsData has no AuctionTypeId")
    # `Id` is the auction lot id used in URLs/listing APIs. For properties, `Lot`
    # is the underlying property id (a different number), so always prefer Id.
    lot_val = Data.get("Id")
    if lot_val in (None, "", 0):
        lot_val = Data.get("Lot")
    if lot_val in (None, "", 0):
        lot_val = Data.get("PropertyId")
    if lot_val in (None, ""):
        raise DetailParseError("detailsData has no Id/Lot")
    lot_id = str(lot_val).strip()

    sections = _as_list(Data.get("Sections"))

    # ------------------------------------------------------------------
    # Images
    # ------------------------------------------------------------------
    image_entries: list[tuple[str, str | None]] = []
    seen_images: set[str] = set()

    def add_image(value: Any, title: str | None = None) -> None:
        raw = _image_url_from_obj(value)
        u = absolute_url(raw)
        if not u or not _is_http_url(u) or u in seen_images:
            return
        seen_images.add(u)
        image_entries.append((u, title))

    add_image(Data.get("MainImage"))
    for sec in sections:
        if "gallery" not in _section_title(sec).lower():
            continue
        for group in _as_list(sec.get("OptionGroups")):
            if not isinstance(group, dict):
                continue
            title = clean_inline(group.get("TitleEn") or group.get("Title"))
            for img in _as_list(group.get("Images")):
                add_image(img, title)
    for img in _as_list(Data.get("Images")):
        add_image(img)

    if not image_entries:
        add_image(plate_image_url(Data))

    images: list[ParsedAsset] = []
    for pos, (source_url, title) in enumerate(image_entries):
        download_url = full_size_image_url(source_url, image_width, image_height)
        fallback_name = f"image_{pos + 1}.jpg"
        filename = filename_from_url(download_url, fallback_name)
        if "." not in filename:
            filename += ".jpg"
        images.append(
            ParsedAsset(
                kind="image",
                position=pos,
                source_url=source_url,
                download_url=download_url,
                title=title,
                filename=filename,
            )
        )

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------
    documents: list[ParsedAsset] = []
    seen_docs: set[str] = set()

    def add_document(value: str | None, title: str | None = None) -> None:
        u = absolute_url(value)
        if not u or not _is_http_url(u) or u in seen_docs:
            return
        seen_docs.add(u)
        pos = len(documents)
        fallback_name = f"document_{pos + 1}.pdf"
        filename = filename_from_url(u, fallback_name)
        if "." not in filename:
            filename += ".pdf"
        documents.append(
            ParsedAsset(
                kind="document",
                position=pos,
                source_url=u,
                download_url=u,
                title=clean_inline(title),
                filename=safe_filename(filename, fallback_name),
            )
        )

    for sec in sections:
        if "document" not in _section_title(sec).lower():
            continue
        for group in _as_list(sec.get("OptionGroups")):
            if not isinstance(group, dict):
                continue
            add_document(_document_url_from_group(group), clean_inline(group.get("Title")))
    main_pdf = as_scalar_str(Data.get("MainPDF"))
    if main_pdf:
        if main_pdf.startswith(("http://", "https://")):
            pdf_url = main_pdf
        else:
            pdf_url = f"https://cdn.emiratesauction.com/media/{main_pdf}/{lot_id}.pdf"
        add_document(pdf_url, "Inspection Report")

    # ------------------------------------------------------------------
    # Specs, highlights, tags, description
    # ------------------------------------------------------------------
    specs: dict[str, Any] = {}
    highlights: dict[str, Any] = {}
    for sec in sections:
        st = _section_title(sec).lower()
        is_spec = "specification" in st
        is_highlight = st == "highlights"
        if not (is_spec or is_highlight):
            continue
        for group in _as_list(sec.get("OptionGroups")):
            if not isinstance(group, dict):
                continue
            key = clean_inline(group.get("Title"))
            if not key:
                continue
            if is_highlight:
                opts = [
                    clean_text(o.get("Title"))
                    for o in _as_list(group.get("Options"))
                    if isinstance(o, dict) and clean_text(o.get("Title"))
                ]
                if opts:
                    highlights[key] = opts
                continue
            value = clean_text(group.get("Value")) if "Value" in group else None
            if not value:
                opts = [
                    clean_text(o.get("Title"))
                    for o in _as_list(group.get("Options"))
                    if isinstance(o, dict) and clean_text(o.get("Title"))
                ]
                if opts:
                    value = "\n".join(opts)
            if value and (key not in specs or not specs[key]):
                specs[key] = value

    tags: list[dict[str, str]] = []
    for tag in _as_list(Data.get("Tags")):
        if not isinstance(tag, dict):
            continue
        name = clean_inline(tag.get("TagName"))
        value = clean_inline(tag.get("Title"))
        if name or value:
            tags.append({"name": name or "", "value": value or ""})

    description = clean_text(Data.get("Description"))
    if not description:
        parts: list[str] = []
        for sec in sections:
            if _section_title(sec).lower() != "description":
                continue
            for group in _as_list(sec.get("OptionGroups")):
                if not isinstance(group, dict):
                    continue
                gt = clean_text(group.get("Title"))
                if gt:
                    parts.append(gt)
                for opt in _as_list(group.get("Options")):
                    if isinstance(opt, dict):
                        ot = clean_text(opt.get("Title"))
                        if ot:
                            parts.append(ot)
        if parts:
            description = "\n".join(parts)
    if not description:
        description = clean_text(Data.get("DescriptionSeo"))

    # ------------------------------------------------------------------
    # Location (yard / inspection / property address)
    # ------------------------------------------------------------------
    loc: dict[str, Any] = {}
    yard = _as_dict(Data.get("Yard"))
    for key in ("ParkingName", "Address", "Latitude", "Longitude"):
        if as_scalar_str(yard.get(key)):
            loc[key] = as_scalar_str(yard.get(key))
    for sec in sections:
        if "location" not in _section_title(sec).lower():
            continue
        for group in _as_list(sec.get("OptionGroups")):
            if not isinstance(group, dict):
                continue
            for key in ("ParkingName", "Address", "Latitude", "Longitude"):
                if key not in loc and as_scalar_str(group.get(key)):
                    loc[key] = as_scalar_str(group.get(key))
            if not loc:
                continue

    emirate = as_scalar_str(Data.get("EmirateName")) or as_scalar_str(Data.get("Emirates"))
    location_text = _join_unique(
        [as_scalar_str(loc.get("ParkingName")), as_scalar_str(loc.get("Address")), emirate]
    )

    # ------------------------------------------------------------------
    # Normalized fields
    # ------------------------------------------------------------------
    price_str = as_scalar_str(Data.get("CurrentPriceStr"))
    price = parse_int(price_str)
    if price is None:
        price = parse_int(Data.get("CurrentPrice"))
        if price is not None:
            price_str = f"{price:,}"
    bids = parse_int(Data.get("Bids")) if Data.get("Bids") is not None else None

    end_raw = as_scalar_str(Data.get("EndDate"))
    ends_at = parse_iso_utc(end_raw) if end_raw else None
    if ends_at is None and Data.get("EndDateTimestamp") is not None:
        ends_at = parse_iso_utc(Data.get("EndDateTimestamp"))
        if end_raw is None:
            end_raw = as_scalar_str(Data.get("EndDateTimestamp"))

    year = parse_int(Data.get("Year")) or parse_int(specs.get("Year"))
    if year is not None and not (1900 <= year <= 2100):
        year = None

    make = as_scalar_str(specs.get("Make"))
    model = as_scalar_str(specs.get("Model"))

    odometer = parse_int(Data.get("Odometer"))
    if odometer is not None and odometer <= 0:
        odometer = None
    odometer_raw = as_scalar_str(Data.get("OdometerStr"))
    if odometer is None:
        spec_odo = specs.get("Odometer")
        val = parse_int(spec_odo) if isinstance(spec_odo, (str, int, float)) else None
        if val is not None and val > 0:
            odometer = val
        tag_odo = next(
            (t["value"] for t in tags if t.get("name", "").lower() == "odometer" and t.get("value")),
            None,
        )
        if odometer_raw is None or re.fullmatch(r"(?i)\s*n\s*/?\s*a\s*", odometer_raw or ""):
            odometer_raw = as_scalar_str(spec_odo) or tag_odo
        elif odometer is None and tag_odo:
            odometer = parse_int(tag_odo)
        elif odometer is None and odometer_raw:
            odometer = parse_int(odometer_raw)
    if odometer is not None and (
        odometer_raw is None or re.fullmatch(r"(?i)\s*n\s*/?\s*a\s*", odometer_raw or "")
    ):
        if odometer > 0:
            odometer_raw = f"{odometer:,} Km"

    area_sqft = parse_float(Data.get("AreaInFoot"))
    if area_sqft is None:
        area_sqft = parse_float(specs.get("Area"))
    if area_sqft is not None and area_sqft <= 0:
        area_sqft = None

    plate_number = as_scalar_str(Data.get("PlateNumber"))
    plate_code = as_scalar_str(Data.get("PlateCode"))
    plate_pattern = as_scalar_str(Data.get("PlatePattern"))

    title = (
        clean_inline(Data.get("Title"))
        or clean_inline(Data.get("EventTitle"))
        or clean_inline(Data.get("HeaderTitle"))
        or clean_inline(Data.get("FullTitle"))
        or (f"Plate {plate_code or ''} {plate_number}".strip() if plate_number else None)
        or f"Lot {lot_id}"
    )
    subtitle = clean_inline(Data.get("FullSubTitle")) or clean_inline(Data.get("Subtitle"))

    terms_url = absolute_url(as_scalar_str(Data.get("TermsUrl")))
    if terms_url and not _is_http_url(terms_url):
        terms_url = None

    extra: dict[str, Any] = {}
    if tags:
        extra["tags"] = tags
    if highlights:
        extra["highlights"] = highlights
    if loc:
        extra["location"] = loc
    if terms_url:
        extra["terms_url"] = terms_url
    for key in ("CarType", "PropertyType", "Country", "StartPriceStr", "ReOpenPriceStr"):
        val = as_scalar_str(Data.get(key))
        if val:
            extra[key] = val
    if type_id in (1, 2, 7, 12, 14, 15, 16, 18, 21, 22, 23, 25, 27, 28, 46, 47, 58) or plate_number:
        extra["plate"] = {
            "number": plate_number,
            "code": plate_code,
            "pattern": plate_pattern,
            "type": Data.get("PlateType"),
            "cdn_suffix_short": as_scalar_str(Data.get("cdnSuffixShortPlate")),
            "cdn_suffix_long": as_scalar_str(Data.get("cdnSuffixLongPlate")),
        }

    return ParsedDetail(
        auction_type_id=type_id,
        lot_id=lot_id,
        title=title,
        subtitle=subtitle,
        description=description,
        currency=as_scalar_str(Data.get("Currency")) or "AED",
        price=price,
        price_str=price_str,
        bids=bids,
        min_increment=parse_int(Data.get("MinIncrement")),
        ends_at=ends_at,
        end_raw=end_raw,
        classification_id=parse_int(Data.get("ClassificationId")),
        year=year,
        make=make,
        model=model,
        odometer_km=odometer,
        odometer_raw=odometer_raw,
        area_sqft=area_sqft,
        emirate=emirate,
        location=location_text,
        plate_number=plate_number,
        plate_code=plate_code,
        plate_pattern=plate_pattern,
        main_image_url=images[0].source_url if images else absolute_url(as_scalar_str(Data.get("MainImage"))),
        specs=specs,
        extra=extra,
        images=images,
        documents=documents,
    )
