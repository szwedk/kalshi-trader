"""Offline checks of quote validation. No account, trading client or network."""

import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from markets import Book, NoQuote, discover, incentive_reachable, refresh, revalidate, sample


NOW = 1800000000
WEEK = 7 * 86400
FAST, POOL = "KXBTC15M", "KXBTCPRICE"


def iso(offset):
    return datetime.fromtimestamp(NOW + offset, timezone.utc).isoformat()


class PublicData:
    """Fixture with just the public data endpoints read by markets.py."""

    def __init__(self, series=POOL):
        self.series = series
        self.info = dict(ticker=series, category="Crypto", exchange_index=2,
                         fee_type="quadratic", fee_multiplier=1)
        self.event = dict(event_ticker=series + "-40000", series_ticker=series, exchange_index=2)
        key = self.event["event_ticker"] + "-27JAN10"
        self.market = dict(ticker=key, exchange_index=2, market_type="binary",
                           event_ticker=self.event["event_ticker"], notional_value_dollars="1.00",
                           yes_bid_dollars="0.4000", no_bid_dollars="0.5800",
                           open_time=iso(-10), close_time=iso(2 * WEEK if series == POOL else 800),
                           strike_type="less" if series == POOL else "greater_or_equal",
                           cap_strike=40000, status="active", result="",
                           price_ranges=[dict(start="0.0000", end="1.0000", step="0.0010")])
        self.shard = dict(exchange_index=2, exchange_active=True, trading_active=True)
        self.book = dict(yes_dollars=[["0.2000", "990.00"], ["0.4000", "10.00"]],
                         no_dollars=[["0.5800", "1001.01"]])
        self.program = dict(id="sample", incentive_type="liquidity", paid_out=False,
                            series_ticker=series, event_ticker=self.event["event_ticker"],
                            market_ticker=key, start_date=iso(-500), end_date=iso(WEEK-500),
                            target_size_fp="1000.00", period_reward=1000000)
        self.changes = []
        self.overrides = []

    def get(self, path, **params):
        if path == "/incentive_programs":
            if self.series != POOL or params.get("status") != "active":
                raise AssertionError("Unexpected liquidity query")
            return {"incentive_programs": [self.program]}
        return {
            "/series/" + self.series: {"series": self.info},
            "/exchange/status": dict(exchange_active=True, trading_active=True,
                                     exchange_index_statuses=[self.shard]),
            "/series/fee_changes": {"series_fee_change_arr": self.changes},
            "/events/" + self.event["event_ticker"]: {"event": self.event},
            "/events/fee_changes": {"event_fee_changes": self.overrides},
            "/markets": {"markets": [self.market]},
            "/markets/" + self.market["ticker"]: {"market": self.market},
            "/markets/" + self.market["ticker"] + "/orderbook": {"orderbook_fp": self.book},
        }[path]


class Quotes(unittest.TestCase):
    def setUp(self):
        clock = patch("markets.time.time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.data = PublicData()

    def test_active_program_and_independent_expiration(self):
        q = discover(self.data, POOL)
        self.assertEqual((q.yes, q.no, q.pool, q.target),
                         (Decimal(".40"), Decimal(".58"), 100, 1000))
        self.assertEqual((q.period_seconds, q.until, q.close), (WEEK, NOW + WEEK-500, NOW + 2*WEEK))
        self.assertEqual(refresh(self.data, q), q)

    def test_one_contract_payout_bound(self):
        q = discover(self.data, POOL)
        self.assertFalse(incentive_reachable(q.pool, q.target))
        self.assertFalse(incentive_reachable(Decimal("199.9999"), q.target))
        self.assertTrue(incentive_reachable(Decimal("200"), q.target))
        self.assertFalse(incentive_reachable(Decimal(".99"), Decimal("1")))
        self.assertFalse(incentive_reachable(q.pool, Decimal(0)))
        self.assertFalse(incentive_reachable(Decimal("NaN"), q.target))

    def test_reachable_pool_preferred_despite_later_expiry(self):
        other = dict(self.data.market, ticker=self.data.event["event_ticker"]+"-27FEB28",
                     close_time=iso(3*WEEK))
        program = dict(self.data.program, id="other", market_ticker=other["ticker"],
                       period_reward=2500000)
        get = self.data.get
        def response(path, **params):
            if path == "/markets":
                return {"markets": [self.data.market, other]}
            if path == "/incentive_programs":
                return {"incentive_programs": [self.data.program, program]}
            if path == "/markets/" + other["ticker"] + "/orderbook":
                return {"orderbook_fp": self.data.book}
            return get(path, **params)
        with patch.object(self.data, "get", side_effect=response):
            self.assertEqual(discover(self.data, POOL).ticker, other["ticker"])

    def test_fast_market_without_program(self):
        data = PublicData(FAST)
        q = discover(data, FAST)
        self.assertEqual((q.pool, q.period_seconds, q.until), (0, 0, q.close))
        data.market["close_time"] = iso(149)
        self.assertRaises(ValueError, refresh, data, q)

    def test_price_change_blocks_even_if_otherwise_valid(self):
        q = discover(self.data, POOL)
        self.data.book["no_dollars"][0][0] = "0.5700"
        self.assertRaisesRegex(ValueError, "changed", refresh, self.data, q)
        moved = revalidate(self.data, q)
        self.assertEqual((moved.yes, moved.no), (Decimal(".40"), Decimal(".57")))
        self.assertEqual(refresh(self.data, moved), moved)

    def test_sample_is_one_get_with_top_sizes_and_full_depth(self):
        q = discover(self.data, POOL)
        with patch.object(self.data, "get", wraps=self.data.get) as read, \
                patch("markets.time.monotonic", return_value=123.456):
            book = sample(self.data, q)
            read.assert_called_once_with("/markets/" + q.ticker + "/orderbook")
        self.assertEqual(book, Book(Decimal(".4"), Decimal(".58"), Decimal(10),
                                    Decimal("1001.01"), Decimal(1000), Decimal("1001.01"), 123.456))

    def test_transient_book_conditions(self):
        for levels in ([], [["0.5800", "999.99"]], [["0.6000", "1000.00"]],
                       [["0.5990", "1000.00"]], [["0.0400", "1000.00"]]):
            with self.subTest(levels=levels):
                data = PublicData()
                q = discover(data, POOL)
                data.book["no_dollars"] = levels
                self.assertRaises(NoQuote, sample, data, q)
                self.assertRaises(NoQuote, revalidate, data, q)

    def test_malformed_or_crossed_book_is_a_hard_stop(self):
        for levels in (None, {}, [["0.61", "1000.00"]], [["0.5805", "1000.00"]],
                       [["0.58", "0.00"]], [["0.58", "1"], ["0.58", "999"]],
                       [["0.5800", "1.023"]], [["0.5"]], [[0.58, "1000.00"]]):
            with self.subTest(levels=levels):
                data = PublicData()
                q = discover(data, POOL)
                data.book["no_dollars"] = levels
                with self.assertRaises(ValueError) as err:
                    sample(data, q)
                self.assertNotIsInstance(err.exception, NoQuote)

    def test_revalidation_checks_terms_before_waiting_for_liquidity(self):
        for prop, change in (("market", {"rules_primary": "changed"}),
                             ("program", {"id": "changed"}),
                             ("event", {"fee_type_override": "quadratic_with_maker_fees"}),
                             ("shard", {"trading_active": False})):
            with self.subTest(prop=prop, change=change):
                data = PublicData()
                q = discover(data, POOL)
                data.book["yes_dollars"] = []
                getattr(data, prop).update(change)
                with self.assertRaises(ValueError) as err:
                    revalidate(data, q)
                self.assertNotIsInstance(err.exception, NoQuote)

    def test_periodic_time_guard_and_initial_guard(self):
        for series in (FAST, POOL):
            data = PublicData(series)
            q = discover(data, series)
            with patch("markets.time.time", return_value=q.until - 130):
                self.assertRaises(ValueError, refresh, data, q)
                self.assertEqual(sample(data, q).yes, q.yes)
                self.assertEqual(revalidate(data, q), q)
            with patch("markets.time.time", return_value=q.until - 124):
                self.assertRaises(NoQuote, sample, data, q)
                self.assertRaises(NoQuote, revalidate, data, q)

    def test_client_freshness_error_is_not_a_benign_wait(self):
        q = discover(self.data, POOL)
        with patch.object(self.data, "get", side_effect=RuntimeError("Stale Kalshi order book.")):
            self.assertRaisesRegex(RuntimeError, "Stale", sample, self.data, q)

    def test_two_cent_spread_required_at_discovery_and_recheck(self):
        for series in (FAST, POOL):
            with self.subTest(series=series):
                data = PublicData(series)
                q = discover(data, series)
                self.assertEqual(1 - q.yes - q.no, Decimal(".02"))
                data.book["no_dollars"][0][0] = "0.5900"
                self.assertRaises(NoQuote, sample, data, q)
                self.assertRaises(NoQuote, revalidate, data, q)
                self.assertRaises(ValueError, discover, data, series)

    def test_exact_cent_prices_and_bounds(self):
        data = self.data
        for price in ("0.6000", "0.6100", "0.5790", "0.0400", "NaN"):
            with self.subTest(price=price):
                data.book["no_dollars"][0][0] = price
                self.assertRaises(ValueError, discover, data, POOL)

    def test_safety_checks_repeat_before_execution(self):
        for part, change in (
            ("market", {"status": "closed"}), ("market", {"close_time": iso(149)}),
            ("market", {"price_ranges": [dict(start="0", end="1", step="0.05")]}),
            ("program", {"end_date": iso(149)}), ("program", {"paid_out": True}),
            ("program", {"id": "another"}), ("program", {"target_size_fp": "1000.01"}),
            ("shard", {"trading_active": False}), ("info", {"fee_multiplier": 2}),
            ("event", {"fee_type_override": "quadratic_with_maker_fees", "fee_multiplier_override": 1}),
        ):
            with self.subTest(part=part, change=change):
                data = PublicData()
                q = discover(data, POOL)
                getattr(data, part).update(change)
                self.assertRaises(ValueError, refresh, data, q)

    def test_scheduled_fees_and_buffer(self):
        data = self.data
        data.changes.append(dict(series_ticker=POOL, fee_type="quadratic", fee_multiplier=2,
                                 scheduled_ts=iso(WEEK+150)))
        self.assertRaises(ValueError, discover, data, POOL)
        data.changes[0]["scheduled_ts"] = iso(WEEK+151)
        q = discover(data, POOL)
        data.overrides.append(dict(series_ticker=POOL, event_ticker=data.event["event_ticker"],
                                   fee_type_override="quadratic_with_maker_fees",
                                   fee_multiplier_override=1, scheduled_ts=iso(WEEK-200)))
        self.assertRaises(ValueError, refresh, data, q)
        data.overrides[0].update(fee_type_override=None, fee_multiplier_override=None)
        self.assertEqual(refresh(data, q), q)


if __name__ == "__main__":
    unittest.main()
