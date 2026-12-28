import json
import unittest
from pathlib import Path

from ea_tracker.parsers import DetailParseError, parse_detail_html

FIXTURES = Path(__file__).parent / "fixtures"


def _html_for(name: str) -> str:
    details = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    next_data = {"props": {"pageProps": {"fallback": {"detailsData": details}}}}
    return (
        "<html><body><script id=\"__NEXT_DATA__\" type=\"application/json\">"
        + json.dumps(next_data)
        + "</script></body></html>"
    )


class ParserTests(unittest.TestCase):
    def test_vehicle_detail(self):
        d = parse_detail_html(_html_for("detail_vehicle.json"), "https://example.test/vehicle")
        self.assertIsNotNone(d)
        self.assertEqual(d.auction_type_id, 4)
        self.assertEqual(d.lot_id, "686281")
        self.assertEqual(d.title, "2019 Chevrolet Malibu")
        self.assertEqual(d.price, 12000)
        self.assertEqual(d.bids, 0)
        self.assertEqual(d.ends_at, "2027-01-05T14:00:00Z")
        self.assertEqual(d.year, 2019)
        self.assertEqual(d.make, "Chevrolet")
        self.assertEqual(d.model, "Malibu")
        self.assertEqual(d.odometer_km, 184485)
        self.assertEqual(d.odometer_raw, "184,485 Km")
        self.assertEqual(d.specs.get("Make"), "Chevrolet")
        self.assertEqual(len(d.images), 32)
        self.assertIn("w_1280,h_960", d.images[0].download_url)
        self.assertEqual(len(d.documents), 1)
        self.assertEqual(d.documents[0].title, "Inspection Report")
        self.assertTrue(d.documents[0].source_url.endswith("/686281.pdf"))
        self.assertIn("highlights", d.extra)
        self.assertIn("Ras Al Khor", d.location)

    def test_property_detail_uses_auction_id_and_documents(self):
        d = parse_detail_html(_html_for("detail_property.json"), "https://example.test/property")
        self.assertIsNotNone(d)
        # Id is the auction lot id; Lot/PropertyId (5318) is a different internal id.
        self.assertEqual(d.lot_id, "23467")
        self.assertEqual(d.auction_type_id, 9)
        self.assertEqual(d.price, 101912036)
        self.assertEqual(d.area_sqft, 39200.0)
        self.assertEqual(d.emirate, "Dubai")
        self.assertEqual(len(d.images), 63)
        self.assertEqual(len(d.documents), 2)
        self.assertEqual({doc.title for doc in d.documents}, {"Municipality Plan", "Tenancy Contract"})
        self.assertTrue(d.description.startswith("Luxurious Hotel Building"))
        self.assertIn("Dubai", d.location)

    def test_surplus_detail_description_from_options(self):
        d = parse_detail_html(_html_for("detail_surplus.json"), "https://example.test/surplus")
        self.assertIsNotNone(d)
        self.assertEqual(d.lot_id, "683970")
        self.assertEqual(d.auction_type_id, 5)
        self.assertEqual(d.price, 131300)
        self.assertEqual(len(d.images), 33)
        self.assertEqual(len(d.documents), 1)
        self.assertTrue(d.documents[0].source_url.endswith("/683970.pdf"))
        self.assertIn("Inspection is available", d.description or "")
        self.assertIsNone(d.year)

    def test_online_plate_detail(self):
        d = parse_detail_html(_html_for("detail_plate.json"), "https://example.test/plate")
        self.assertIsNotNone(d)
        self.assertEqual(d.auction_type_id, 58)
        self.assertEqual(d.lot_id, "677764")
        self.assertEqual(d.price, 15100)
        self.assertEqual(d.bids, 7)
        self.assertEqual(d.ends_at, "2027-01-04T16:30:00Z")
        self.assertEqual(d.plate_number, "2299")
        self.assertEqual(d.plate_code, "D")
        self.assertEqual(d.plate_pattern, "XXYY")
        self.assertEqual(len(d.images), 1)
        self.assertEqual(
            d.images[0].source_url,
            "https://cdn.emiratesauction.com/PLATES/ajmns/300/D/2299.png",
        )
        self.assertEqual(len(d.documents), 0)

    def test_buy_now_plate_has_no_end_or_bids(self):
        d = parse_detail_html(_html_for("detail_buynow_plate.json"), "https://example.test/plate")
        self.assertIsNotNone(d)
        self.assertEqual(d.auction_type_id, 14)
        self.assertEqual(d.lot_id, "21745")
        self.assertEqual(d.price, 12400)
        self.assertIsNone(d.ends_at)
        self.assertIsNone(d.bids)
        self.assertEqual(len(d.images), 1)

    def test_no_details_data_returns_none(self):
        next_data = {"props": {"pageProps": {"fallback": {"detailsData": None}}}}
        html = (
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(next_data)
            + "</script>"
        )
        self.assertIsNone(parse_detail_html(html, "https://example.test/ended"))

    def test_missing_or_broken_next_data_raises(self):
        with self.assertRaises(DetailParseError):
            parse_detail_html("<html>challenge page</html>", "https://example.test/x")
        with self.assertRaises(DetailParseError):
            parse_detail_html('<script id="__NEXT_DATA__" type="application/json">{bad</script>', "https://example.test/x")


if __name__ == "__main__":
    unittest.main()
