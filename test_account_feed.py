"""Offline projection and validation tests, using only a mock GET method."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import Mock


spec = importlib.util.spec_from_file_location("account_feed", Path(__file__).with_name("account_feed.py"))
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


class AccountFeedTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec_set=["get"])
        self.feed = feed.AccountFeed(self.api)
        self.balance = {
            "balance_dollars": "10.1234", "portfolio_value_dollars": "11.4567",
            "updated_ts": 1797895800, "balance_breakdown": [{"balance": "private"}],
        }
        self.order = {
            "order_id": "private", "user_id": "private", "client_order_id": "private",
            "ticker": "KXBTC15M-26DEC211845-45", "status": "resting", "outcome_side": "no",
            "book_side": "ask", "yes_price_dollars": "0.7500", "no_price_dollars": "0.2500",
            "remaining_count_fp": "2.75", "initial_count_fp": "3.00", "subaccount_number": 0,
            "expiration_time": "2026-12-21T23:45:00Z",
        }
        self.position = {
            "ticker": "KXBTCPRICE-25000-26DEC27", "position_fp": "-1.50",
            "realized_pnl_dollars": "-0.011000", "fees_paid_dollars": "0.000121",
        }
        self.fill = {
            "fill_id": "private", "trade_id": "private", "ticker": "KXOTHER-AB.C",
            "count_fp": "0.05", "is_taker": False, "fee_cost": "0.002500",
            "book_side": "bid", "outcome_side": "yes", "yes_price_dollars": "0.3300",
            "no_price_dollars": "0.6700", "created_time": "2026-12-21T20:18:34.9172Z",
        }
        self.responses = {
            "/portfolio/balance": self.balance,
            "/portfolio/orders": {"orders": [self.order], "cursor": ""},
            "/portfolio/positions": {"market_positions": [self.position], "event_positions": []},
            "/portfolio/fills": {"fills": [self.fill], "cursor": ""},
        }
        self.api.get.side_effect = lambda path, **kw: self.responses[path]

    def test_endpoint_scope_and_exact_visible_fields(self):
        actual = self.feed.fetch()
        self.assertEqual(actual, {
            "cash": "10.1234", "portfolio": "11.4567", "updated": 1797895800,
            "orders": [{"ticker": self.order["ticker"], "status": "resting", "side": "NO",
                        "price": "0.2500", "count": "2.75", "expires": self.order["expiration_time"]}],
            "positions": [{"ticker": self.position["ticker"], "count": "-1.50",
                           "fees": "0.000121", "realized": "-0.011000"}],
            "fills": [{"ticker": "KXOTHER-AB.C", "side": "YES", "price": "0.3300",
                       "count": "0.05", "fee": "0.002500", "maker": True, "time": self.fill["created_time"]}],
            "truncated": False,
        })
        self.assertNotIn("private", json.dumps(actual, allow_nan=False))
        self.assertEqual(self.api.get.call_count, 4)
        for request in self.api.get.call_args_list:
            self.assertEqual(request.kwargs["subaccount"], 0)
            self.assertNotIn("ticker", request.kwargs)
            self.assertNotIn("exchange_index", request.kwargs)
        self.assertEqual(self.api.get.call_args_list[1].kwargs["status"], "resting")
        self.assertEqual(self.api.get.call_args_list[2].kwargs["count_filter"], "position")
        self.assertEqual(self.api.get.call_args_list[3].kwargs["limit"], 20)

    def test_unavailable_amounts_and_optional_timestamps_stay_null(self):
        self.responses["/portfolio/balance"] = {"balance": 321, "portfolio_value": 654}
        self.position.pop("realized_pnl_dollars")
        self.position.pop("fees_paid_dollars")
        self.order.pop("expiration_time")
        self.fill.pop("created_time")
        self.fill["is_taker"] = True
        result = self.feed.fetch()
        for name in ("cash", "portfolio", "updated"):
            self.assertIsNone(result[name])
        self.assertIsNone(result["orders"][0]["expires"])
        self.assertIsNone(result["positions"][0]["fees"])
        self.assertIsNone(result["positions"][0]["realized"])
        self.assertIsNone(result["fills"][0]["time"])
        self.assertFalse(result["fills"][0]["maker"])

    def test_empty_and_zero_positions(self):
        self.position["position_fp"] = "0.00"
        self.responses["/portfolio/orders"]["orders"] = []
        self.responses["/portfolio/fills"]["fills"] = []
        result = self.feed.fetch()
        for name in ("orders", "positions", "fills"):
            self.assertEqual(result[name], [])
        self.assertFalse(result["truncated"])

    def test_bounded_truncation_and_private_cursor(self):
        for path in ("/portfolio/orders", "/portfolio/positions", "/portfolio/fills"):
            self.responses[path]["cursor"] = "private"
            result = self.feed.fetch()
            self.assertTrue(result["truncated"])
            self.assertNotIn("private", json.dumps(result))
            self.responses[path]["cursor"] = ""
        self.responses["/portfolio/fills"]["fills"] = [self.fill] * 21
        result = self.feed.fetch()
        self.assertEqual(len(result["fills"]), 20)
        self.assertTrue(result["truncated"])

    def test_invalid_data_rejected_without_disclosure(self):
        for row, key, bad in (
                (self.balance, "updated_ts", True), (self.balance, "balance_dollars", "NaN"),
                (self.order, "status", "executed"), (self.order, "outcome_side", "yes"),
                (self.order, "remaining_count_fp", "0"), (self.order, "ticker", "<private>"),
                (self.order, "expiration_time", "2026-02-29T10:00:00Z"),
                (self.position, "position_fp", "0.005"), (self.position, "fees_paid_dollars", "-3"),
                (self.fill, "fee_cost", None), (self.fill, "is_taker", 1),
                (self.fill, "count_fp", -5), (self.fill, "yes_price_dollars", "1.5")):
            previous = row[key]
            with self.subTest(key=key), self.assertRaises(feed.FeedError) as failure:
                row[key] = bad
                self.feed.fetch()
            self.assertNotIn("private", str(failure.exception))
            row[key] = previous

    def test_reject_unexpected_subaccounts(self):
        for row in (self.balance, self.order, self.position, self.fill):
            with self.assertRaises(feed.FeedError):
                row["subaccount_number"] = 1
                self.feed.fetch()
            row.pop("subaccount_number")

    def test_failed_request_cannot_reuse_previous_success(self):
        self.feed.fetch()
        self.api.get.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.feed.fetch()


if __name__ == "__main__":
    unittest.main()
