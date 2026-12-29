import unittest

from ea_tracker.config import PREVIOUS_PROPERTIES_SPEC, SOURCE_BY_TYPE, SOURCE_SPECS, SourceSpec
from ea_tracker.net import HttpResponse
from ea_tracker.sources import build_payload, fetch_previous_properties, fetch_source, normalize_listing_item


def _response(payload, status=200):
    import json

    return HttpResponse(
        status=status,
        url="https://example.test",
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode("utf-8") if payload is not None else b"",
    )


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post_json(self, url, payload, **kwargs):
        self.calls.append((url, payload))
        return self.responses.pop(0)


class SourceTests(unittest.TestCase):
    def test_payloads_carry_auction_type(self):
        p = build_payload("vehicles", 4, 0)
        self.assertEqual(p["VehicleFilterRequest"]["AuctionTypeId"], 4)
        self.assertEqual(p["PageSize"], 1000)
        p = build_payload("surplus", 40, 2)
        self.assertEqual(p["SurplusFilterRequest"]["AuctionTypeId"], 40)
        self.assertEqual(p["PageIndex"], 2)
        p = build_payload("plates", 58, 0)
        self.assertEqual(p["PlateFilterRequest"]["AuctionTypeId"], 58)
        p = build_payload("properties", 9, 0)
        self.assertIn("PropertyFilterRequest", p)
        self.assertNotIn("IsPrevious", p)
        prev = build_payload("properties_previous", 9, 0)
        self.assertTrue(prev["IsPrevious"])
        self.assertIn("PropertyFilterRequest", prev)

    def test_source_catalog_covers_current_public_families(self):
        counts = {}
        for spec in SOURCE_SPECS:
            counts[spec.family] = counts.get(spec.family, 0) + 1
        self.assertEqual(counts["vehicles"], 4)
        self.assertEqual(counts["properties"], 1)
        self.assertEqual(counts["plates_online"], 9)
        self.assertGreaterEqual(counts["surplus"], 10)
        self.assertIn(58, SOURCE_BY_TYPE)

    def test_normalize_plate_listing(self):
        spec = SOURCE_BY_TYPE[58]
        raw = {
            "Id": 677764,
            "PlateNumber": 2299,
            "PlateCode": "D",
            "PlatePattern": "XXYY",
            "EventTitle": "Plate Auction2299",
            "CurrentPriceStr": "15,100",
            "Bids": 7,
            "EndDate": "2027-01-04T20:30:00",
            "MinIncrement": 100,
            "Currency": "AED",
            "SharingLink": "\nhttps://www.emiratesauction.com/auctions/plates/online/677764/58",
            "cdnSuffixShortPlate": "ajmns",
        }
        item = normalize_listing_item(raw, spec)
        self.assertIsNotNone(item)
        self.assertEqual(item.lot_id, "677764")
        self.assertEqual(item.current_price, 15100)
        self.assertEqual(item.bids, 7)
        self.assertEqual(item.ends_at, "2027-01-04T16:30:00Z")
        self.assertEqual(item.url, "https://www.emiratesauction.com/auctions/plates/online/677764/58")
        self.assertEqual(item.main_image_url, "https://cdn.emiratesauction.com/PLATES/ajmns/300/D/2299.png")
        self.assertFalse(item.is_buy_now)

    def test_normalize_property_and_buy_now(self):
        prop = normalize_listing_item(
            {
                "Id": 23467,
                "Lot": 23467,
                "Title": "Residential / Commercial BLDG",
                "CurrentPriceStr": "101,912,036",
                "Bids": 0,
                "EndDate": "2026-12-29T17:00:00",
                "EmirateName": "Dubai",
                "Address": "AL Twar Fifth  ",
                "AreaInFoot": "39200",
                "SharingLink": "https://www.emiratesauction.com/auctions/properties/23467/9",
            },
            SOURCE_BY_TYPE[9],
        )
        self.assertEqual(prop.lot_id, "23467")
        self.assertEqual(prop.emirate, "Dubai")
        self.assertEqual(prop.area_sqft, 39200.0)
        self.assertEqual(prop.ends_at, "2026-12-29T13:00:00Z")

        bn = normalize_listing_item(
            {
                "Id": 273525,
                "PlateNumber": 69909,
                "PlateCode": "H",
                "CurrentPriceStr": "7,400",
                "IsExpired": True,
                "cdnSuffixShortPlate": "fujns",
                "SharingLink": "https://www.emiratesauction.com/auctions/plates/buy-now/273525/14",
            },
            SOURCE_BY_TYPE[14],
        )
        self.assertTrue(bn.is_buy_now)
        self.assertIsNone(bn.ends_at)
        self.assertIsNone(bn.bids)
        self.assertIn("buy-now/273525/14", bn.url)
        self.assertEqual(bn.title, "Plate H 69909")

    def test_normalize_previous_property_reopen_fields(self):
        raw = {
            "Id": 23260,
            "Lot": 23260,
            "PropertyId": 10702,
            "Title": "Residential / Commercial BLDG",
            "CurrentPriceStr": "55,000,000",
            "ReOpenPrice": 62330000,
            "ReOpenPriceStr": "62,330,000",
            "Bids": 17,
            "EndDate": "2026-12-09T17:12:41",
            "DateToRemoveTimestamp": 1798871003,
            "EmirateName": "Dubai",
            "Address": "AL Twar Fifth  ",
            "AreaInFoot": "25500",
            "Description": "<p>Building details &amp; notes</p>",
            "SharingLink": "https://www.emiratesauction.com/auctions/properties/23260/9",
        }
        item = normalize_listing_item(raw, PREVIOUS_PROPERTIES_SPEC)
        self.assertIsNotNone(item)
        self.assertEqual(item.family, "properties")
        self.assertEqual(item.auction_type_id, 9)
        self.assertEqual(item.lot_id, "23260")
        self.assertEqual(item.current_price, 55000000)
        self.assertEqual(item.bids, 17)
        self.assertEqual(item.ends_at, "2026-12-09T13:12:41Z")
        self.assertEqual(item.reopen_price, 62330000)
        self.assertEqual(item.reopen_price_str, "62,330,000")
        self.assertEqual(item.remove_at, "2027-01-02T06:23:23Z")
        self.assertEqual(item.description, "Building details & notes")

    def test_fetch_previous_properties_sends_is_previous(self):
        payload = {
            "Data": [
                {
                    "Id": 23260,
                    "Title": "Building",
                    "CurrentPriceStr": "55,000,000",
                    "ReOpenPrice": 62330000,
                    "ReOpenPriceStr": "62,330,000",
                    "Bids": 17,
                    "EndDate": "2026-12-09T17:12:41",
                }
            ],
            "TotalCount": 1,
            "AuctionTypeId": 9,
        }
        http = FakeHttp([_response(payload)])
        out = fetch_previous_properties(http)
        self.assertEqual(out.status, "ok")
        self.assertEqual(len(out.items), 1)
        self.assertEqual(out.items[0].reopen_price, 62330000)
        self.assertEqual(http.calls[0][0], "https://apiv8.emiratesauction.net/api/Properties")
        self.assertTrue(http.calls[0][1]["IsPrevious"])

    def test_pagination_dedup_and_stop(self):
        spec = SOURCE_BY_TYPE[4]
        page1 = {
            "Data": [
                {"Id": 1, "Title": "A", "CurrentPriceStr": "100", "Bids": 0, "EndDate": "2027-01-01T00:00:00"},
                {"Id": 2, "Title": "B", "CurrentPriceStr": "200", "Bids": 1, "EndDate": "2027-01-01T00:00:00"},
            ],
            "TotalCount": 4,
        }
        page2 = {
            "Data": [
                {"Id": 2, "Title": "B", "CurrentPriceStr": "200", "Bids": 1, "EndDate": "2027-01-01T00:00:00"},
                {"Id": 3, "Title": "C", "CurrentPriceStr": "300", "Bids": 2, "EndDate": "2027-01-01T00:00:00"},
                {"Id": 4, "Title": "D", "CurrentPriceStr": "400", "Bids": 3, "EndDate": "2027-01-01T00:00:00"},
            ],
            "TotalCount": 4,
        }
        http = FakeHttp([_response(page1), _response(page2)])
        out = fetch_source(http, spec, page_size=2)
        self.assertEqual(out.status, "ok")
        self.assertEqual([i.lot_id for i in out.items], ["1", "2", "3", "4"])
        self.assertEqual(out.total_count, 4)
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(http.calls[1][1]["PageIndex"], 1)

    def test_inactive_auth_and_failure_statuses(self):
        spec = SOURCE_BY_TYPE[58]
        out = fetch_source(FakeHttp([_response(None, 204)]), spec)
        self.assertEqual(out.status, "inactive")
        out = fetch_source(FakeHttp([_response({"Title": "Currently no auction running", "Code": 212}, 400)]), spec)
        self.assertEqual(out.status, "inactive")
        out = fetch_source(FakeHttp([_response(None, 401)]), spec)
        self.assertEqual(out.status, "auth_denied")
        out = fetch_source(FakeHttp([_response(None, 503)]), spec)
        self.assertEqual(out.status, "failed")
        out = fetch_source(FakeHttp([_response({"unexpected": True}, 200)]), spec)
        self.assertEqual(out.status, "failed")

    def test_plate_emirate_from_cdn_prefix_or_label(self):
        from ea_tracker.config import plate_emirate

        self.assertEqual(
            plate_emirate(14, "https://cdn.emiratesauction.com/PLATES/fujns/300/H/69909.png"),
            "Fujairah",
        )
        self.assertEqual(plate_emirate(58, "https://cdn.emiratesauction.com/PLATES/dxbns/300/P/4062.png"), "Dubai")
        self.assertEqual(plate_emirate(58, "https://cdn.emiratesauction.com/PLATES/ajmns/300/D/2299.png"), "Ajman")
        self.assertEqual(plate_emirate(14), "Fujairah")
        self.assertEqual(plate_emirate(16), "Ras Al Khaimah")
        self.assertEqual(plate_emirate(18), "Umm Al Quwain")
        self.assertEqual(plate_emirate(23), "Sharjah")
        self.assertEqual(plate_emirate(27), "Ajman")

    def test_normalize_listing_item_populates_plate_emirate(self):
        spec = SOURCE_BY_TYPE[14]
        item = normalize_listing_item(
            {
                "Id": 273525,
                "PlateNumber": 69909,
                "PlateCode": "H",
                "CurrentPriceStr": "7,400",
                "MainImage": "https://cdn.emiratesauction.com/PLATES/fujns/300/H/69909.png",
            },
            spec,
        )
        self.assertEqual(item.emirate, "Fujairah")


if __name__ == "__main__":
    unittest.main()
