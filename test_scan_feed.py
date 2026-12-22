"""Offline tests using immutable public-market fixtures only."""
import json
import unittest
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

import markets
import scan_feed


FAST, POOL = "KXBTC15M", "KXBTCPRICE"
NOW = 1800000000


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.wall, self.mono = NOW, 100
        self.api = object()  # no API methods or credentials
        self.scan = scan_feed.Scanner(self.api)
        self.calls = []
        self.bad = {}
        for key, method in (("time", lambda: self.wall), ("monotonic", lambda: self.mono)):
            p = patch.object(scan_feed.time, key, method)
            p.start()
            self.addCleanup(p.stop)
        for key in ("discover", "sample", "revalidate"):
            p = patch.object(markets, key, getattr(self, key))
            p.start()
            self.addCleanup(p.stop)

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds

    def check(self, api, operation, series):
        self.assertIs(api, self.api)
        self.calls.append((operation, series))
        if (operation, series) in self.bad:
            raise self.bad[operation, series]

    def discover(self, api, series):
        self.check(api, "discover", series)
        finish = self.wall + (160 if series == FAST else 900)
        return markets.Quote(series, series + "-" + str(self.wall), "Example", 2,
                             D(".39"), D(".59"), finish, D(80 if series == POOL else 0),
                             500 if series == POOL else 0, finish + 30, grid=((0, 1, D(".01")),),
                             terms=("original",))

    def revalidate(self, api, prior):
        self.check(api, "revalidate", prior.series)
        return prior

    def sample(self, api, prior):
        self.check(api, "sample", prior.series)
        return markets.Book(D(".40"), D(".58"), D("4.25"), D("6"), D(2000), D(1000), self.mono)

    def test_fresh_views_and_one_sample_per_tick(self):
        q = self.scan.tick()
        self.assertEqual([v.series for v in q], [FAST, POOL])
        self.assertEqual((q[1].terms, q[1].yes, q[1].no), (("original",), D(".4"), D(".58")))
        self.assertEqual(self.scan.issues, {})
        self.assertEqual(self.scan.books[1], dict(series=POOL, ticker=q[1].ticker,
                         label="Example", yes="0.40", no="0.58", yes_size="4.25", no_size="6.00",
                         until=NOW+900, close=NOW+930, pool="80", incentive_reachable=False, period_seconds=500, ts=NOW))
        json.dumps(self.scan.books, allow_nan=False)
        self.calls.clear()
        self.advance(1)
        self.assertEqual(self.scan.tick(), q)
        self.assertEqual(self.calls, [("sample", FAST), ("sample", POOL)])

    def test_rollover_and_recheck_terms(self):
        first = self.scan.tick()
        self.advance(45)
        self.calls.clear()
        later = self.scan.tick()
        self.assertNotEqual(first[0].ticker, later[0].ticker)
        self.assertEqual(first[1], later[1])
        self.assertEqual(self.calls[:2], [("discover", FAST), ("revalidate", POOL)])
        self.advance(45)
        self.bad["revalidate", POOL] = ValueError("private detail")
        self.assertEqual([x.series for x in self.scan.tick()], [FAST])
        self.assertNotIn("private", str(self.scan.issues))

    def test_thin_tick_is_not_retained_or_immediately_rediscovered(self):
        self.scan.tick()
        self.bad["sample", FAST] = markets.NoQuote("test")
        self.assertEqual([q.series for q in self.scan.tick()], [POOL])
        self.assertEqual([b["series"] for b in self.scan.books], [POOL])
        self.assertIn(FAST, self.scan.issues)
        self.bad.clear()
        self.advance(1)
        self.assertEqual(len(self.scan.tick()), 2)
        self.assertEqual(self.calls.count(("discover", FAST)), 1)

    def test_backoff_is_independent_and_errors_sanitized(self):
        self.bad["discover", FAST] = OSError("DO_NOT_PRINT")
        self.bad["sample", POOL] = ValueError("DO_NOT_PRINT")
        self.assertEqual(self.scan.tick(), [])
        self.assertEqual(self.scan.books, [])
        self.assertEqual(set(self.scan.issues), {FAST, POOL})
        self.assertNotIn("DO_NOT_PRINT", json.dumps(self.scan.issues))
        self.bad.clear()
        self.calls.clear()
        self.advance(1)
        self.assertEqual(self.scan.tick(), [])
        self.assertEqual(self.calls, [])
        self.advance(1)
        self.assertEqual(len(self.scan.tick()), 2)

    def test_first_book_goes_stale_when_second_request_stalls(self):
        def stalled(api, q):
            if q.series == POOL:
                self.advance(3)
            return self.sample(api, q)
        with patch.object(markets, "sample", stalled):
            self.assertEqual([q.series for q in self.scan.tick()], [POOL])
        self.assertEqual(set(self.scan.issues), {FAST})
        self.assertEqual(self.scan.books[0]["ts"], NOW+3)

    def test_reject_stale_or_future_sample_and_sleep(self):
        for age in (3, -1):
            def stale(api, q):
                return replace(self.sample(api, q), observed=self.mono-age)
            with patch.object(markets, "sample", stale):
                self.assertEqual(self.scan.tick(), [])
                self.assertEqual(self.scan.books, [])
        self.wall += 60  # simulated macOS sleep
        self.scan.tick()
        self.assertIn(("revalidate", POOL), self.calls)


if __name__ == "__main__":
    unittest.main()
