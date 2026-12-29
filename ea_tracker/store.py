"""SQLite persistence: items, observations, assets, and run log."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import (
    APP_VERSION,
    BUY_NOW_TYPES,
    DETAIL_SKIP_FAMILIES,
    PARSER_VERSION,
    SCHEMA_VERSION,
    family_for_type,
    plate_emirate,
)
from .models import (
    DetailSaveResult,
    ListingItem,
    ParsedDetail,
    UpsertResult,
)
from .normalize import to_utc_iso, utc_now

logger = logging.getLogger("ea_tracker.store")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    auction_type_id INTEGER NOT NULL,
    lot_id TEXT NOT NULL,
    family TEXT NOT NULL,
    url TEXT,
    title TEXT,
    subtitle TEXT,
    description TEXT,
    currency TEXT,
    current_price INTEGER,
    price_str TEXT,
    bids INTEGER,
    min_increment INTEGER,
    ends_at TEXT,
    end_raw TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    is_buy_now INTEGER NOT NULL DEFAULT 0,
    classification_id INTEGER,
    year INTEGER,
    make TEXT,
    model TEXT,
    odometer_km INTEGER,
    odometer_raw TEXT,
    area_sqft REAL,
    emirate TEXT,
    location TEXT,
    plate_number TEXT,
    plate_code TEXT,
    plate_pattern TEXT,
    main_image_url TEXT,
    image_count INTEGER NOT NULL DEFAULT 0,
    document_count INTEGER NOT NULL DEFAULT 0,
    specs_json TEXT,
    extra_json TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    detail_status TEXT NOT NULL DEFAULT 'pending',
    detail_fetched_at TEXT,
    detail_attempts INTEGER NOT NULL DEFAULT 0,
    detail_error TEXT,
    missing_count INTEGER NOT NULL DEFAULT 0,
    ended_at TEXT,
    final_price INTEGER,
    final_bids INTEGER,
    final_price_confidence TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (auction_type_id, lot_id)
);
CREATE INDEX IF NOT EXISTS idx_items_status_ends ON items(status, ends_at);
CREATE INDEX IF NOT EXISTS idx_items_type_status ON items(auction_type_id, status);
CREATE INDEX IF NOT EXISTS idx_items_detail ON items(status, detail_status, detail_fetched_at);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    event TEXT NOT NULL,
    price INTEGER,
    bids INTEGER,
    end_at TEXT,
    status TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observations_item_time ON observations(item_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_observations_time ON observations(observed_at);

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    source_url TEXT NOT NULL,
    download_url TEXT NOT NULL,
    title TEXT,
    filename TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sha256 TEXT,
    stored_path TEXT,
    content_type TEXT,
    bytes INTEGER,
    downloaded_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (item_id, kind, source_url)
);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status, kind, position, item_id);
CREATE INDEX IF NOT EXISTS idx_assets_item ON assets(item_id, kind);
CREATE INDEX IF NOT EXISTS idx_assets_stored_path ON assets(stored_path);

-- One row per episode of a property sitting in the "available for Re Open"
-- listing (ended properties that can restart by bidding the ReOpenPrice).
-- An episode is open while closed_at IS NULL; closed_at + close_reason record
-- whether the lot was reopened, its reopen window expired, or it just vanished.
CREATE TABLE IF NOT EXISTS reopen_listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    auction_type_id INTEGER NOT NULL,
    lot_id TEXT NOT NULL,
    price INTEGER,
    bids INTEGER,
    reopen_price INTEGER,
    reopen_price_str TEXT,
    ends_at TEXT,
    remove_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_reopen_item ON reopen_listings(item_id, closed_at);
CREATE INDEX IF NOT EXISTS idx_reopen_open ON reopen_listings(closed_at);

CREATE TABLE IF NOT EXISTS run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT,
    mode TEXT,
    exit_code INTEGER,
    prev_active INTEGER NOT NULL DEFAULT 0,
    active_seen INTEGER NOT NULL DEFAULT 0,
    new_items INTEGER NOT NULL DEFAULT 0,
    observations_added INTEGER NOT NULL DEFAULT 0,
    ended_count INTEGER NOT NULL DEFAULT 0,
    removed_count INTEGER NOT NULL DEFAULT 0,
    details_ok INTEGER NOT NULL DEFAULT 0,
    details_unavailable INTEGER NOT NULL DEFAULT 0,
    details_errors INTEGER NOT NULL DEFAULT 0,
    assets_downloaded INTEGER NOT NULL DEFAULT 0,
    assets_failed INTEGER NOT NULL DEFAULT 0,
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT,
    warnings_json TEXT,
    summary_json TEXT
);
"""

_ITEM_INSERT_SQL = """
INSERT INTO items (
    auction_type_id, lot_id, family, url, title, subtitle, description, currency,
    current_price, price_str, bids, min_increment, ends_at, end_raw, status,
    is_buy_now, classification_id, year, make, model, odometer_km, odometer_raw,
    area_sqft, emirate, location, plate_number, plate_code, plate_pattern,
    main_image_url, image_count, document_count, specs_json, extra_json,
    first_seen_at, last_seen_at, last_changed_at, detail_status, detail_fetched_at,
    detail_attempts, detail_error, missing_count, ended_at, final_price, final_bids,
    final_price_confidence, created_at, updated_at
) VALUES (
    ?, ?, ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?,
    ?, ?, ?
)
"""


@dataclass
class RetentionPlan:
    """What media retention may remove, computed from the current database state."""

    expired_items: int
    unfinished_asset_ids: list[int]
    downloaded_assets: list[dict[str, Any]]
    retained_paths: set[str]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def _obs_differs(
    row: sqlite3.Row,
    price: int | None,
    bids: int | None,
    ends_at: str | None,
    is_buy_now: bool,
) -> bool:
    return (
        row["status"] != "active"
        or row["current_price"] != price
        or row["bids"] != bids
        or row["ends_at"] != ends_at
        or bool(row["is_buy_now"]) != bool(is_buy_now)
    )


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        try:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.DatabaseError:
            pass

    def close(self) -> None:
        try:
            self.conn.commit()
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
        self.conn.close()

    # ------------------------------------------------------------------
    # Schema / metadata
    # ------------------------------------------------------------------
    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()
        version_raw = self.get_meta("schema_version")
        if version_raw is not None:
            try:
                version = int(version_raw)
            except ValueError:
                version = 0
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema version {version} is newer than this code ({SCHEMA_VERSION}). "
                    "Update the tracker before running it."
                )
        self.set_meta("schema_version", str(SCHEMA_VERSION))
        self.set_meta("parser_version", str(PARSER_VERSION))
        self.set_meta("app_version", APP_VERSION)
        if self.get_meta("created_at") is None:
            self.set_meta("created_at", to_utc_iso(datetime.now().astimezone()))
        self.conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ------------------------------------------------------------------
    # Listing snapshots
    # ------------------------------------------------------------------
    def upsert_listing(self, item: ListingItem, now_iso: str) -> UpsertResult:
        row = self.conn.execute(
            "SELECT * FROM items WHERE auction_type_id = ? AND lot_id = ?",
            (item.auction_type_id, item.lot_id),
        ).fetchone()
        detail_skipped = item.family in DETAIL_SKIP_FAMILIES
        if row is None:
            cur = self.conn.execute(
                _ITEM_INSERT_SQL,
                (
                    item.auction_type_id,
                    item.lot_id,
                    item.family,
                    item.url,
                    item.title,
                    item.subtitle,
                    item.description,
                    item.currency or "AED",
                    item.current_price,
                    item.price_str,
                    item.bids,
                    item.min_increment,
                    item.ends_at,
                    item.end_raw,
                    "active",
                    1 if item.is_buy_now else 0,
                    item.classification_id,
                    item.year,
                    None,
                    None,
                    None,
                    None,
                    item.area_sqft,
                    item.emirate,
                    item.location,
                    item.plate_number,
                    item.plate_code,
                    item.plate_pattern,
                    item.main_image_url,
                    0,
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                    now_iso,
                    "skipped" if detail_skipped else "pending",
                    now_iso if detail_skipped else None,
                    0,
                    "detail pages skipped by policy" if detail_skipped else None,
                    0,
                    None,
                    None,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            self._insert_observation(
                item_id, now_iso, "listing", item.current_price, item.bids, item.ends_at, "active", "listing_api"
            )
            return UpsertResult(item_id=item_id, is_new=True, changed=True, event="listing")

        item_id = int(row["id"])
        changed = _obs_differs(row, item.current_price, item.bids, item.ends_at, item.is_buy_now)
        prev_status = row["status"]
        reopened = prev_status != "active"
        # Last-second bids push an auction's end time later. Mark such listing
        # observations as `extended` so the history shows how the close moved.
        extended = bool(
            not reopened and row["ends_at"] and item.ends_at and item.ends_at > row["ends_at"]
        )
        if changed:
            detail_status = row["detail_status"]
            # A lot that reappears after ending/removal (for example a property
            # reopened from the previous-auctions list) is treated as a fresh
            # listing: re-fetch details, which also re-queues any media retention
            # removed earlier. Plate families never need detail pages.
            if detail_skipped:
                detail_status = "skipped"
            elif reopened and detail_status in ("unavailable", "ok", "skipped"):
                detail_status = "pending"
            event = "reopened" if reopened else ("extended" if extended else "listing")
            self.conn.execute(
                """
                UPDATE items SET
                    family = ?, url = ?, title = ?, subtitle = COALESCE(?, subtitle),
                    description = COALESCE(?, description),
                    currency = ?, current_price = ?, price_str = ?, bids = ?,
                    min_increment = COALESCE(?, min_increment), ends_at = ?, end_raw = ?,
                    status = 'active', is_buy_now = ?, classification_id = COALESCE(?, classification_id),
                    year = COALESCE(?, year), area_sqft = COALESCE(?, area_sqft),
                    emirate = COALESCE(?, emirate), location = COALESCE(?, location),
                    plate_number = COALESCE(?, plate_number), plate_code = COALESCE(?, plate_code),
                    plate_pattern = COALESCE(?, plate_pattern),
                    main_image_url = COALESCE(?, main_image_url),
                    missing_count = 0, ended_at = NULL, final_price = NULL, final_bids = NULL,
                    final_price_confidence = NULL, last_seen_at = ?, last_changed_at = ?,
                    updated_at = ?, detail_status = ?
                WHERE id = ?
                """,
                (
                    item.family,
                    item.url,
                    item.title or row["title"],
                    item.subtitle,
                    item.description,
                    item.currency or row["currency"] or "AED",
                    item.current_price,
                    item.price_str,
                    item.bids,
                    item.min_increment,
                    item.ends_at,
                    item.end_raw,
                    item.is_buy_now and 1 or 0,
                    item.classification_id,
                    item.year,
                    item.area_sqft,
                    item.emirate,
                    item.location,
                    item.plate_number,
                    item.plate_code,
                    item.plate_pattern,
                    item.main_image_url,
                    now_iso,
                    now_iso,
                    now_iso,
                    detail_status,
                    item_id,
                ),
            )
            self._insert_observation(
                item_id, now_iso, event, item.current_price, item.bids, item.ends_at, "active", "listing_api"
            )
            return UpsertResult(
                item_id=item_id,
                is_new=False,
                changed=True,
                event=event,
                extended=extended,
                reopened=reopened,
            )

        self.conn.execute(
            """
            UPDATE items SET
                url = COALESCE(?, url), title = COALESCE(?, title),
                description = COALESCE(description, ?),
                main_image_url = COALESCE(main_image_url, ?),
                last_seen_at = ?, missing_count = 0, updated_at = ?
            WHERE id = ?
            """,
            (item.url, item.title, item.description, item.main_image_url, now_iso, now_iso, item_id),
        )
        return UpsertResult(item_id=item_id, is_new=False, changed=False, event="listing")

    def _insert_observation(
        self,
        item_id: int,
        observed_at: str,
        event: str,
        price: int | None,
        bids: int | None,
        end_at: str | None,
        status: str,
        source: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO observations(item_id, observed_at, event, price, bids, end_at, status, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (item_id, observed_at, event, price, bids, end_at, status, source),
        )

    def finalize_missing(self, seen_ids: set[int], ok_types: set[int], now_iso: str) -> dict[str, int]:
        ended = 0
        removed = 0
        rows = self.conn.execute("SELECT * FROM items WHERE status = 'active'").fetchall()
        for row in rows:
            item_id = int(row["id"])
            if item_id in seen_ids or int(row["auction_type_id"]) not in ok_types:
                continue
            ends_at = row["ends_at"]
            expired = ends_at is not None and ends_at <= now_iso
            if expired:
                new_status = "ended"
                event = "ended"
                missing = int(row["missing_count"]) + 1
            else:
                missing = int(row["missing_count"]) + 1
                if missing < 2:
                    self.conn.execute(
                        "UPDATE items SET missing_count = ?, updated_at = ? WHERE id = ?",
                        (missing, now_iso, item_id),
                    )
                    continue
                new_status = "removed"
                event = "removed"
            self.conn.execute(
                """
                UPDATE items SET
                    status = ?, final_price = current_price, final_bids = bids,
                    final_price_confidence = 'last_seen', ended_at = ?, missing_count = ?,
                    last_changed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, now_iso, missing, now_iso, now_iso, item_id),
            )
            self._insert_observation(
                item_id, now_iso, event, row["current_price"], row["bids"], ends_at, new_status, "finalize"
            )
            if new_status == "ended":
                ended += 1
            else:
                removed += 1
        return {"ended": ended, "removed": removed}

    def backfill_plate_emirates(self) -> int:
        """Fill ``emirate`` on plate rows (their listing API omits ``EmirateName``)."""
        rows = self.conn.execute(
            "SELECT id, auction_type_id, main_image_url, emirate FROM items WHERE family LIKE 'plate%'"
        ).fetchall()
        updates = []
        for row in rows:
            value = plate_emirate(int(row["auction_type_id"]), row["main_image_url"])
            if value and value != row["emirate"]:
                updates.append((value, int(row["id"])))
        if updates:
            with self.conn:
                self.conn.executemany("UPDATE items SET emirate = ? WHERE id = ?", updates)
        return len(updates)

    # ------------------------------------------------------------------
    # Detail policy (plate families are fully described by listing data)
    # ------------------------------------------------------------------
    def skip_details_for_families(self, families: Iterable[str], now_iso: str) -> int:
        """Mark pending details of listing-only families as skipped and drop their queue rows."""
        fams = sorted({str(f).strip().lower() for f in families if str(f).strip()})
        if not fams:
            return 0
        marks = ",".join("?" for _ in fams)
        cur = self.conn.execute(
            f"""
            UPDATE items SET
                detail_status = 'skipped',
                detail_fetched_at = COALESCE(detail_fetched_at, ?),
                detail_error = COALESCE(detail_error, 'detail pages skipped by policy'),
                updated_at = ?
            WHERE detail_status IN ('pending', 'error') AND family IN ({marks})
            """,
            [now_iso, now_iso, *fams],
        )
        # Unfinished queue rows for these families would never be downloaded.
        self.conn.execute(
            f"""
            DELETE FROM assets
            WHERE status IN ('pending', 'failed')
              AND item_id IN (SELECT id FROM items WHERE family IN ({marks}))
            """,
            fams,
        )
        return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Properties available for reopen (previous-auctions listing)
    # ------------------------------------------------------------------
    def upsert_reopen_listing(self, item: ListingItem, now_iso: str) -> tuple[int, bool]:
        """Record one row of the reopen listing; returns (item_id, started_new_episode).

        The property may already exist from its original active auction; if the
        tracker first meets it in the reopen list, a minimal ended item row is
        created (with the description the reopen listing provides).
        """
        row = self.conn.execute(
            "SELECT * FROM items WHERE auction_type_id = ? AND lot_id = ?",
            (item.auction_type_id, item.lot_id),
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                _ITEM_INSERT_SQL,
                (
                    item.auction_type_id,
                    item.lot_id,
                    item.family,
                    item.url,
                    item.title,
                    item.subtitle,
                    item.description,
                    item.currency or "AED",
                    item.current_price,
                    item.price_str,
                    item.bids,
                    item.min_increment,
                    item.ends_at,
                    item.end_raw,
                    "ended",
                    0,
                    item.classification_id,
                    item.year,
                    None,
                    None,
                    None,
                    None,
                    item.area_sqft,
                    item.emirate,
                    item.location,
                    item.plate_number,
                    item.plate_code,
                    item.plate_pattern,
                    item.main_image_url,
                    0,
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                    now_iso,
                    "skipped",
                    now_iso,
                    0,
                    "first seen in reopen listing",
                    0,
                    item.ends_at or now_iso,
                    item.current_price,
                    item.bids,
                    "reopen_listing",
                    now_iso,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            self._insert_observation(
                item_id, now_iso, "ended", item.current_price, item.bids, item.ends_at, "ended", "reopen_listing"
            )
        else:
            item_id = int(row["id"])
            if row["status"] != "active":
                # The reopen listing carries the property's full description and
                # location; fill gaps without touching the price history.
                self.conn.execute(
                    """
                    UPDATE items SET
                        description = COALESCE(description, ?),
                        url = COALESCE(url, ?), title = COALESCE(title, ?),
                        area_sqft = COALESCE(area_sqft, ?), emirate = COALESCE(emirate, ?),
                        location = COALESCE(location, ?), main_image_url = COALESCE(main_image_url, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item.description,
                        item.url,
                        item.title,
                        item.area_sqft,
                        item.emirate,
                        item.location,
                        item.main_image_url,
                        now_iso,
                        item_id,
                    ),
                )

        episode = self.conn.execute(
            "SELECT * FROM reopen_listings WHERE item_id = ? AND closed_at IS NULL ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        values = (
            item.current_price,
            item.bids,
            item.reopen_price,
            item.reopen_price_str,
            item.ends_at,
            item.remove_at,
        )
        if episode is None:
            self.conn.execute(
                """
                INSERT INTO reopen_listings(
                    item_id, auction_type_id, lot_id, price, bids, reopen_price, reopen_price_str,
                    ends_at, remove_at, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, item.auction_type_id, item.lot_id, *values, now_iso, now_iso),
            )
            return item_id, True

        self.conn.execute(
            """
            UPDATE reopen_listings SET
                price = ?, bids = ?, reopen_price = ?, reopen_price_str = ?,
                ends_at = ?, remove_at = ?, last_seen_at = ?
            WHERE id = ?
            """,
            (*values, now_iso, int(episode["id"])),
        )
        return item_id, False

    def close_missing_reopen(self, seen_item_ids: set[int], now_iso: str) -> dict[str, int]:
        """Close open reopen episodes that vanished or whose lot is active again."""
        closed = {"reopened": 0, "expired": 0, "gone": 0}
        rows = self.conn.execute("SELECT * FROM reopen_listings WHERE closed_at IS NULL").fetchall()
        for row in rows:
            item_id = int(row["item_id"])
            item = self.conn.execute("SELECT status FROM items WHERE id = ?", (item_id,)).fetchone()
            is_active = item is not None and item["status"] == "active"
            if not is_active and item_id in seen_item_ids:
                continue
            if is_active:
                reason = "reopened"
            elif row["remove_at"] and row["remove_at"] <= now_iso:
                reason = "expired"
            else:
                reason = "gone"
            self.conn.execute(
                "UPDATE reopen_listings SET closed_at = ?, close_reason = ? WHERE id = ?",
                (now_iso, reason, int(row["id"])),
            )
            closed[reason] += 1
        return closed

    def reopen_counts(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS episodes,
                   COALESCE(SUM(CASE WHEN closed_at IS NULL THEN 1 ELSE 0 END), 0) AS open,
                   COALESCE(SUM(CASE WHEN close_reason = 'reopened' THEN 1 ELSE 0 END), 0) AS reopened
            FROM reopen_listings
            """
        ).fetchone()
        return {"episodes": int(row["episodes"]), "open": int(row["open"]), "reopened": int(row["reopened"])}

    # ------------------------------------------------------------------
    # Detail enrichment
    # ------------------------------------------------------------------
    def enrich_candidates(self, now: datetime, refresh_days: int, limit: int) -> list[sqlite3.Row]:
        cutoff = to_utc_iso(now - timedelta(days=max(0, int(refresh_days))))
        # Properties are few (~50) but carry documents and descriptions that the
        # listing API lacks, and their long end dates push them behind vehicles in
        # an ends-at ordering. Give them first claim on the detail budget and
        # re-check them at least weekly so later-added documents appear.
        prop_cutoff = to_utc_iso(now - timedelta(days=min(max(0, int(refresh_days)), 7)))
        refresh_clause = ""
        params: list[Any] = []
        if refresh_days > 0:
            refresh_clause = (
                " OR (family = 'properties' AND detail_status = 'ok' "
                "AND (detail_fetched_at IS NULL OR detail_fetched_at < ?))"
                " OR (detail_status = 'ok' AND (detail_fetched_at IS NULL OR detail_fetched_at < ?))"
            )
            params.extend([prop_cutoff, cutoff])
        sql = f"""
            SELECT * FROM items
            WHERE status = 'active' AND (
                detail_status = 'pending'
                OR (detail_status = 'error' AND detail_attempts < 3){refresh_clause}
            )
            ORDER BY
                CASE WHEN family = 'properties' THEN 0 ELSE 1 END,
                CASE detail_status WHEN 'pending' THEN 0 WHEN 'error' THEN 1 ELSE 2 END,
                CASE WHEN ends_at IS NULL THEN 1 ELSE 0 END,
                ends_at ASC, id ASC
            LIMIT ?
        """
        params.append(int(limit) if limit and int(limit) > 0 else -1)
        return self.conn.execute(sql, params).fetchall()

    def mark_detail_unavailable(self, item_id: int, error: str, now_iso: str) -> None:
        self.conn.execute(
            """
            UPDATE items SET detail_status = 'unavailable', detail_attempts = detail_attempts + 1,
                detail_error = ?, detail_fetched_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (error[:500], now_iso, now_iso, item_id),
        )

    def mark_detail_error(self, item_id: int, error: str, now_iso: str) -> None:
        self.conn.execute(
            """
            UPDATE items SET detail_status = 'error', detail_attempts = detail_attempts + 1,
                detail_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (error[:500], now_iso, item_id),
        )

    def save_detail(self, d: ParsedDetail, url: str, now_iso: str) -> DetailSaveResult:
        specs_json = _json(d.specs) if d.specs else None
        extra_json = _json(d.extra) if d.extra else None
        row = self.conn.execute(
            "SELECT * FROM items WHERE auction_type_id = ? AND lot_id = ?",
            (d.auction_type_id, d.lot_id),
        ).fetchone()
        is_new = False
        if row is None:
            cur = self.conn.execute(
                _ITEM_INSERT_SQL,
                (
                    d.auction_type_id,
                    d.lot_id,
                    family_for_type(d.auction_type_id),
                    url,
                    d.title,
                    d.subtitle,
                    d.description,
                    d.currency or "AED",
                    d.price,
                    d.price_str,
                    d.bids,
                    d.min_increment,
                    d.ends_at,
                    d.end_raw,
                    "active",
                    1 if d.auction_type_id in BUY_NOW_TYPES else 0,
                    d.classification_id,
                    d.year,
                    d.make,
                    d.model,
                    d.odometer_km,
                    d.odometer_raw,
                    d.area_sqft,
                    d.emirate,
                    d.location,
                    d.plate_number,
                    d.plate_code,
                    d.plate_pattern,
                    d.main_image_url,
                    len(d.images),
                    len(d.documents),
                    specs_json,
                    extra_json,
                    now_iso,
                    now_iso,
                    now_iso,
                    "ok",
                    now_iso,
                    0,
                    None,
                    0,
                    None,
                    None,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            item_id = int(cur.lastrowid)
            is_new = True
            self._insert_observation(
                item_id, now_iso, "detail", d.price, d.bids, d.ends_at, "active", "detail_page"
            )
        else:
            item_id = int(row["id"])
            fill_price = row["current_price"] is None and d.price is not None
            fill_end = row["ends_at"] is None and d.ends_at is not None
            new_price = d.price if fill_price else row["current_price"]
            new_price_str = d.price_str if fill_price else row["price_str"]
            new_ends_at = d.ends_at if fill_end else row["ends_at"]
            new_end_raw = d.end_raw if fill_end else row["end_raw"]
            self.conn.execute(
                """
                UPDATE items SET
                    url = COALESCE(url, ?), title = ?, subtitle = COALESCE(?, subtitle),
                    description = COALESCE(?, description), currency = COALESCE(?, currency),
                    current_price = ?, price_str = ?, min_increment = COALESCE(?, min_increment),
                    ends_at = ?, end_raw = ?, classification_id = COALESCE(?, classification_id),
                    year = COALESCE(?, year), make = COALESCE(?, make), model = COALESCE(?, model),
                    odometer_km = COALESCE(?, odometer_km), odometer_raw = COALESCE(?, odometer_raw),
                    area_sqft = COALESCE(?, area_sqft), emirate = COALESCE(?, emirate),
                    location = COALESCE(?, location), plate_number = COALESCE(?, plate_number),
                    plate_code = COALESCE(?, plate_code), plate_pattern = COALESCE(?, plate_pattern),
                    main_image_url = COALESCE(?, main_image_url), specs_json = ?, extra_json = ?,
                    detail_status = 'ok', detail_fetched_at = ?, detail_attempts = 0,
                    detail_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    url,
                    d.title or row["title"],
                    d.subtitle,
                    d.description,
                    d.currency,
                    new_price,
                    new_price_str,
                    d.min_increment,
                    new_ends_at,
                    new_end_raw,
                    d.classification_id,
                    d.year,
                    d.make,
                    d.model,
                    d.odometer_km,
                    d.odometer_raw,
                    d.area_sqft,
                    d.emirate,
                    d.location,
                    d.plate_number,
                    d.plate_code,
                    d.plate_pattern,
                    d.main_image_url,
                    specs_json,
                    extra_json,
                    now_iso,
                    now_iso,
                    item_id,
                ),
            )
            if fill_price or fill_end:
                if row["status"] == "active":
                    self._insert_observation(
                        item_id,
                        now_iso,
                        "detail",
                        new_price,
                        d.bids if row["bids"] is None else row["bids"],
                        new_ends_at,
                        "active",
                        "detail_page",
                    )

        for asset in [*d.images, *d.documents]:
            self.conn.execute(
                """
                INSERT INTO assets(
                    item_id, kind, position, source_url, download_url, title, filename,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(item_id, kind, source_url) DO UPDATE SET
                    position = excluded.position,
                    download_url = excluded.download_url,
                    title = COALESCE(excluded.title, assets.title),
                    filename = COALESCE(excluded.filename, assets.filename),
                    updated_at = excluded.updated_at
                """,
                (
                    item_id,
                    asset.kind,
                    asset.position,
                    asset.source_url,
                    asset.download_url,
                    asset.title,
                    asset.filename,
                    now_iso,
                    now_iso,
                ),
            )
        self.conn.execute(
            """
            UPDATE items SET
                image_count = (SELECT COUNT(*) FROM assets WHERE item_id = ? AND kind = 'image'),
                document_count = (SELECT COUNT(*) FROM assets WHERE item_id = ? AND kind = 'document')
            WHERE id = ?
            """,
            (item_id, item_id, item_id),
        )
        return DetailSaveResult(item_id=item_id, is_new=is_new, assets_seen=len(d.images) + len(d.documents))

    # ------------------------------------------------------------------
    # Media queue
    # ------------------------------------------------------------------
    def pending_assets_for_download(
        self,
        image_mode: str,
        limit: int = 5000,
        *,
        retry_failed_after_days: int = 7,
        skip_image_families: Iterable[str] = (),
    ) -> list[sqlite3.Row]:
        """Queue pending assets for active lots, plus old failures on a weekly cooldown (max 8 attempts).

        Only active lots are queued: media for a lot that already ended is kept for
        the retention window, but unfinished downloads for ended lots are dropped
        so the per-run budget goes to live auctions. Gallery images of families in
        ``skip_image_families`` are never queued; their documents still are.
        """
        cover_clause = "" if image_mode == "all" else " AND (a.kind = 'document' OR a.position = 0)"
        cutoff = to_utc_iso(utc_now() - timedelta(days=max(1, int(retry_failed_after_days))))
        params: list[Any] = [cutoff]
        skip_clause = ""
        fams = sorted({str(f).strip().lower() for f in skip_image_families if str(f).strip()})
        if fams:
            marks = ",".join("?" for _ in fams)
            skip_clause = f" AND NOT (a.kind = 'image' AND i.family IN ({marks}))"
            params.extend(fams)
        params.append(int(limit))
        sql = f"""
            SELECT a.*, i.status AS item_status, i.ends_at AS item_ends_at
            FROM assets a JOIN items i ON i.id = a.item_id
            WHERE i.status = 'active' AND (
                (a.status = 'pending' AND a.attempts < 3)
                OR (a.status = 'failed' AND a.attempts < 8 AND a.updated_at < ?)
            ){skip_clause}{cover_clause}
            ORDER BY
                CASE a.kind WHEN 'document' THEN 0 ELSE 1 END,
                a.position ASC,
                CASE WHEN i.ends_at IS NULL THEN 1 ELSE 0 END,
                i.ends_at ASC,
                a.item_id ASC,
                a.id ASC
            LIMIT ?
        """
        return self.conn.execute(sql, params).fetchall()

    def mark_asset_failed(self, asset_id: int, error: str, now_iso: str) -> None:
        self.conn.execute(
            """
            UPDATE assets SET attempts = attempts + 1,
                status = CASE WHEN attempts + 1 >= 3 THEN 'failed' ELSE 'pending' END,
                last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (error[:500], now_iso, asset_id),
        )

    def mark_asset_downloaded(
        self,
        asset_id: int,
        *,
        sha256: str,
        stored_path: str,
        content_type: str,
        size: int,
        now_iso: str,
    ) -> None:
        self.conn.execute(
            """
            UPDATE assets SET status = 'downloaded', attempts = attempts + 1,
                last_error = NULL, sha256 = ?, stored_path = ?, content_type = ?, bytes = ?,
                downloaded_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (sha256, stored_path, content_type, int(size), now_iso, now_iso, asset_id),
        )

    # ------------------------------------------------------------------
    # Media retention
    # ------------------------------------------------------------------
    def media_retention_plan(self, cutoff_iso: str) -> RetentionPlan:
        """Return assets eligible for retention cleanup and paths still in use.

        - pending/failed rows on any inactive lot are dead queue entries (the queue
          only serves active lots) and have no stored object;
        - downloaded rows on inactive lots that ended at or before ``cutoff_iso``
          are expired;
        - ``retained_paths`` are stored objects still referenced by a downloaded
          asset on a lot that is active or ended after the cutoff.
        """
        expired = "i.status <> 'active' AND COALESCE(i.ended_at, i.updated_at) <= ?"
        expired_items = int(
            self.conn.execute(
                f"SELECT COUNT(*) AS n FROM items i WHERE {expired}", (cutoff_iso,)
            ).fetchone()["n"]
        )
        unfinished = [
            int(r["id"])
            for r in self.conn.execute(
                """
                SELECT a.id FROM assets a JOIN items i ON i.id = a.item_id
                WHERE i.status <> 'active' AND a.status IN ('pending', 'failed')
                ORDER BY a.id
                """
            )
        ]
        downloaded = [
            dict(r)
            for r in self.conn.execute(
                f"""
                SELECT a.id, a.item_id, a.kind, a.stored_path, a.bytes
                FROM assets a JOIN items i ON i.id = a.item_id
                WHERE a.status = 'downloaded' AND {expired}
                ORDER BY a.id
                """,
                (cutoff_iso,),
            )
        ]
        retained_paths = {
            str(r["stored_path"])
            for r in self.conn.execute(
                f"""
                SELECT DISTINCT a.stored_path FROM assets a JOIN items i ON i.id = a.item_id
                WHERE a.status = 'downloaded' AND a.stored_path IS NOT NULL
                  AND NOT ({expired})
                """,
                (cutoff_iso,),
            )
        }
        return RetentionPlan(expired_items, unfinished, downloaded, retained_paths)

    def delete_assets(self, asset_ids: Iterable[int]) -> int:
        ids = [int(x) for x in asset_ids]
        if not ids:
            return 0
        deleted = 0
        with self.conn:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                marks = ",".join("?" for _ in chunk)
                cur = self.conn.execute(f"DELETE FROM assets WHERE id IN ({marks})", chunk)
                deleted += max(0, int(cur.rowcount or 0))
        return deleted

    # ------------------------------------------------------------------
    # Run log
    # ------------------------------------------------------------------
    def prune_run_log(self, keep: int = 500) -> int:
        """Keep only the newest ``keep`` run_log rows so the table stays small over years."""
        keep = max(1, int(keep))
        with self.conn:
            cur = self.conn.execute(
                """
                DELETE FROM run_log WHERE id NOT IN (
                    SELECT id FROM run_log ORDER BY id DESC LIMIT ?
                )
                """,
                (keep,),
            )
            return max(0, int(cur.rowcount or 0))

    def start_run(self, started_at: str, mode: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO run_log(started_at, status, mode) VALUES (?, 'running', ?)",
            (started_at, mode),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, **fields: Any) -> None:
        columns = {
            "finished_at",
            "status",
            "mode",
            "exit_code",
            "prev_active",
            "active_seen",
            "new_items",
            "observations_added",
            "ended_count",
            "removed_count",
            "details_ok",
            "details_unavailable",
            "details_errors",
            "assets_downloaded",
            "assets_failed",
            "bytes_downloaded",
            "errors_json",
            "warnings_json",
            "summary_json",
        }
        sets: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in columns:
                raise ValueError(f"Unknown run_log column: {key}")
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return
        values.append(run_id)
        self.conn.execute(f"UPDATE run_log SET {', '.join(sets)} WHERE id = ?", values)
        self.conn.commit()

    def last_run(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM run_log ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        d = dict(row)
        for key in ("errors_json", "warnings_json", "summary_json"):
            raw = d.pop(key, None)
            try:
                d[key[:-5]] = json.loads(raw) if raw else None
            except Exception:
                d[key[:-5]] = raw
        return d

    # ------------------------------------------------------------------
    # Counts for orchestration / health
    # ------------------------------------------------------------------
    def active_counts_by_type(self) -> dict[int, int]:
        rows = self.conn.execute(
            "SELECT auction_type_id, COUNT(*) AS n FROM items WHERE status = 'active' GROUP BY auction_type_id"
        ).fetchall()
        return {int(r["auction_type_id"]): int(r["n"]) for r in rows}

    def active_item_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM items WHERE status = 'active'").fetchone()
        return int(row["n"])
