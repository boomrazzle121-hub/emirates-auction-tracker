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
        events = [r["event"] for r in self.store.conn.execute("SELECT event FROM observations ORDER BY id")]
        self.assertEqual(events, ["listing", "ended", "reopened"])

    def test_last_second_extension_records_extended_event(self):
        r1 = self.store.upsert_listing(
            listing(price=50000, bids=10, ends_at="2026-12-29T14:00:00Z"), "2026-12-29T13:55:00Z"
        )
        self.assertEqual(r1.event, "listing")
        # Same price and bid count, only the end time moved later: an extension.
        r2 = self.store.upsert_listing(
            listing(price=50000, bids=10, ends_at="2026-12-29T14:03:00Z"), "2026-12-29T14:00:10Z"
        )
        self.assertTrue(r2.changed)
        self.assertTrue(r2.extended)
        self.assertEqual(r2.event, "extended")
        # A later bid after the extension is a normal listing change.
        r3 = self.store.upsert_listing(
            listing(price=51000, bids=11, ends_at="2026-12-29T14:06:00Z"), "2026-12-29T14:03:20Z"
        )
        self.assertTrue(r3.extended)
        self.assertEqual(r3.event, "extended")
        r4 = self.store.upsert_listing(
            listing(price=52000, bids=12, ends_at="2026-12-29T14:06:00Z"), "2026-12-29T14:04:00Z"
        )
        self.assertFalse(r4.extended)
        self.assertEqual(r4.event, "listing")
        events = [r["event"] for r in self.store.conn.execute("SELECT event FROM observations ORDER BY id")]
        self.assertEqual(events, ["listing", "extended", "extended", "listing"])
        last = self.store.conn.execute("SELECT * FROM observations ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(last["end_at"], "2026-12-29T14:06:00Z")

    def test_plate_details_and_images_skipped_by_policy(self):
        from ea_tracker.config import DETAIL_SKIP_FAMILIES
        from ea_tracker.media import apply_image_policy
        from ea_tracker.sources import normalize_listing_item
        from ea_tracker.config import SOURCE_BY_TYPE

        plate = normalize_listing_item(
            {
                "Id": 273525,
                "PlateNumber": 69909,
                "PlateCode": "H",
                "CurrentPriceStr": "7,400",
                "cdnSuffixShortPlate": "fujns",
                "SharingLink": "https://www.emiratesauction.com/auctions/plates/buy-now/273525/14",
            },
            SOURCE_BY_TYPE[14],
        )
        res = self.store.upsert_listing(plate, "2026-12-29T00:00:00Z")
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (res.item_id,)).fetchone()
        self.assertEqual(row["detail_status"], "skipped")
        self.assertEqual(row["is_buy_now"], 1)
        self.assertEqual(row["current_price"], 7400)
        self.assertEqual(row["plate_number"], "69909")
        self.assertEqual(row["plate_code"], "H")
        # Plate rows never show up as detail enrichment candidates.
        now = datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(self.store.enrich_candidates(now, 30, 10), [])
        # A pending plate row from before the policy is retired with its queue rows.
        self.store.conn.execute(
            "UPDATE items SET detail_status = 'pending' WHERE id = ?", (res.item_id,)
        )
        self.store.conn.execute(
            """
            INSERT INTO assets(item_id, kind, position, source_url, download_url, status, created_at, updated_at)
            VALUES (?, 'image', 0, 'https://cdn/plate.png', 'https://cdn/plate.png', 'pending', ?, ?)
            """,
            (res.item_id, "2026-12-29T00:00:00Z", "2026-12-29T00:00:00Z"),
        )
        self.assertEqual(self.store.skip_details_for_families(DETAIL_SKIP_FAMILIES, "2026-12-29T01:00:00Z"), 1)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (res.item_id,)).fetchone()
        self.assertEqual(row["detail_status"], "skipped")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)

        # Even if a plate image asset were still queued, the queue filter skips it.
        d = detail(type_id=4, images=1, docs=0)  # vehicles by type 4
        plate_detail = detail(type_id=9, images=2, docs=1)
        self.assertEqual(apply_image_policy(plate_detail, {"properties"}), 2)
        self.assertEqual(plate_detail.images, [])
        self.assertEqual(len(plate_detail.documents), 1)
        self.assertEqual(apply_image_policy(d, {"properties"}), 0)

        # Cover mode keeps only the first property image, all documents intact.
        cover_detail = detail(type_id=9, images=3, docs=2)
        self.assertEqual(apply_image_policy(cover_detail, set(), "cover"), 2)
        self.assertEqual([img.position for img in cover_detail.images], [0])
        self.assertEqual(len(cover_detail.documents), 2)

    def test_queue_skips_images_of_selected_families_but_keeps_documents(self):
        # Vehicle with an image + document, property with an image + document.
        self.store.save_detail(detail(type_id=4, lot="v1", images=1, docs=1), "https://x/v1", "2026-12-29T00:00:00Z")
        self.store.save_detail(detail(type_id=9, lot="p1", images=1, docs=1), "https://x/p1", "2026-12-29T00:00:00Z")
        rows = self.store.pending_assets_for_download("all", skip_image_families={"vehicles"})
        picked = sorted((r["kind"], r["filename"]) for r in rows)
        self.assertEqual(
            picked,
            [("document", "doc0.pdf"), ("document", "doc0.pdf"), ("image", "img0.jpg")],
        )
        kinds_for_vehicle = [
            r["kind"]
            for r in self.store.pending_assets_for_download("all", skip_image_families={"vehicles", "properties"})
        ]
        self.assertEqual(kinds_for_vehicle, ["document", "document"])

    def test_reopen_listing_episodes_lifecycle(self):
        # 1. Existing ended property re-listed in the reopen section.
        active = self.store.upsert_listing(
            listing(type_id=9, lot="23260", family="properties", price=55000000, bids=17, ends_at="2026-12-09T13:12:41Z"),
            "2026-12-09T12:00:00Z",
        )
        self.store.finalize_missing(set(), {9}, "2026-12-09T14:00:00Z")
        reopen_item = ListingItem(
            auction_type_id=9,
            lot_id="23260",
            family="properties",
            url="https://www.emiratesauction.com/auctions/properties/23260/9",
            title="Residential / Commercial BLDG",
            current_price=55000000,
            bids=17,
            ends_at="2026-12-09T13:12:41Z",
            description="Full property description",
            reopen_price=62330000,
            reopen_price_str="62,330,000",
            remove_at="2027-01-02T06:23:23Z",
        )
        item_id, is_new = self.store.upsert_reopen_listing(reopen_item, "2026-12-10T00:00:00Z")
        self.assertEqual(item_id, active.item_id)
        self.assertTrue(is_new)
        closed = self.store.close_missing_reopen({item_id}, "2026-12-10T02:00:00Z")
        self.assertEqual(closed, {"reopened": 0, "expired": 0, "gone": 0})
        # Still listed: episode stays open, values refresh.
        reopen_item.reopen_price = 63000000
        reopen_item.reopen_price_str = "63,000,000"
        _, is_new = self.store.upsert_reopen_listing(reopen_item, "2026-12-10T04:00:00Z")
        self.assertFalse(is_new)
        counts = self.store.reopen_counts()
        self.assertEqual(counts["open"], 1)
        self.assertEqual(counts["episodes"], 1)
        ep = self.store.conn.execute("SELECT * FROM reopen_listings").fetchone()
        self.assertEqual(ep["reopen_price"], 63000000)
        self.assertEqual(ep["last_seen_at"], "2026-12-10T04:00:00Z")
        self.assertIsNone(ep["closed_at"])
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        self.assertEqual(row["description"], "Full property description")

        # 2. Lot is reopened: back in the active listing and gone from reopen list.
        self.store.upsert_listing(
            listing(type_id=9, lot="23260", family="properties", price=63000000, bids=1, ends_at="2027-01-20T13:00:00Z"),
            "2026-12-11T00:00:00Z",
        )
        closed = self.store.close_missing_reopen(set(), "2026-12-11T00:00:00Z")
        self.assertEqual(closed, {"reopened": 1, "expired": 0, "gone": 0})
        ep = self.store.conn.execute("SELECT * FROM reopen_listings").fetchone()
        self.assertEqual(ep["close_reason"], "reopened")
        self.assertEqual(ep["closed_at"], "2026-12-11T00:00:00Z")
        self.assertEqual(self.store.reopen_counts()["reopened"], 1)
        events = [r["event"] for r in self.store.conn.execute("SELECT event FROM observations ORDER BY id")]
        self.assertEqual(events, ["listing", "ended", "reopened"])

        # 3. A property first discovered in the reopen list gets its own ended row.
        other = ListingItem(
            auction_type_id=9,
            lot_id="99999",
            family="properties",
            url="https://www.emiratesauction.com/auctions/properties/99999/9",
            title="Villa",
            current_price=1000000,
            bids=3,
            ends_at="2026-12-15T13:00:00Z",
            description="Villa description",
            reopen_price=1100000,
            reopen_price_str="1,100,000",
            remove_at="2027-01-01T00:00:00Z",
        )
        new_id, is_new = self.store.upsert_reopen_listing(other, "2026-12-16T00:00:00Z")
        self.assertTrue(is_new)
        row = self.store.conn.execute("SELECT * FROM items WHERE id = ?", (new_id,)).fetchone()
        self.assertEqual(row["status"], "ended")
        self.assertEqual(row["final_price"], 1000000)
        self.assertEqual(row["final_bids"], 3)
        self.assertEqual(row["final_price_confidence"], "reopen_listing")
        self.assertEqual(row["description"], "Villa description")
        self.assertEqual(row["detail_status"], "skipped")
        # Vanishes from the reopen list after its DateToRemove -> expired episode.
        closed = self.store.close_missing_reopen(set(), "2027-01-02T00:00:00Z")
        self.assertEqual(closed, {"reopened": 0, "expired": 1, "gone": 0})
        counts = self.store.reopen_counts()
        self.assertEqual(counts, {"episodes": 2, "open": 0, "reopened": 1})

    def test_exports_include_reopen_properties_csv(self):
        import csv
        from ea_tracker.config import Settings
        from ea_tracker.exports import export_all

        item = ListingItem(
            auction_type_id=9,
            lot_id="23260",
            family="properties",
            url="https://www.emiratesauction.com/auctions/properties/23260/9",
            title="Building",
            current_price=55000000,
            bids=17,
            ends_at="2026-12-09T13:12:41Z",
            reopen_price=62330000,
            reopen_price_str="62,330,000",
            remove_at="2027-01-02T06:23:23Z",
        )
        self.store.upsert_reopen_listing(item, "2026-12-10T00:00:00Z")
        self.store.conn.commit()
        settings = Settings(data_dir=Path(self.tmp.name))
        counts = export_all(self.store, settings)
        self.assertEqual(counts["reopen_properties"], 1)
        with (settings.exports_dir / "reopen_properties.csv").open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lot_id"], "23260")
        self.assertEqual(rows[0]["reopen_price"], "62330000")
        self.assertEqual(rows[0]["item_status"], "ended")
        self.assertEqual(rows[0]["close_reason"], "")

    def test_enrich_candidates_prioritizes_properties_and_refreshes_weekly(self):
        now = datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc)
        self.store.upsert_listing(
            listing(type_id=4, lot="10", ends_at="2026-12-29T03:00:00Z"),
            "2026-12-29T00:00:00Z",
        )
        self.store.upsert_listing(
            listing(type_id=9, lot="23467", ends_at="2027-03-01T14:00:00Z", family="properties"),
            "2026-12-29T00:00:00Z",
        )
        rows = self.store.enrich_candidates(now, 30, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["family"], "properties")

        # A property detail fetched 10 days ago is refreshed even when the
        # general refresh window is 30 days, so newly added documents appear.
        with self.store.conn:
            self.store.save_detail(detail(), "https://example.test/p/23467", "2026-12-19T00:00:00Z")
        rows = self.store.enrich_candidates(now, 30, 10)
        self.assertEqual([r["lot_id"] for r in rows], ["23467", "10"])

    def test_exports_include_property_documents_and_titles(self):
        import csv
        from ea_tracker.config import Settings
        from ea_tracker.exports import export_all

        self.store.upsert_listing(
            listing(type_id=9, lot="23467", family="properties"),
            "2026-12-29T00:00:00Z",
        )
        with self.store.conn:
            self.store.save_detail(detail(docs=2), "https://example.test/p/23467", "2026-12-29T00:00:00Z")
        settings = Settings(data_dir=Path(self.tmp.name))
        counts = export_all(self.store, settings)
        self.assertEqual(counts["property_documents"], 2)
        with (settings.exports_dir / "property_documents.csv").open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["description"], "Useful description")
        self.assertEqual(rows[0]["document_title"], "Report")
        with (settings.exports_dir / "active_items.csv").open(encoding="utf-8", newline="") as handle:
            active = list(csv.DictReader(handle))
        self.assertEqual(active[0]["document_titles"], "Report")


if __name__ == "__main__":
    unittest.main()
