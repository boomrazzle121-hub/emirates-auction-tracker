import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ea_tracker.config import Settings
from ea_tracker.images import optimize_image
from ea_tracker.media import download_pending
from ea_tracker.models import ParsedAsset, ParsedDetail
from ea_tracker.net import HttpResponse
from ea_tracker.store import Store

try:
    from PIL import Image, ImageOps

    HAS_PIL = Image is not None
except Exception:  # Pillow is optional
    Image = ImageOps = None
    HAS_PIL = False


def gradient_image(width=1600, height=1200, mode="RGB"):
    base = Image.radial_gradient("L").resize((width, height))
    if mode == "RGBA":
        im = ImageOps.colorize(base, "#102040", "#f0c040").convert("RGBA")
        alpha = Image.radial_gradient("L").resize((width, height))
        im.putalpha(alpha)
        return im
    return ImageOps.colorize(base, "#102040", "#f0c040").convert("RGB")


def jpeg_bytes(width=1600, height=1200, quality=95):
    buf = io.BytesIO()
    gradient_image(width, height).save(buf, "JPEG", quality=quality)
    return buf.getvalue()


class SettingsEnvTests(unittest.TestCase):
    def test_image_optimization_env_parsing(self):
        s = Settings.from_env(
            data_dir="data",
            env={
                "EA_OPTIMIZE_IMAGES": "false",
                "EA_IMAGE_FORMAT": "AVIF",
                "EA_IMAGE_MAX_EDGE": "800",
                "EA_IMAGE_QUALITY": "55",
            },
        )
        self.assertFalse(s.optimize_images)
        self.assertEqual(s.image_format, "avif")
        self.assertEqual(s.image_max_edge, 800)
        self.assertEqual(s.image_quality, 55)

    def test_invalid_values_fall_back_to_defaults(self):
        s = Settings.from_env(
            data_dir="data",
            env={"EA_IMAGE_FORMAT": "bmp", "EA_IMAGE_MAX_EDGE": "-5", "EA_IMAGE_QUALITY": "500"},
        )
        self.assertEqual(s.image_format, "avif")
        self.assertEqual(s.image_max_edge, 0)
        self.assertEqual(s.image_quality, 100)
        self.assertTrue(s.optimize_images)

    def test_defaults_are_avif_20_360_cover_properties_and_rentals_only(self):
        from ea_tracker.config import KNOWN_FAMILIES

        s = Settings.from_env(data_dir="data", env={})
        self.assertEqual(s.image_format, "avif")
        self.assertEqual(s.image_quality, 20)
        self.assertEqual(s.image_max_edge, 360)
        self.assertEqual(s.image_mode, "cover")
        self.assertEqual(s.skip_image_families, KNOWN_FAMILIES - {"properties", "rentals"})
        self.assertNotIn("properties", s.skip_image_families)
        self.assertNotIn("rentals", s.skip_image_families)
        # WebP fallback format gets its own sensible quality default.
        w = Settings.from_env(data_dir="data", env={"EA_IMAGE_FORMAT": "webp"})
        self.assertEqual(w.image_format, "webp")
        self.assertEqual(w.image_quality, 78)

    def test_skip_image_families_env_and_overrides(self):
        s = Settings.from_env(
            data_dir="data",
            env={"EA_SKIP_IMAGE_FAMILIES": "plates_online, plates_buy_now, vehicles"},
        )
        self.assertIn("vehicles", s.skip_image_families)
        self.assertIn("plates_buy_now", s.skip_image_families)
        cleared = Settings.from_env(data_dir="data", env={"EA_SKIP_IMAGE_FAMILIES": "none"})
        self.assertEqual(cleared.skip_image_families, frozenset())
        overridden = s.with_overrides(skip_image_families="vehicles,plates_online")
        self.assertEqual(overridden.skip_image_families, frozenset({"vehicles", "plates_online"}))


class OptimizeImageTests(unittest.TestCase):
    def test_missing_pillow_returns_none(self):
        with mock.patch("ea_tracker.images._load_pil", return_value=None):
            self.assertIsNone(optimize_image(b"anything", "image/jpeg", fmt="webp"))

    def test_skips_non_raster_and_unknown_format(self):
        self.assertIsNone(optimize_image(b"%PDF-1.7", "application/pdf", fmt="webp"))
        self.assertIsNone(optimize_image(b"<svg></svg>", "image/svg+xml", fmt="webp"))
        self.assertIsNone(optimize_image(b"\xff\xd8\xff\xe0", "image/jpeg", fmt="bmp"))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_garbage_jpeg_returns_none(self):
        self.assertIsNone(optimize_image(b"\xff\xd8\xff\xe0not-a-real-photo", "image/jpeg"))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_jpeg_to_webp_resizes_and_shrinks(self):
        source = jpeg_bytes()
        out = optimize_image(source, "image/jpeg", fmt="webp", max_edge=960, quality=78)
        self.assertIsNotNone(out)
        self.assertEqual(out.content_type, "image/webp")
        self.assertEqual(out.ext, "webp")
        self.assertLess(len(out.body), len(source))
        with Image.open(io.BytesIO(out.body)) as im:
            self.assertEqual(im.format, "WEBP")
            self.assertEqual(im.size, (960, 720))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_avif_encoder_when_available(self):
        source = jpeg_bytes()
        out = optimize_image(source, "image/jpeg", fmt="avif", max_edge=960, quality=55)
        if out is None:
            self.skipTest("Pillow was built without an AVIF encoder")
        self.assertEqual(out.content_type, "image/avif")
        self.assertEqual(out.ext, "avif")
        self.assertLess(len(out.body), len(source))
        with Image.open(io.BytesIO(out.body)) as im:
            self.assertEqual(im.format, "AVIF")
            self.assertEqual(im.size, (960, 720))

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_avif_encoder_failure_falls_back_to_webp(self):
        source = jpeg_bytes()
        from ea_tracker import images as images_mod

        def fake_save(im, pil_format, quality):
            if pil_format == "AVIF":
                raise OSError("encoder missing")
            buf = io.BytesIO()
            im.save(buf, "WEBP", quality=quality, method=6)
            return buf.getvalue()

        with mock.patch("ea_tracker.images._save_image", side_effect=fake_save):
            out = optimize_image(source, "image/jpeg", fmt="avif", max_edge=960, quality=50)
        self.assertIsNotNone(out)
        self.assertEqual(out.content_type, "image/webp")
        self.assertEqual(out.ext, "webp")
        self.assertLess(len(out.body), len(source))
        with Image.open(io.BytesIO(out.body)) as im:
            self.assertEqual(im.format, "WEBP")

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_default_format_is_avif(self):
        source = jpeg_bytes()
        out = optimize_image(source, "image/jpeg")
        self.assertIsNotNone(out)
        if out.ext == "avif":
            with Image.open(io.BytesIO(out.body)) as im:
                self.assertEqual(im.format, "AVIF")
        else:
            # Pillow build without AVIF falls back to WebP automatically.
            self.assertEqual(out.ext, "webp")

    @unittest.skipUnless(HAS_PIL, "Pillow is not installed")
    def test_png_with_alpha_keeps_transparency_in_webp(self):
        buf = io.BytesIO()
        gradient_image(1400, 1000, mode="RGBA").save(buf, "PNG")
        source = buf.getvalue()
        out = optimize_image(source, "image/png", fmt="webp", max_edge=800, quality=78)
        self.assertIsNotNone(out)
        self.assertLess(len(out.body), len(source))
        with Image.open(io.BytesIO(out.body)) as im:
            self.assertEqual(im.mode, "RGBA")
            self.assertEqual(im.size, (800, 571))


class _FakeHttp:
    def __init__(self, responses):
        self.responses = responses

    def get(self, url, **kwargs):
        return self.responses[url]


@unittest.skipUnless(HAS_PIL, "Pillow is not installed")
class MediaOptimizationIntegrationTests(unittest.TestCase):
    def test_downloaded_image_is_stored_as_optimized_webp(self):
        source = jpeg_bytes(1600, 1200)
        url = "https://cdn.test/photo.jpg"
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                data_dir=Path(tmp),
                optimize_images=True,
                image_format="webp",
                image_max_edge=960,
                image_mode="all",
                skip_image_families=frozenset(),
            )
            store = Store(settings.db_path)
            store.init_schema()
            d = ParsedDetail(
                auction_type_id=4,
                lot_id="1",
                title="Car",
                images=[ParsedAsset("image", 0, url, url, None, "photo")],
                documents=[],
            )
            store.save_detail(d, "https://x/1", "2026-12-29T00:00:00Z")
            try:
                http = _FakeHttp({url: HttpResponse(200, url, {"content-type": "image/jpeg"}, source)})
                stats = download_pending(store, http, settings, max_files=10, max_mb=10, image_mode="all")
                self.assertEqual(stats.downloaded, 1)
                self.assertLess(stats.bytes_downloaded, len(source))
                row = store.conn.execute("SELECT * FROM assets").fetchone()
                self.assertEqual(row["content_type"], "image/webp")
                self.assertTrue(row["stored_path"].endswith(".webp"))
                stored = (settings.data_dir / row["stored_path"]).read_bytes()
                self.assertEqual(row["sha256"], hashlib.sha256(stored).hexdigest())
                self.assertEqual(row["bytes"], len(stored))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
