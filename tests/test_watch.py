import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ea_tracker.config import Settings
from ea_tracker.models import ListingItem
from ea_tracker.net import HttpResponse
from ea_tracker.store import Store
from ea_tracker.watch import run_watch


def _json_response(payload, status=200):
    return HttpResponse(
        status=status,
        url="https://example.test",
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode("utf-8") if payload is not None else b"",
    )


class FakeClock:
    def __init__(self, start):
        self.now_dt = start

    def now(self):
        return self.now_dt

    def sleep(self, seconds):
        self.now_dt += timedelta(seconds=seconds)


class SequenceHttp:
    """Returns queued listing responses per auction type and records every call."""

    def __init__(self, sequences):
        self.sequences = {k: list(v) for k, v in sequences.items()}
        self.calls = []

    def post_json(self, url, payload, **kwargs):
        type_id = None
        for key in ("VehicleFilterRequest", "PropertyFilterRequest", "SurplusFilterRequest", "PlateFilterRequest"):
            if key in payload:
                type_id = payload[key].get("AuctionTypeId")
                break
        self.calls.append((url, type_id, payload))
        queue = self.sequences.get(type_id) or self.sequences.get("default")
        return queue.pop(0) if len(queue) > 1 else queue[0]


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name))
        self.store = Store(self.settings.db_path)
        self.store.init_schema()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _vehicle(self, lot="900", price=100, bids=1, ends_at="2026-12-29T14:00:00Z"):
        return ListingItem(
            auction_type_id=4,
            lot_id=lot,
            family="vehicles",
            url=f"https://www.emiratesauction.com/auctions/vehicles/{lot}/4",
            title=f"Vehicle {lot}",
            current_price=price,
            price_str=f"{price:,}",
            bids=bids,
            ends_at=ends_at,
        )

    def _seed(self, item, now_iso="2026-12-29T13:55:00Z"):
        with self.store.conn:
            self.store.upsert_listing(item, now_iso)

    def test_nothing_ending_soon_does_nothing(self):
        self._seed(self._vehicle(ends_at="2026-12-30T14:00:00Z"), "2026-12-29T12:00:00Z")
        clock = FakeClock(datetime(2026, 12, 29, 13, 45, tzinfo=timezone.utc))
        http = SequenceHttp({4: [_json_response({"Data": [], "TotalCount": 0})]})
        result = run_watch(self.settings, http=http, now_fn=clock.now, sleep_fn=clock.sleep)
        self.assertFalse(result.watched)
        self.assertFalse(result.changed)
        self.assertEqual(result.polls, 0)
        self.assertEqual(http.calls, [])
        self.assertEqual(result.stop_reason, "nothing ending soon")
        status = json.loads((self.settings.data_dir / "watch.json").read_text(encoding="utf-8"))
        self.assertFalse(status["changed"])

    def test_captures_last_second_bid_extension_and_final_price(self):
        self._seed(self._vehicle(price=100, bids=1))
        with self.store.conn:
            self.store.conn.execute("DELETE FROM observations")  # focus on watch events
        clock = FakeClock(datetime(2026, 12, 29, 13, 59, 0, tzinfo=timezone.utc))

        def listing(price, bids, local_time="2026-12-29T18:00:00"):
            # API timestamps are Dubai local time (UTC+4); 18:00 = 14:00 UTC.
            return {
                "Data": [
                    {
                        "Id": 900,
                        "Title": "Vehicle 900",
                        "CurrentPriceStr": f"{price:,}",
                        "Bids": bids,
                        "EndDate": local_time,
                        "SharingLink": "https://www.emiratesauction.com/auctions/vehicles/900/4",
                    }
                ],
                "TotalCount": 1,
            }

        http = SequenceHttp(
            {
                4: [
                    _json_response(listing(100, 1)),
                    _json_response(listing(110, 2, "2026-12-29T18:00:20")),
                    _json_response(listing(120, 3, "2026-12-29T18:00:20")),
                    _json_response({"Data": [], "TotalCount": 0}),
                ]
            }
        )
        result = run_watch(self.settings, http=http, now_fn=clock.now, sleep_fn=clock.sleep, interval_seconds=30)
        self.assertTrue(result.watched)
        self.assertTrue(result.changed)
        self.assertEqual(result.watched_types, [4])
        self.assertEqual(result.polls, 4)
        self.assertEqual(result.extensions, 1)
        self.assertEqual(result.ended, 1)
        self.assertEqual(result.removed, 0)
        self.assertEqual(result.observations_added, 3)
        self.assertEqual(result.stop_reason, "all watched closings finished")
        self.assertEqual(clock.now_dt, datetime(2026, 12, 29, 14, 0, 30, tzinfo=timezone.utc))

        row = self.store.conn.execute("SELECT * FROM items WHERE lot_id = '900'").fetchone()
        self.assertEqual(row["status"], "ended")
        self.assertEqual(row["current_price"], 120)
        self.assertEqual(row["bids"], 3)
        self.assertEqual(row["final_price"], 120)
        self.assertEqual(row["final_bids"], 3)
        self.assertEqual(row["ended_at"], "2026-12-29T14:00:30Z")
        events = [
            (r["event"], r["price"], r["bids"], r["end_at"])
            for r in self.store.conn.execute("SELECT * FROM observations ORDER BY id")
        ]
        self.assertEqual(
            events,
            [
                ("extended", 110, 2, "2026-12-29T14:00:20Z"),
                ("listing", 120, 3, "2026-12-29T14:00:20Z"),
                ("ended", 120, 3, "2026-12-29T14:00:20Z"),
            ],
        )
        status = json.loads((self.settings.data_dir / "watch.json").read_text(encoding="utf-8"))
        self.assertTrue(status["changed"])
        self.assertEqual(status["extensions"], 1)

    def test_inactive_listing_before_end_does_not_finalize(self):
        self._seed(self._vehicle(ends_at="2026-12-29T14:00:00Z"))
        clock = FakeClock(datetime(2026, 12, 29, 13, 50, 0, tzinfo=timezone.utc))
        http = SequenceHttp({4: [_json_response(None, 204)]})
        result = run_watch(
            self.settings, http=http, now_fn=clock.now, sleep_fn=clock.sleep, max_polls=1
        )
        self.assertTrue(result.watched)
        self.assertTrue(result.errors)
        self.assertIn("before expected end", result.errors[0])
        self.assertEqual(result.ended, 0)
        row = self.store.conn.execute("SELECT status FROM items WHERE lot_id = '900'").fetchone()
        self.assertEqual(row["status"], "active")

    def test_failed_source_is_reported_and_capped(self):
        self._seed(self._vehicle(ends_at="2026-12-29T14:00:00Z"))
        clock = FakeClock(datetime(2026, 12, 29, 13, 55, 0, tzinfo=timezone.utc))
        http = SequenceHttp({4: [_json_response(None, 503)]})
        result = run_watch(
            self.settings, http=http, now_fn=clock.now, sleep_fn=clock.sleep, max_polls=2, interval_seconds=30
        )
        self.assertEqual(result.polls, 2)
        self.assertEqual(result.stop_reason, "max_polls reached")
        self.assertEqual(len(result.errors), 2)
        self.assertEqual(result.ended, 0)
        row = self.store.conn.execute("SELECT status FROM items WHERE lot_id = '900'").fetchone()
        self.assertEqual(row["status"], "active")


if __name__ == "__main__":
    unittest.main()
