"""CSV exports for spreadsheets, dashboards, and quick inspection."""

from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import Any, Iterable

from .config import Settings
from .store import Store

ITEMS_COLUMNS = [
    "item_id",
    "auction_type_id",
    "family",
    "lot_id",
    "status",
    "title",
    "subtitle",
    "current_price",
    "currency",
    "bids",
    "min_increment",
    "ends_at",
    "is_buy_now",
    "final_price",
    "final_bids",
    "final_price_confidence",
    "ended_at",
    "first_seen_at",
    "last_seen_at",
    "last_changed_at",
    "detail_status",
    "detail_fetched_at",
    "year",
    "make",
    "model",
    "odometer_km",
    "odometer_raw",
    "area_sqft",
    "emirate",
    "location",
    "plate_code",
    "plate_number",
    "plate_pattern",
    "classification_id",
    "image_count",
    "document_count",
    "images_downloaded",
    "documents_downloaded",
    "url",
    "main_image_url",
    "description",
    "document_titles",
]

_ITEMS_SELECT = """
SELECT
    i.id AS item_id, i.auction_type_id, i.family, i.lot_id, i.status, i.title, i.subtitle,
    i.current_price, i.currency, i.bids, i.min_increment, i.ends_at, i.is_buy_now,
    i.final_price, i.final_bids, i.final_price_confidence, i.ended_at,
    i.first_seen_at, i.last_seen_at, i.last_changed_at,
    i.detail_status, i.detail_fetched_at,
    i.year, i.make, i.model, i.odometer_km, i.odometer_raw, i.area_sqft, i.emirate, i.location,
    i.plate_code, i.plate_number, i.plate_pattern, i.classification_id,
    i.image_count, i.document_count,
    (SELECT COUNT(*) FROM assets a WHERE a.item_id = i.id AND a.kind = 'image' AND a.status = 'downloaded') AS images_downloaded,
    (SELECT COUNT(*) FROM assets a WHERE a.item_id = i.id AND a.kind = 'document' AND a.status = 'downloaded') AS documents_downloaded,
    i.url, i.main_image_url, i.description
FROM items i
"""

HISTORY_COLUMNS = [
    "observation_id",
    "observed_at",
    "event",
    "item_id",
    "auction_type_id",
    "lot_id",
    "family",
    "title",
    "price",
    "currency",
    "bids",
    "end_at",
    "status",
    "source",
]

ASSET_COLUMNS = [
    "asset_id",
    "item_id",
    "auction_type_id",
    "lot_id",
    "kind",
    "position",
    "title",
    "filename",
    "status",
    "attempts",
    "bytes",
    "content_type",
    "sha256",
    "stored_path",
    "public_url",
    "source_url",
    "download_url",
    "downloaded_at",
    "last_error",
]


PROPERTY_DOCUMENT_COLUMNS = [
    "item_id",
    "lot_id",
    "item_status",
    "title",
    "subtitle",
    "emirate",
    "location",
    "current_price",
    "currency",
    "bids",
    "ends_at",
    "url",
    "description",
    "detail_status",
    "detail_fetched_at",
    "asset_id",
    "document_title",
    "filename",
    "status",
    "bytes",
    "content_type",
    "stored_path",
    "public_url",
    "source_url",
    "download_url",
    "downloaded_at",
]


REOPEN_COLUMNS = [
    "episode_id",
    "item_id",
    "auction_type_id",
    "lot_id",
    "title",
    "item_status",
    "price",
    "bids",
    "reopen_price",
    "reopen_price_str",
    "ends_at",
    "remove_at",
    "first_seen_at",
    "last_seen_at",
    "closed_at",
    "close_reason",
    "url",
]


def _write_csv(path: Path, columns: list[str], rows: Iterable[Any]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    count = 0
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        for row in rows:
            if isinstance(row, dict):
                writer.writerow([row.get(c) for c in columns])
            else:
                writer.writerow([row[c] for c in columns])
            count += 1
    os.replace(tmp, path)
    return count


def export_all(store: Store, settings: Settings) -> dict[str, Any]:
    out_dir = settings.exports_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    item_rows = store.conn.execute(_ITEMS_SELECT + " ORDER BY i.id").fetchall()
    active_rows = store.conn.execute(_ITEMS_SELECT + " WHERE i.status = 'active' ORDER BY i.id").fetchall()
    hist_rows = store.conn.execute(
        """
        SELECT o.id AS observation_id, o.observed_at, o.event, i.id AS item_id,
               i.auction_type_id, i.lot_id, i.family, i.title, o.price,
               COALESCE(i.currency, 'AED') AS currency, o.bids, o.end_at, o.status, o.source
        FROM observations o JOIN items i ON i.id = o.item_id
        ORDER BY o.observed_at, o.id
        """
    ).fetchall()
    asset_rows_raw = store.conn.execute(
        """
        SELECT a.id AS asset_id, a.item_id, i.auction_type_id, i.lot_id, a.kind, a.position,
               a.title, a.filename, a.status, a.attempts, a.bytes, a.content_type, a.sha256,
               a.stored_path, a.source_url, a.download_url, a.downloaded_at, a.last_error
        FROM assets a JOIN items i ON i.id = a.item_id
        ORDER BY a.item_id, a.kind, a.position, a.id
        """
    ).fetchall()
    doc_titles_by_item: dict[int, list[str]] = {}
    for row in asset_rows_raw:
        if row["kind"] == "document" and row["title"]:
            titles = doc_titles_by_item.setdefault(int(row["item_id"]), [])
            if row["title"] not in titles:
                titles.append(row["title"])
    item_rows = [
        dict(r) | {"document_titles": ", ".join(doc_titles_by_item.get(int(r["item_id"]), []))}
        for r in item_rows
    ]
    active_rows = [
        dict(r) | {"document_titles": ", ".join(doc_titles_by_item.get(int(r["item_id"]), []))}
        for r in active_rows
    ]
    property_doc_rows_raw = store.conn.execute(
        """
        SELECT i.id AS item_id, i.lot_id, i.status AS item_status, i.title, i.subtitle,
               i.emirate, i.location, i.current_price, i.currency, i.bids, i.ends_at, i.url,
               i.description, i.detail_status, i.detail_fetched_at,
               a.id AS asset_id, a.title AS document_title, a.filename, a.status, a.bytes,
               a.content_type, a.stored_path, a.source_url, a.download_url, a.downloaded_at
        FROM assets a JOIN items i ON i.id = a.item_id
        WHERE i.family = 'properties' AND i.status = 'active' AND a.kind = 'document'
        ORDER BY i.id, a.position, a.id
        """
    ).fetchall()
    reopen_rows = store.conn.execute(
        """
        SELECT r.id AS episode_id, r.item_id, r.auction_type_id, r.lot_id, i.title,
               i.status AS item_status, r.price, r.bids, r.reopen_price, r.reopen_price_str,
               r.ends_at, r.remove_at, r.first_seen_at, r.last_seen_at, r.closed_at,
               r.close_reason, i.url
        FROM reopen_listings r JOIN items i ON i.id = r.item_id
        ORDER BY r.id
        """
    ).fetchall()
    public_base = settings.media_public_url.rstrip("/")

    def with_public_url(rows):
        out = []
        for row in rows:
            d = dict(row)
            d["public_url"] = f"{public_base}/{d['stored_path']}" if public_base and d.get("stored_path") else None
            out.append(d)
        return out

    asset_rows = with_public_url(asset_rows_raw)
    property_doc_rows = with_public_url(property_doc_rows_raw)

    counts = {
        "items": _write_csv(out_dir / "items.csv", ITEMS_COLUMNS, item_rows),
        "active_items": _write_csv(out_dir / "active_items.csv", ITEMS_COLUMNS, active_rows),
        "price_history": _write_csv(out_dir / "price_history.csv", HISTORY_COLUMNS, hist_rows),
        "assets": _write_csv(out_dir / "assets.csv", ASSET_COLUMNS, asset_rows),
        "property_documents": _write_csv(
            out_dir / "property_documents.csv", PROPERTY_DOCUMENT_COLUMNS, property_doc_rows
        ),
        "reopen_properties": _write_csv(out_dir / "reopen_properties.csv", REOPEN_COLUMNS, reopen_rows),
    }
    return counts
