import hashlib
import tempfile
import unittest
from pathlib import Path

from ea_tracker.config import Settings
from ea_tracker.media import _sniff, download_pending
from ea_tracker.models import ParsedAsset, ParsedDetail
from ea_tracker.net import HttpResponse
from ea_tracker.store import Store

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
PDF = b"%PDF-1.7\nfake-pdf-body"


class FakeHttp:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        return self.responses.get(
            url, HttpResponse(status=404, url=url, headers={}, body=b"", error="HTTP 404")
        )


def _setup(td, assets):
    settings = Settings(data_dir=Path(td), image_mode="all", skip_image_families=frozenset())
    store = Store(settings.db_path)
    store.init_schema()
    d = ParsedDetail(auction_type_id=4, lot_id="1", title="Car", images=[], documents=[])
    for kind, pos, url, download in assets:
        (d.images if kind == "image" else d.documents).append(
            ParsedAsset(kind, pos, url, download, None, f"{kind}{pos}")
        )
    store.save_detail(d, "https://x/1", "2026-12-29T00:00:00Z")
    return settings, store


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_sniff_valid_and_invalid(self):
        self.assertEqual(_sniff(PDF, "application/pdf", "document", "x.pdf"), ("application/pdf", "pdf"))
        self.assertEqual(_sniff(PNG, "image/png", "image", "x.png"), ("image/png", "png"))
        ok, err = _sniff(b"<html>blocked</html>", "image/jpeg", "image", "x.jpg")
        self.assertIsNone(ok)
        self.assertIn("HTML", err or "")
        ok, err = _sniff(b"not an image", "text/plain", "image", "x.jpg")
        self.assertIsNone(ok)

    def test_download_dedupe_and_hash(self):
        img1 = "https://cdn.test/a.jpg"
        img2 = "https://cdn.test/b.jpg"
        doc = "https://cdn.test/report.pdf"
        settings, store = _setup(
            self.tmp.name,
            [
                ("image", 0, img1, img1),
                ("image", 1, img2, img2),
                ("document", 0, doc, doc),
            ],
        )
        try:
            http = FakeHttp(
                {
                    img1: HttpResponse(200, img1, {"content-type": "image/png"}, PNG),
                    img2: HttpResponse(200, img2, {"content-type": "image/png"}, PNG),
                    doc: HttpResponse(200, doc, {"content-type": "application/pdf"}, PDF),
                }
            )
            stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="all")
            self.assertEqual(stats.attempted, 3)
            self.assertEqual(stats.downloaded, 3)
            self.assertEqual(stats.failed, 0)
            self.assertEqual(stats.bytes_downloaded, len(PNG) * 2 + len(PDF))
            # Documents are fetched before gallery images.
            self.assertEqual(http.calls[0], doc)

            rows = store.conn.execute("SELECT * FROM assets ORDER BY id").fetchall()
            self.assertTrue(all(r["status"] == "downloaded" for r in rows))
            sha_png = hashlib.sha256(PNG).hexdigest()
            img_rows = [r for r in rows if r["kind"] == "image"]
            self.assertEqual(img_rows[0]["stored_path"], img_rows[1]["stored_path"])
            self.assertEqual(img_rows[0]["stored_path"], f"media/{sha_png[:2]}/{sha_png}.png")
            self.assertTrue((settings.data_dir / img_rows[0]["stored_path"]).exists())
            doc_row = next(r for r in rows if r["kind"] == "document")
            self.assertTrue(doc_row["stored_path"].endswith(".pdf"))
            self.assertTrue((settings.data_dir / doc_row["stored_path"]).exists())
        finally:
            store.close()

    def test_archive_cap_pauses_downloads_without_deleting(self):
        doc = "https://cdn.test/report.pdf"
        settings, store = _setup(self.tmp.name, [("document", 0, doc, doc)])
        try:
            tiny_cap = len(PDF) / (1024 * 1024 * 1024)
            settings = settings.with_overrides(media_archive_cap_gb=tiny_cap)
            with store.conn:
                store.mark_asset_downloaded(
                    1, sha256=hashlib.sha256(PDF).hexdigest(), stored_path="media/x.pdf",
                    content_type="application/pdf", size=len(PDF), now_iso="2026-12-29T00:00:00Z",
                )
            http = FakeHttp({})
            stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="all")
            self.assertEqual(stats.attempted, 0)
            self.assertTrue(stats.reached_budget)
            self.assertEqual(http.calls, [])
            row = store.conn.execute("SELECT status, stored_path FROM assets WHERE id = 1").fetchone()
            self.assertEqual((row["status"], row["stored_path"]), ("downloaded", "media/x.pdf"))
        finally:
            store.close()

    def test_budget_and_cover_mode(self):
        img0 = "https://cdn.test/0.jpg"
        img1 = "https://cdn.test/1.jpg"
        doc = "https://cdn.test/d.pdf"
        settings, store = _setup(
            self.tmp.name,
            [("image", 0, img0, img0), ("image", 1, img1, img1), ("document", 0, doc, doc)],
        )
        try:
            http = FakeHttp(
                {
                    img0: HttpResponse(200, img0, {"content-type": "image/png"}, PNG),
                    img1: HttpResponse(200, img1, {"content-type": "image/png"}, PNG),
                    doc: HttpResponse(200, doc, {"content-type": "application/pdf"}, PDF),
                }
            )
            stats = download_pending(store, http, settings, max_files=1, max_mb=10, image_mode="all")
            self.assertEqual(stats.downloaded, 1)
            self.assertTrue(stats.reached_budget)
            self.assertEqual(len(http.calls), 1)

            stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="cover")
            self.assertEqual(stats.downloaded, 1)  # image position 0 only; position 1 stays pending
            pending = store.conn.execute("SELECT position FROM assets WHERE status='pending'").fetchall()
            self.assertEqual([r["position"] for r in pending], [1])
        finally:
            store.close()

    def test_skip_image_families_leaves_images_pending_but_downloads_documents(self):
        img = "https://cdn.test/0.jpg"
        doc = "https://cdn.test/d.pdf"
        settings, store = _setup(
            self.tmp.name, [("image", 0, img, img), ("document", 0, doc, doc)]
        )
        settings = settings.with_overrides(skip_image_families="vehicles")
        try:
            http = FakeHttp(
                {
                    img: HttpResponse(200, img, {"content-type": "image/png"}, PNG),
                    doc: HttpResponse(200, doc, {"content-type": "application/pdf"}, PDF),
                }
            )
            stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="all")
            self.assertEqual(stats.attempted, 1)
            self.assertEqual(stats.downloaded, 1)
            self.assertEqual(http.calls, [doc])
            statuses = {r["kind"]: r["status"] for r in store.conn.execute("SELECT kind, status FROM assets")}
            self.assertEqual(statuses, {"image": "pending", "document": "downloaded"})
        finally:
            store.close()

    def test_bad_html_fails_after_retries(self):
        img = "https://cdn.test/bad.jpg"
        settings, store = _setup(self.tmp.name, [("image", 0, img, img)])
        try:
            http = FakeHttp(
                {img: HttpResponse(200, img, {"content-type": "text/html"}, b"<!DOCTYPE html><html>nope</html>")}
            )
            for i in range(3):
                stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="all")
                self.assertEqual(stats.failed, 1)
            row = store.conn.execute("SELECT * FROM assets").fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["attempts"], 3)
            self.assertIsNone(row["stored_path"])
            # A failed asset is not retried again.
            self.assertEqual(download_pending(store, http, settings, max_files=10, max_mb=10).attempted, 0)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
