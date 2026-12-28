import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ea_tracker.config import Settings
from ea_tracker.models import ListingItem, ParsedAsset, ParsedDetail
from ea_tracker.retention import prune_expired_media
from ea_tracker.store import Store

NOW = datetime(2027, 1, 20, 12, 0, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _listing(lot: str, price: int = 100) -> ListingItem:
    return ListingItem(
        auction_type_id=4,
        lot_id=lot,
        family="vehicles",
        url=f"https://www.emiratesauction.com/auctions/vehicles/{lot}/4",
        title=f"Lot {lot}",
        currency="AED",
        current_price=price,
        price_str=str(price),
        bids=1,
        ends_at="2027-01-05T14:00:00Z",
    )


def make_item(store: Store, lot: str, *, status="active", ended_days_ago=None, assets=()):
    """Create an item and raw asset rows.

    ``assets`` items are tuples of (kind, stored_path, asset_status, bytes).
    """
    store.upsert_listing(_listing(lot), iso(NOW - timedelta(days=30)))
    item_id = int(store.conn.execute("SELECT id FROM items WHERE lot_id = ?", (lot,)).fetchone()["id"])
    ended_at = iso(NOW - timedelta(days=ended_days_ago)) if ended_days_ago is not None else None
    store.conn.execute(
        "UPDATE items SET status = ?, ended_at = ?, updated_at = ? WHERE id = ?",
        (status, ended_at, ended_at or iso(NOW - timedelta(days=1)), item_id),
    )
    for i, (kind, path, asset_status, size) in enumerate(assets):
        store.conn.execute(
            """
            INSERT INTO assets(item_id, kind, position, source_url, download_url, status, attempts,
                               stored_path, bytes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                item_id,
                kind,
                i,
                f"https://cdn.test/{lot}/{kind}/{i}",
                f"https://cdn.test/{lot}/{kind}/{i}",
                asset_status,
                path,
                size,
                iso(NOW - timedelta(days=10)),
                iso(NOW - timedelta(days=10)),
            ),
        )
    store.conn.commit()
    return item_id


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name), media_retention_days=5)
        self.store = Store(self.settings.db_path)
        self.store.init_schema()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def asset_rows(self, item_id):
        return self.store.conn.execute(
            "SELECT kind, status, stored_path FROM assets WHERE item_id = ? ORDER BY id", (item_id,)
        ).fetchall()

    def test_prunes_expired_objects_and_keeps_live_media(self):
        active = make_item(
            self.store,
            "active",
            assets=[
                ("image", "media/aa/active.webp", "downloaded", 1000),
                ("image", "media/bb/shared.webp", "downloaded", 2000),
                ("image", None, "pending", None),
            ],
        )
        old_ended = make_item(
            self.store,
            "old-ended",
            status="ended",
            ended_days_ago=10,
            assets=[
                ("image", "media/cc/old.webp", "downloaded", 1500),
                ("document", "media/dd/old.pdf", "downloaded", 9000),
                ("image", "media/bb/shared.webp", "downloaded", 2000),
                ("image", None, "pending", None),
                ("image", None, "failed", None),
            ],
        )
        recent = make_item(
            self.store,
            "recent",
            status="ended",
            ended_days_ago=2,
            assets=[("image", "media/ee/recent.webp", "downloaded", 700)],
        )
        old_removed = make_item(
            self.store,
            "old-removed",
            status="removed",
            ended_days_ago=20,
            assets=[("image", "media/ff/removed.webp", "downloaded", 800)],
        )

        deleted = []
        lock = threading.Lock()

        def fake_delete(key):
            with lock:
                deleted.append(key)

        stats = prune_expired_media(self.store, self.settings, now=NOW, delete_fn=fake_delete)
        self.assertEqual(sorted(deleted), ["media/cc/old.webp", "media/dd/old.pdf", "media/ff/removed.webp"])
        self.assertEqual(stats.retention_days, 5)
        self.assertIsNone(stats.skipped_reason)
        self.assertEqual(stats.expired_items, 2)
        self.assertEqual(stats.deleted_objects, 3)
        self.assertEqual(stats.freed_bytes, 1500 + 9000 + 800)
        self.assertEqual(stats.dropped_unfinished_assets, 2)
        self.assertEqual(stats.removed_downloaded_assets, 4)
        self.assertEqual(stats.kept_shared_objects, 1)
        self.assertEqual(stats.failed_objects, 0)
        self.assertEqual(stats.warnings, [])

        # Active and recently ended lots keep their assets; shared file survives.
        self.assertEqual(
            [(r["status"], r["stored_path"]) for r in self.asset_rows(active)],
            [("downloaded", "media/aa/active.webp"), ("downloaded", "media/bb/shared.webp"), ("pending", None)],
        )
        self.assertEqual(
            [(r["status"], r["stored_path"]) for r in self.asset_rows(recent)],
            [("downloaded", "media/ee/recent.webp")],
        )
        # Expired lots disappear from assets but stay in items (history is forever).
        self.assertEqual(self.asset_rows(old_ended), [])
        self.assertEqual(self.asset_rows(old_removed), [])
        self.assertEqual(
            self.store.conn.execute(
                "SELECT COUNT(*) AS n FROM items WHERE lot_id IN ('old-ended', 'old-removed')"
            ).fetchone()["n"],
            2,
        )

        # A second pass has nothing left to do.
        deleted.clear()
        again = prune_expired_media(self.store, self.settings, now=NOW, delete_fn=fake_delete)
        self.assertEqual(deleted, [])
        self.assertEqual(again.deleted_objects, 0)
        self.assertEqual(again.dropped_unfinished_assets, 0)
        self.assertEqual(again.removed_downloaded_assets, 0)

    def test_delete_failure_keeps_rows_for_retry(self):
        old = make_item(
            self.store,
            "old",
            status="ended",
            ended_days_ago=10,
            assets=[
                ("image", "media/gg/one.webp", "downloaded", 100),
                ("image", "media/hh/two.webp", "downloaded", 200),
            ],
        )

        def flaky(key):
            if key.endswith("two.webp"):
                raise RuntimeError("temporary outage")

        stats = prune_expired_media(self.store, self.settings, now=NOW, delete_fn=flaky)
        self.assertEqual(stats.deleted_objects, 1)
        self.assertEqual(stats.failed_objects, 1)
        self.assertTrue(stats.warnings)
        remaining = self.asset_rows(old)
        self.assertEqual([(r["status"], r["stored_path"]) for r in remaining], [("downloaded", "media/hh/two.webp")])

        stats = prune_expired_media(self.store, self.settings, now=NOW, delete_fn=lambda key: None)
        self.assertEqual(stats.deleted_objects, 1)
        self.assertEqual(stats.failed_objects, 0)
        self.assertEqual(self.asset_rows(old), [])

    def test_disabled_or_unconfigured_storage_is_skipped(self):
        old = make_item(
            self.store,
            "old",
            status="ended",
            ended_days_ago=10,
            assets=[("image", "media/gg/one.webp", "downloaded", 100)],
        )
        called = []
        stats = prune_expired_media(self.store, self.settings, now=NOW, retention_days=0, delete_fn=called.append)
        self.assertEqual(stats.skipped_reason, "disabled")
        self.assertEqual(called, [])
        self.assertEqual(len(self.asset_rows(old)), 1)

        with mock.patch.dict(os.environ, {}, clear=True):
            stats = prune_expired_media(self.store, self.settings, now=NOW)
        self.assertEqual(stats.skipped_reason, "object storage is not configured")
        self.assertEqual(len(self.asset_rows(old)), 1)

    def test_pending_queue_only_serves_active_lots(self):
        active = make_item(self.store, "active2", assets=[])
        ended = make_item(self.store, "ended2", status="ended", ended_days_ago=1, assets=[])
        for item_id, lot in ((active, "active2"), (ended, "ended2")):
            self.store.conn.execute(
                """
                INSERT INTO assets(item_id, kind, position, source_url, download_url, status, created_at, updated_at)
                VALUES (?, 'image', 0, ?, ?, 'pending', ?, ?)
                """,
                (item_id, f"https://cdn.test/{lot}", f"https://cdn.test/{lot}", iso(NOW), iso(NOW)),
            )
        self.store.conn.commit()
        rows = self.store.pending_assets_for_download("all", limit=10)
        self.assertEqual([int(r["item_id"]) for r in rows], [active])

    def test_reappearing_lot_requeues_detail_enrichment(self):
        r = self.store.upsert_listing(_listing("relist"), "2027-01-01T00:00:00Z")
        detail = ParsedDetail(
            auction_type_id=4,
            lot_id="relist",
            title="Lot relist",
            price=100,
            images=[ParsedAsset("image", 0, "https://cdn.test/a.jpg", "https://cdn.test/a.jpg")],
        )
        self.store.save_detail(detail, "https://www.emiratesauction.com/auctions/vehicles/relist/4", "2027-01-01T00:10:00Z")
        self.store.finalize_missing(set(), {4}, "2027-01-06T00:00:00Z")
        row = self.store.conn.execute("SELECT status, detail_status FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual((row["status"], row["detail_status"]), ("ended", "ok"))

        r2 = self.store.upsert_listing(_listing("relist", price=120), "2027-01-07T00:00:00Z")
        self.assertEqual(r2.item_id, r.item_id)
        row = self.store.conn.execute(
            "SELECT status, ended_at, detail_status FROM items WHERE id = ?", (r.item_id,)
        ).fetchone()
        self.assertEqual((row["status"], row["ended_at"], row["detail_status"]), ("active", None, "pending"))

    def test_run_log_is_bounded(self):
        for i in range(12):
            self.store.start_run(iso(NOW + timedelta(minutes=i)), "sync")
        removed = self.store.prune_run_log(keep=5)
        self.assertEqual(removed, 7)
        ids = [int(r["id"]) for r in self.store.conn.execute("SELECT id FROM run_log ORDER BY id")]
        self.assertEqual(len(ids), 5)
        self.assertEqual(ids[-1], 12)


if __name__ == "__main__":
    unittest.main()
