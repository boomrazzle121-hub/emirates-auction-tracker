import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ea_tracker.models import ListingItem, ParsedAsset, ParsedDetail
from ea_tracker.store import Store


def listing(type_id=4, lot="100", price=1500, bids=1, ends_at="2027-01-05T14:00:00Z", family="vehicles"):
    return ListingItem(
        auction_type_id=type_id,
        lot_id=lot,
        family=family,
        url=f"https://www.emiratesauction.com/auctions/vehicles/{lot}/{type_id}",
        title=f"Lot {lot}",
        currency="AED",
        current_price=price,
        price_str=f"{price:,}",
        bids=bids,
        ends_at=ends_at,
    )


def detail(type_id=9, lot="23467", title="Property", images=2, docs=1, price=999):
    imgs = [
        ParsedAsset("image", i, f"https://cdn.example/img{i}.jpg", f"https://cdn.example/img{i}.jpg?full", "View", f"img{i}.jpg")
        for i in range(images)
    ]
    doc_assets = [
        ParsedAsset("document", i, f"https://cdn.example/doc{i}.pdf", f"https://cdn.example/doc{i}.pdf", "Report", f"doc{i}.pdf")
        for i in range(docs)
    ]
    return ParsedDetail(
        auction_type_id=type_id,
        lot_id=lot,
        title=title,
        description="Useful description",
        currency="AED",
        price=price,
        price_str=str(price),
        bids=2,
        ends_at="2027-02-01T14:00:00Z",
        area_sqft=1234.5,
        emirate="Dubai",
        specs={"Area": "1,234.5 ft²"},
        extra={"tags": [{"name": "Ownership", "value": "Freehold"}]},
        images=imgs,
        documents=doc_assets,
    )


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "ea.sqlite")
        self.store.init_schema()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def obs(self):
        return self.store.conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"]

    def test_listing_upsert_and_change_only_observations(self):
        r1 = self.store.upsert_listing(listing(price=1500, bids=1), "2026-12-29T00:00:00Z")
        self.assertTrue(r1.is_new)
        self.assertTrue(r1.changed)
        self.assertEqual(self.obs(), 1)

        r2 = self.store.upsert_listing(listing(price=1500, bids=1), "2026-12-29T02:00:00Z")
        self.assertFalse(r2.is_new)
        self.assertFalse(r2.changed)
        self.assertEqual(self.obs(), 1)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r1.item_id,)).fetchone()
        self.assertEqual(row["last_seen_at"], "2026-12-29T02:00:00Z")
        self.assertEqual(row["first_seen_at"], "2026-12-29T00:00:00Z")

        r3 = self.store.upsert_listing(listing(price=1600, bids=2), "2026-12-29T04:00:00Z")
        self.assertTrue(r3.changed)
        self.assertEqual(self.obs(), 2)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r1.item_id,)).fetchone()
        self.assertEqual(row["current_price"], 1600)
        self.assertEqual(row["bids"], 2)

    def test_finalize_ended_uses_last_seen_price(self):
        r = self.store.upsert_listing(
            listing(price=1600, bids=3, ends_at="2026-12-29T14:00:00Z"), "2026-12-29T00:00:00Z"
        )
        fin = self.store.finalize_missing(set(), {4}, "2026-12-29T12:00:00Z")
        self.assertEqual(fin, {"ended": 0, "removed": 0})  # still before end and first miss
        fin = self.store.finalize_missing(set(), {4}, "2026-12-29T14:30:00Z")
        self.assertEqual(fin, {"ended": 1, "removed": 0})
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual(row["status"], "ended")
        self.assertEqual(row["final_price"], 1600)
        self.assertEqual(row["final_bids"], 3)
        self.assertEqual(row["final_price_confidence"], "last_seen")
        last_obs = self.store.conn.execute("SELECT * FROM observations ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(last_obs["event"], "ended")
        self.assertEqual(last_obs["status"], "ended")

        # A failed type must not finalize its lots.
        r2 = self.store.upsert_listing(listing(lot="101", ends_at="2026-12-29T01:00:00Z"), "2026-12-29T00:00:00Z")
        fin = self.store.finalize_missing(set(), set(), "2026-12-30T00:00:00Z")
        self.assertEqual(fin, {"ended": 0, "removed": 0})
        row = self.store.conn.execute("SELECT status FROM items WHERE id = ?", (r2.item_id,)).fetchone()
        self.assertEqual(row["status"], "active")

    def test_buy_now_missing_twice_is_removed(self):
        bn = ListingItem(
            auction_type_id=14,
            lot_id="21745",
            family="plates_buy_now",
            url="https://example.test/buy-now/21745/14",
            title="Plate C 22201",
            current_price=12400,
            bids=None,
            ends_at=None,
            is_buy_now=True,
        )
        r = self.store.upsert_listing(bn, "2026-12-29T00:00:00Z")
        self.assertFalse(self.store.finalize_missing(set(), {14}, "2026-12-29T01:00:00Z")["removed"])
        self.assertEqual(self.store.finalize_missing(set(), {14}, "2026-12-29T02:00:00Z")["removed"], 1)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual(row["status"], "removed")
        self.assertEqual(row["final_price"], 12400)

    def test_detail_does_not_overwrite_newer_listing_price(self):
        r = self.store.upsert_listing(listing(lot="23467", type_id=9, family="properties", price=1500000), "2026-12-29T00:00:00Z")
        res = self.store.save_detail(detail(price=999), "https://www.emiratesauction.com/auctions/properties/23467/9", "2026-12-29T01:00:00Z")
        self.assertEqual(res.item_id, r.item_id)
        self.assertFalse(res.is_new)
        self.assertEqual(res.assets_seen, 3)
        self.assertEqual(self.obs(), 1)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual(row["current_price"], 1500000)
        self.assertEqual(row["title"], "Property")
        self.assertEqual(row["detail_status"], "ok")
        self.assertEqual(row["image_count"], 2)
        self.assertEqual(row["document_count"], 1)
        self.assertEqual(row["area_sqft"], 1234.5)
        assets = self.store.conn.execute("SELECT * FROM assets WHERE item_id = ? ORDER BY id", (r.item_id,)).fetchall()
        self.assertEqual(len(assets), 3)
        self.assertTrue(all(a["status"] == "pending" for a in assets))

    def test_detail_for_unknown_lot_creates_item(self):
        res = self.store.save_detail(detail(type_id=5, lot="683970", title="Surplus"), "https://x/auctions/surplus/683970/5", "2026-12-29T01:00:00Z")
        self.assertTrue(res.is_new)
        self.assertEqual(self.obs(), 1)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (res.item_id,)).fetchone()
        self.assertEqual(row["current_price"], 999)
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["detail_status"], "ok")

    def test_enrich_candidates_priority_and_refresh(self):
        self.store.upsert_listing(listing(lot="1", ends_at="2027-01-05T14:00:00Z"), "2026-12-29T00:00:00Z")
        self.store.upsert_listing(listing(lot="2", ends_at="2027-01-01T14:00:00Z"), "2026-12-29T00:00:00Z")
        now = datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc)
        cands = self.store.enrich_candidates(now, 30, 1)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["lot_id"], "2")  # ends sooner first
        self.store.save_detail(detail(type_id=4, lot="2", title="B"), "https://x/2", "2026-12-29T01:00:00Z")
        self.assertEqual(self.store.enrich_candidates(now, 30, 10)[0]["lot_id"], "1")
        self.store.save_detail(detail(type_id=4, lot="1", title="A"), "https://x/1", "2026-12-29T01:00:00Z")
        self.assertEqual(self.store.enrich_candidates(now, 30, 10), [])
        future = datetime(2027, 2, 5, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(len(self.store.enrich_candidates(future, 30, 10)), 2)
        self.assertEqual(self.store.enrich_candidates(future, 0, 10), [])

    def test_asset_queue_order_cover_mode_and_status_helpers(self):
        r = self.store.save_detail(detail(images=2, docs=1), "https://x", "2026-12-29T00:00:00Z")
        all_rows = self.store.pending_assets_for_download("all")
        self.assertEqual([(a["kind"], a["position"]) for a in all_rows], [("document", 0), ("image", 0), ("image", 1)])
        cover_rows = self.store.pending_assets_for_download("cover")
        self.assertEqual([(a["kind"], a["position"]) for a in cover_rows], [("document", 0), ("image", 0)])

        asset_id = int(cover_rows[1]["id"])
        self.store.mark_asset_downloaded(
            asset_id, sha256="abc", stored_path="media/ab/abc.jpg", content_type="image/jpeg", size=10, now_iso="2026-12-29T01:00:00Z"
        )
        row = self.store.conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(row["attempts"], 1)

        other = int(cover_rows[0]["id"])
        for i in range(3):
            self.store.mark_asset_failed(other, f"err{i}", f"2026-12-29T0{i}:00:00Z")
        row = self.store.conn.execute("SELECT * FROM assets WHERE id = ?", (other,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["last_error"], "err2")

    def test_reactivation_clears_final_fields(self):
        r = self.store.upsert_listing(
            listing(price=1000, ends_at="2026-12-29T14:00:00Z"), "2026-12-29T00:00:00Z"
        )
        self.store.finalize_missing(set(), {4}, "2026-12-29T15:00:00Z")
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual(row["status"], "ended")
        self.store.upsert_listing(listing(lot="100", price=1200, ends_at="2027-02-01T14:00:00Z"), "2026-12-30T00:00:00Z")
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (r.item_id,)).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["current_price"], 1200)
        self.assertIsNone(row["final_price"])
        self.assertIsNone(row["ended_at"])
        self.assertEqual(self.obs(), 3)  # initial, ended, relisted


if __name__ == "__main__":
    unittest.main()
