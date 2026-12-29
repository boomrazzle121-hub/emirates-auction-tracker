import unittest

from ea_tracker.normalize import (
    absolute_url,
    clean_text,
    fallback_detail_url,
    full_size_image_url,
    parse_float,
    parse_int,
    parse_iso_utc,
    plate_image_url,
    safe_filename,
    strip_html,
)


class NormalizeTests(unittest.TestCase):
    def test_absolute_url_strips_control_characters(self):
        self.assertEqual(
            absolute_url("/media/abc/doc.pdf/23449_Rent_report_Arabic\t.pdf"),
            "https://www.emiratesauction.com/media/abc/doc.pdf/23449_Rent_report_Arabic.pdf",
        )

    def test_parse_int(self):
        self.assertEqual(parse_int("67,700"), 67700)
        self.assertEqual(parse_int("101,912,036 AED"), 101912036)
        self.assertEqual(parse_int(0), 0)
        self.assertIsNone(parse_int("N/A"))
        self.assertIsNone(parse_int(None))
        self.assertEqual(parse_int("184,485 Km"), 184485)

    def test_parse_float(self):
        self.assertEqual(parse_float("39,200.00 ft²"), 39200.0)
        self.assertEqual(parse_float("39200"), 39200.0)
        self.assertIsNone(parse_float(" "))

    def test_site_local_time_to_utc(self):
        # 05 Jan 18:00 in Dubai (+04:00) is 14:00 UTC.
        self.assertEqual(parse_iso_utc("2027-01-05T18:00:00"), "2027-01-05T14:00:00Z")
        self.assertEqual(parse_iso_utc("2027-01-05T18:00:00+04:00"), "2027-01-05T14:00:00Z")
        self.assertEqual(parse_iso_utc(1799080200), "2027-01-04T16:30:00Z")
        self.assertEqual(parse_iso_utc("1799080200000"), "2027-01-04T16:30:00Z")
        self.assertIsNone(parse_iso_utc("not a date"))

    def test_html_cleaning(self):
        raw = "<div class='x'>Hello &amp; welcome</div><p>Second<br/>line</p>"
        self.assertEqual(strip_html(raw), "Hello & welcome\nSecond\nline")
        self.assertEqual(clean_text("<p>A</p><p>|</p><p>B</p>"), "A\nB")

    def test_image_urls_and_filenames(self):
        u = "https://cdn.emiratesauction.com/media/abc/t_,w_[w],h_[h]/images.jpg"
        self.assertEqual(
            full_size_image_url(u, 1280, 960),
            "https://cdn.emiratesauction.com/media/abc/t_,w_1280,h_960/images.jpg",
        )
        self.assertEqual(
            full_size_image_url("https://x/y/t_,w_300,h_200,wm_0/images.jpg", 1280, 960),
            "https://x/y/t_,w_1280,h_960,wm_0/images.jpg",
        )
        self.assertEqual(safe_filename("../../evil name?.pdf", "fallback.pdf"), "evil_name_.pdf")
        self.assertEqual(safe_filename("", "fallback.pdf"), "fallback.pdf")

    def test_plate_image_url(self):
        raw = {"cdnSuffixShortPlate": "ajmns", "PlateCode": "D", "PlateNumber": 2299}
        self.assertEqual(
            plate_image_url(raw),
            "https://cdn.emiratesauction.com/PLATES/ajmns/300/D/2299.png",
        )

    def test_fallback_detail_urls(self):
        self.assertEqual(
            fallback_detail_url(58, "677764", "plates_online"),
            "https://www.emiratesauction.com/auctions/plates/online/677764/58",
        )
        self.assertTrue(fallback_detail_url(9, "23467").endswith("/auctions/properties/23467/9"))


if __name__ == "__main__":
    unittest.main()
