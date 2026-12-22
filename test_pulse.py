"""Deterministic, offline tests of the public-book review loop."""

import json
import sys
import unittest
from concurrent.futures import Future
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parent))

import pulse


NOW = 1_800_000_000
FAST = pulse.markets.Quote("KXBTC15M", "KXBTC15M-26DEC211845-45", "private label",
                          2, D(".51"), D(".47"), NOW + 600, D(0))
POOL = replace(FAST, series="KXBTCPRICE", ticker="KXBTCPRICE-25000-26DEC27",
               pool=D(100), program_id="private program")


class Clock:
    """No sleeps or machine-clock dependence."""

    elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def time(self):
        return NOW + self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds

    def strftime(self, *_):
        return "00:00:00"


def completed(fn, *args):
    future = Future()
    try:
        future.set_result(fn(*args))
    except Exception as exc:
        future.set_exception(exc)
    return future


class PulseTests(unittest.TestCase):
    def replace_attr(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        self.clock = Clock()
        self.replace_attr(pulse, "time", new=self.clock)
        self.replace_attr(pulse, "print", create=True)
        self.pool = self.replace_attr(pulse, "ThreadPoolExecutor").return_value
        self.pool.submit.side_effect = completed
        self.api = Mock(spec_set=[])
        self.judge = Mock(spec_set=["decide", "input_tokens", "output_tokens"])
        self.judge.decide.return_value = "STABLE"
        self.judge.input_tokens = self.judge.output_tokens = 0
        self.sample = self.replace_attr(pulse.markets, "sample", side_effect=self.sample_book)
        self.stop = Event()
        self.notes, self.events = [], []
        self.loop = pulse.Pulse(self.judge, 4, self.notes.append, self.events.append, self.stop)
        self.addCleanup(self.loop.close)

    def sample_book(self, api, quote):
        self.assertIs(api, self.api)
        return pulse.markets.Book(quote.yes, quote.no, D("9.75"), D("11.50"),
                                  D("1200.88"), D("1532.46"), self.clock.elapsed)

    def tick(self, t, active=False):
        self.clock.elapsed = t
        return self.loop.tick(self.api, [FAST], active)

    def test_static_public_snapshot_matches_classifier_allowlist(self):
        latest = self.sample_book(self.api, POOL)
        obs = [replace(latest, yes=D(".52"), no=D(".46")), replace(latest, yes=D(".49")), latest]
        data = pulse.snapshot(POOL, obs)
        self.assertEqual(data, {
            "ticker": POOL.ticker, "mode": "incentive", "seconds_left": 600, "samples": 3,
            "yes_cents": 51, "no_cents": 47, "yes_top": 9, "no_top": 11,
            "yes_depth": 1200, "no_depth": 1532, "change_5s_cents": -1, "range_5s_cents": 3,
        })
        self.assertEqual(json.loads(pulse.gpt_api._snapshot(data)), data)

    def test_screen_waits_for_three_samples_and_stable_review(self):
        quotes = self.loop.screen(self.api, [FAST])
        self.assertEqual(quotes, [FAST])
        self.assertGreaterEqual(self.clock.elapsed, 3)
        self.judge.decide.assert_called_once()
        data = self.judge.decide.call_args.args[0]
        self.assertEqual(data["samples"], 3)
        self.assertEqual(data["mode"], "15m")
        self.assertEqual(json.loads(pulse.gpt_api._snapshot(data)), data)
        self.assertNotIn("private", str(self.notes))
        self.assertEqual(self.api.mock_calls, [])

    def test_two_markets_each_get_their_own_review(self):
        quotes = self.loop.screen(self.api, [FAST, POOL])
        self.assertEqual(quotes, [FAST, POOL])
        self.assertEqual([c.args[0]["ticker"] for c in self.judge.decide.call_args_list],
                         [FAST.ticker, POOL.ticker])
        self.assertEqual(self.loop.submitted, 2)

    def test_unsafe_result_fails_active_review(self):
        self.loop.start_watch()
        self.judge.decide.return_value = "UNSTABLE"
        for t in range(3):
            self.tick(t, active=True)
        with self.assertRaises(pulse.StopWatch):
            self.tick(3, active=True)

    def test_no_approval_on_unclear_or_unsupported_labels(self):
        self.judge.decide.side_effect = ["UNCLEAR", "UNEXPECTED"]
        for t in range(8):
            self.assertEqual(self.tick(t), [])
        with self.assertRaises(pulse.StopWatch):
            self.tick(8)

    def test_stable_result_discarded_when_best_price_changes(self):
        for t in range(3):
            self.tick(t)
        self.sample.side_effect = None
        self.sample.return_value = replace(self.sample_book(self.api, FAST), yes=D(".49"), observed=3)
        self.assertEqual(self.tick(3), [])
        self.assertNotIn(FAST.ticker, self.loop.reviews)
        self.loop.start_watch()
        with self.assertRaises(pulse.StopWatch):
            self.tick(4, active=True)

    def test_no_quote_or_stale_market_data_stops_an_active_session(self):
        self.loop.start_watch()
        self.sample.side_effect = pulse.markets.NoQuote()
        with self.assertRaises(pulse.StopWatch):
            self.tick(0, active=True)
        self.sample.side_effect = None
        self.sample.return_value = self.sample_book(self.api, FAST)
        with self.assertRaises(pulse.StopWatch):
            self.tick(3, active=True)
        self.judge.decide.assert_not_called()

    def test_slow_review_halts_and_never_submits_a_second_in_flight(self):
        self.pool.submit.side_effect = None
        self.pool.submit.return_value = Future()
        for t in range(8):
            self.assertEqual(self.tick(t), [])
        with self.assertRaises(pulse.StopWatch):
            self.tick(9)
        self.assertEqual(self.pool.submit.call_count, 1)
        with self.assertRaises(pulse.StopWatch):
            self.loop.start_watch()

    def test_missing_recent_review_halts(self):
        self.loop.start_watch()
        with self.assertRaises(pulse.StopWatch):
            self.tick(17, active=True)
        self.judge.decide.assert_not_called()

    def test_cadence_history_and_cap(self):
        self.loop.start_watch()
        times = []
        self.judge.decide.side_effect = lambda data: times.append(self.clock.elapsed) or "STABLE"
        for t in range(22):
            self.tick(t, active=True)
        self.assertEqual(times, [2, 7, 12, 17])
        self.assertEqual([c.args[0]["samples"] for c in self.judge.decide.call_args_list],
                         [3, 6, 6, 6])
        with self.assertRaisesRegex(pulse.StopWatch, "limit"):
            self.tick(22, active=True)
        self.assertEqual(self.loop.submitted, 4)
        self.assertEqual(len(times), 4)

    def test_screen_reserves_review_budget_for_monitoring(self):
        self.loop.submitted = 3
        with self.assertRaisesRegex(pulse.StopWatch, "calls left"):
            self.loop.screen(self.api, [FAST])
        self.assertEqual(self.loop.submitted, self.loop.limit)

    def test_stop_or_python_only_skips_external_review(self):
        self.stop.set()
        with self.assertRaises(pulse.StopWatch):
            self.tick(0)
        self.sample.assert_not_called()
        with patch("builtins.input", return_value="p"), patch.object(pulse.gpt_api, "from_terminal") as ask:
            self.assertIsNone(pulse.configure())
            ask.assert_not_called()

    def test_invalid_cap_rejected_before_worker_start(self):
        for limit in (0, 3, 601, "4", 5.5, True):
            with self.subTest(limit=limit), self.assertRaises(pulse.StopWatch):
                pulse.Pulse(self.judge, limit)


if __name__ == "__main__":
    unittest.main()
