"""Offline tests only. The fake transport cannot send network requests."""
import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stdout, ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import trade as t

NOW = 1800000000
FAST = t.markets.Quote(t.FAST, "KXBTC15M-OFFLINE-00", "test", 2, D(".51"), D(".47"), NOW+500, D(0))
POOL = t.markets.Quote(t.POOL, "KXBTCPRICE-40000-OFFLINE", "test", 2, D(".19"), D(".79"),
                       NOW+300000, D(100), 604800, NOW+800000, target=D(250))
CAP = D("5")


class TestTransport:
    def __init__(self):
        self.created = []
        self.canceled = []
        self.lookups = []
        self.orders = {}
        self.failure = None
        self.cash = "50.0000"
        self.positions = []
        self.resting = []
        self.on_read = lambda row: None
        self.cancel_error = False

    def create(self, p):
        self.created.append(p)
        oid = "offline-" + str(len(self.created))
        if self.failure == "reject" and len(self.created) == 2:
            raise t.kalshi_api.Rejected("HTTP 400")
        row = dict(order_id=oid, ticker=p["ticker"], client_order_id=p["client_order_id"],
                   book_side=p["side"], type="limit", yes_price_dollars=p["price"],
                   status="resting", fill_count_fp="0.00", remaining_count_fp=p["count"],
                   initial_count_fp=p["count"], maker_fees_dollars="0", taker_fees_dollars="0",
                   taker_fill_cost_dollars="0", subaccount_number=0,
                   expiration_time=datetime.fromtimestamp(p["expiration_time"],timezone.utc).isoformat())
        self.orders[oid] = row
        if self.failure == "lost":
            raise t.kalshi_api.InvalidResponse("Dropped")
        return dict(order_id=oid, fill_count="0", remaining_count=p["count"])

    def cancel(self, oid, market_ticker):
        self.canceled.append(oid)
        if self.cancel_error and len(self.canceled) == 1:
            raise TimeoutError
        row = self.orders[oid]
        if row["ticker"] != market_ticker:
            raise AssertionError
        row.update(remaining_count_fp="0", status="canceled")

    def get(self, path, **query):
        self.lookups.append((path,query))
        if path == "/portfolio/balance":
            return dict(balance_dollars=self.cash)
        if path == "/portfolio/orders":
            if query.get("status") == "resting":
                return dict(orders=self.resting)
            return dict(orders=list(self.orders.values()))
        if path == "/portfolio/positions":
            return dict(market_positions=self.positions)
        if path.startswith("/portfolio/orders/"):
            row = self.orders[path.split("/")[-1]]
            self.on_read(row)
            return dict(order=row)
        raise AssertionError(path)


class SessionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.output = io.StringIO()
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(patch.object(socket.socket,"connect",side_effect=AssertionError("Offline")))
        stack.enter_context(patch.object(t.time,"time",return_value=NOW))
        stack.enter_context(patch.object(t.time,"sleep",return_value=None))
        self.refresh = stack.enter_context(patch.object(t.markets,"refresh",side_effect=lambda api,q:q))
        self.discover = stack.enter_context(patch.object(t.markets,"discover",
                                      side_effect=lambda api,series:FAST if series==t.FAST else POOL))
        self.report = stack.enter_context(patch.object(t.fills,"report"))
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = stack.enter_context(t.journal(self.folder))
        self.api = TestTransport()
        self.tickets = t.plan([FAST,POOL],CAP)

    def test_dollars(self):
        for text in ["", "-3", "0", "NaN", "inf", "0.001", "1e1", "3.14159", "50.01", "500"]:
            self.assertRaises(t.Halt,t.money,text)
        self.assertEqual(t.money(" 50.00 "), 50)
        self.assertRaises(t.Halt,t.plan,[FAST,POOL],D("1"))
        self.assertRaises(t.Halt,t.plan,[FAST],D("50.01"))
        self.assertRaises(t.Halt,t.plan,[FAST,FAST],CAP)
        self.assertRaises(t.Halt,t.plan,[replace(FAST,yes=D(".501"))],CAP)
        self.assertRaises(t.Halt,t.plan,[replace(FAST,no=D(".48"))],CAP)
        self.assertRaises(t.Halt,t.plan,[replace(FAST,no=D(".49"))],CAP)
        self.assertRaises(t.Halt,t.plan,[POOL],CAP,10081)

    def test_every_cent_under_cap_for_both(self):
        for cents in range(204,5001):
            cap = D(cents)/100
            tickets = t.plan([FAST,POOL],cap)
            self.assertTrue(all(0 < q.reserved <= cap/2 for q in tickets))
            self.assertLessEqual(sum(q.reserved for q in tickets), cap)

    def test_payload_price_expiry_and_side(self):
        first, second = self.tickets
        ask,bid = first.requests(NOW)
        self.assertEqual((ask["side"],ask["price"]), ("ask","0.5300"))
        self.assertEqual((bid["side"],bid["price"]), ("bid","0.5100"))
        self.assertTrue(all(p["post_only"] and p["cancel_order_on_pause"]
                            and p["expiration_time"] == NOW+30 for p in (ask,bid)))
        self.assertEqual(second.requests(NOW)[0]["expiration_time"],NOW+60)
        long = t.plan([POOL],CAP,10080)[0].requests(NOW)
        self.assertEqual(long[0]["expiration_time"],POOL.until-120)

    def test_balance_and_existing_exposure(self):
        f = lambda: t.check_account(self.api,self.tickets,CAP)
        self.assertEqual(f(),D(50))
        self.assertIn(("/portfolio/balance",dict(subaccount=0,exchange_index=2)),self.api.lookups)
        self.api.cash="4.9900"
        self.assertRaises(t.Halt,f)
        self.api.cash="50"
        self.api.resting=[{}]
        self.assertRaises(t.Halt,f)
        self.api.resting=[]
        self.api.positions=[dict(ticker=FAST.ticker,position_fp="-0.01")]
        self.assertRaises(t.Halt,f)

    def test_wrong_confirmation_never_orders(self):
        for answer in ("", "yes", "LIVE 5", "LIVE 50.00"):
            with patch("builtins.input",side_effect=["3","5","20",answer]):
                self.assertRaises(t.Halt,t.run,self.api,self.db)
        self.assertEqual(self.api.created,[])

    def test_market_recheck_skips_changed_quotes(self):
        self.refresh.side_effect = ValueError("changed")
        with patch("builtins.input",side_effect=["3","5","20","LIVE 5.00"]):
            t.run(self.api,self.db)
        self.assertEqual(self.api.created,[])

    def test_both_markets_one_session(self):
        def read(row):
            if len(self.api.created) == 4:
                row.update(status="executed",fill_count_fp=row["initial_count_fp"],remaining_count_fp="0")
        self.api.on_read = read
        with patch("builtins.input",side_effect=["3","5","20","LIVE 5.00"]):
            t.run(self.api,self.db)
        self.assertEqual(len(self.api.created),4)
        self.assertEqual(len({p["client_order_id"] for p in self.api.created}),4)
        self.assertFalse(self.api.canceled)
        self.report.assert_called_once()
        self.assertFalse(t.recover(self.api,self.db))

    def test_one_sided_fill_no_more_markets(self):
        def read(row):
            row.update(status="canceled",remaining_count_fp="0")
            if row["book_side"] == "bid":
                row["fill_count_fp"]="0.21"
        self.api.on_read=read
        t.execute(self.api,self.db,self.tickets,CAP)
        self.assertEqual(len(self.api.created),2)
        self.assertIn("0.21 YES",self.output.getvalue())
        self.assertNotIn(POOL.ticker, self.output.getvalue())

    def test_second_order_rejected_cancel_first(self):
        self.api.failure="reject"
        self.api.cancel_error=True
        self.assertRaises(t.kalshi_api.Rejected,t.execute,self.api,self.db,self.tickets,CAP)
        self.assertEqual(self.api.canceled,["offline-1","offline-1"])
        self.assertEqual(len(self.api.created),2)
        self.assertFalse(t.recover(self.api,self.db))

    def test_ack_lost_recover_and_cancel_by_exact_id(self):
        self.api.failure="lost"
        self.assertRaises(t.kalshi_api.InvalidResponse,t.execute,self.api,self.db,self.tickets,CAP)
        self.assertEqual(len(self.api.created),1)
        self.assertEqual(self.api.canceled,["offline-1"])
        self.assertFalse(t.recover(self.api,self.db))

    def test_ctrl_c_after_both_pairs(self):
        with patch.object(t,"watch",side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt,t.execute,self.api,self.db,self.tickets,CAP)
        self.assertEqual(len(self.api.created),4)
        self.assertEqual(set(self.api.canceled),set(self.api.orders))

    def test_intent_persisted_before_write_restart_no_resubmit(self):
        payload=self.tickets[0].requests(NOW)[0]
        def drop(p):
            raw = self.db.execute("SELECT ticket FROM orders WHERE status='unknown'").fetchone()
            self.assertEqual(json.loads(raw[0]),payload)
            raise TimeoutError
        with patch.object(self.api,"create",side_effect=drop):
            self.assertRaises(TimeoutError,t.Order(payload).submit,self.api,self.db)
        with patch("builtins.input",return_value=""):
            self.assertRaises(t.Halt,t.run,self.api,self.db)
        self.assertFalse(self.api.created)
        self.assertFalse(self.api.canceled)

    def test_wrong_recovery_identity_cannot_cancel(self):
        order=t.Order(self.tickets[0].requests(NOW)[0])
        order.submit(self.api,self.db)
        self.api.orders[order.oid]["client_order_id"]="unrelated"
        with patch("builtins.input",return_value="CANCEL"):
            self.assertRaises(t.Halt,t.run,self.api,self.db)
        self.assertFalse(self.api.canceled)

    def test_fee_change_during_incentive_watch(self):
        ticket = t.plan([POOL], CAP, 3)[0]
        order=t.Order(ticket.requests(NOW)[0])
        order.submit(self.api,self.db)
        self.refresh.side_effect = ValueError("changed")
        with patch.object(t.time, "monotonic", side_effect=[0,61]):
            self.assertRaises(t.Halt, t.watch, self.api, self.db, [order], [ticket])

    def test_lock_excludes_other_processes(self):
        with self.assertRaises(t.Halt):
            with t.journal(self.folder):
                self.fail("Double lock")


if __name__ == "__main__":
    unittest.main()
