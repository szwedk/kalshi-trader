"""Offline fill verification using fixtures and a mock GET endpoint only."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parent))
import fills


def order(side, qty="2.00", fee="0.0001"):
    payload = dict(side=side, ticker="TEST", price="0.6000" if side == "ask" else "0.5500",
                   count="2.00", post_only=True, subaccount=0)
    return SimpleNamespace(payload=payload, ticker="TEST", oid=side, terminal=True,
                           status="executed" if D(qty) == 2 else "canceled",
                           filled=D(qty), fees=D(fee))


def fill(side="bid", **changes):
    row = dict(fill_id=side, order_id=side, ticker="TEST", is_taker=False,
               subaccount_number=0, count_fp="2.00", book_side=side, fee_cost="0.0001",
               outcome_side="yes" if side == "bid" else "no",
               yes_price_dollars="0.5500" if side == "bid" else "0.6000",
               no_price_dollars="0.4500" if side == "bid" else "0.4000")
    return {**row, **changes}


def page(*rows, cursor=""):
    return {"fills": list(rows), "cursor": cursor}


class FillTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec_set=["get"])
        self.text = io.StringIO()

    def check(self, orders, pages):
        self.api.get.side_effect = pages
        with redirect_stdout(self.text):
            fills.report(self.api, orders)
        return self.text.getvalue()

    def test_pair_with_fractional_pages_and_net_fee(self):
        output = self.check([order("bid"), order("ask")], [
            page(fill(count_fp="0.25"), cursor="next"),
            page(fill(count_fp="1.75", fill_id="second", fee_cost="0")),
            page(fill("ask")),
        ])
        self.assertIn("net after fees USD +0.099800", output)
        self.assertIn("Incentives", output)
        self.assertEqual(self.api.get.call_args_list, [
            call("/portfolio/fills", order_id="bid", subaccount=0, limit=1000),
            call("/portfolio/fills", order_id="bid", subaccount=0, limit=1000, cursor="next"),
            call("/portfolio/fills", order_id="ask", subaccount=0, limit=1000),
        ])

    def test_non_offset_exposure(self):
        output = self.check([order("bid"), order("ask", "0.50")],
                            [page(fill()), page(fill("ask", count_fp="0.50"))])
        self.assertIn("1.50 YES", output)
        self.assertIn("if YES +0.699800, if NO -0.800200", output)
        self.assertNotIn("Matched payout", output)

    def test_zero_fills(self):
        output = self.check([order("bid", "0", "0")], [page()])
        self.assertIn("No fills.", output)
        self.assertNotIn("payout", output)

    def test_bad_later_fill_suppresses_entire_result(self):
        for bad in (dict(order_id="other"), dict(ticker="other"), dict(market_ticker="other"),
                    dict(subaccount_number=1), dict(is_taker=True), dict(fee_cost="-0.01"),
                    dict(fee_cost="0.0002"), dict(fill_id="bid"), dict(outcome_side="yes"),
                    dict(count_fp="0.10"), dict(count_fp="2.10"), dict(count_fp="NaN"),
                    dict(yes_price_dollars="0.61", no_price_dollars="0.39"),
                    dict(no_price_dollars="0.45"), dict(book_side="bid")):
            with self.subTest(bad=bad), self.assertRaises(fills.AuditError):
                self.check([order("bid"), order("ask")], [page(fill()), page(fill("ask", **bad))])
        self.assertEqual(self.text.getvalue(), "")

    def test_pages_and_duplicates(self):
        for pages in ([page()], [{"fills": [fill()]}], [page(fill(), fill())],
                      [page(cursor="again"), page(cursor="again")]):
            with self.assertRaises(fills.AuditError):
                self.check([order("bid")], pages)
        with self.assertRaises(fills.AuditError):
            self.check([order("bid"), order("bid")], [page(fill())])
        self.assertEqual(self.text.getvalue(), "")

    def test_unresolved_order(self):
        pending = order("bid")
        pending.terminal = False
        with self.assertRaises(fills.AuditError):
            self.check([pending], [])
        self.api.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
