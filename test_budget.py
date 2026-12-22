"""Local accounting fixtures on temporary SQLite journals. No exchange calls."""
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import budget
import continuous
import trade


REF = "abc012df" * 8
NOW = 1_800_000_000
BTC = trade.Ticket(trade.markets.Quote(trade.FAST, "KXBTC15M-OFFLINE-00",
                   "Example", 2, D(".53"), D(".45"), NOW+700, D(0)), 1, 30)
POOL = trade.Ticket(trade.markets.Quote(trade.POOL, "KXBTCPRICE-50000-OFFLINE",
                    "Example", 2, D(".29"), D(".67"), NOW+86400, D(20), target=D(100)), 1, 60)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.open()

    def open(self):
        self.lock = trade.journal(self.folder)
        self.db = self.lock.__enter__()
        self.addCleanup(self.close)
        self.b = budget.Budget(self.db)

    def close(self):
        if self.lock:
            self.lock.__exit__(None, None, None)
            self.lock = None

    def start(self, cap="5", recycle=False, mode="both"):
        self.b.start(D(cap), mode, True, REF, recycle)

    def record(self, ticket, side, count="0", fees="0", status="canceled", **overrides):
        p = next(p for p in ticket.requests(NOW) if p["side"] == side)
        p.update(overrides)
        oid = "" if status == "rejected" else "oid-" + p["client_order_id"]
        order = trade.Order(p, oid, status, D(count), D(fees))
        self.db.execute("INSERT INTO orders(cid,ticket,status,created) VALUES(?,?,?,?)",
                        (order.cid,json.dumps(p),"unknown",NOW))
        order.save(self.db)
        return order

    def test_uninitialized_and_manual_start(self):
        self.assertIsNone(self.b.state())
        self.assertRaises(trade.Halt, self.b.reserve, (BTC,))
        self.assertRaises(trade.Halt, self.b.finish, [])
        self.start()
        s = self.b.state()
        self.assertEqual(json.loads(json.dumps(s)), dict(active=True, mode="both", cap="5.00",
            used="0.00", reserved="0.00", remaining="5.00", recycle=False, resume=True, downside="0.00",
            totals=dict(gross="0.00",fees="0.00",spread="0.00",unmatched="0.00"),
            account=REF, cycles=0, started=s["started"], reason=""))
        self.assertGreater(s["started"], 0)
        self.assertRaises(trade.Halt, self.start)
        self.b.stop("manual")
        self.assertFalse(self.b.state()["active"])
        self.assertFalse(self.b.state()["resume"])
        self.assertRaises(trade.Halt, self.b.reserve, (BTC,))
        self.b.start(D("50.00"), "pool", False, REF.upper())
        self.assertEqual(self.b.state()["cap"], "50.00")
        self.assertFalse(self.b.state()["resume"])

    def test_invalid_authorizations(self):
        for cap in [D("0"), D("50.01"), D("NaN"), D("-2"), D("1.001"), D("Infinity"), 10, True]:
            self.assertRaises(trade.Halt, self.b.start, cap,"both",True,REF)
        for args in [("bad",True,REF),("pool",1,REF),("fast",False,""),("fast",True,"g"*64),
                     ("fast",True,REF,1)]:
            self.assertRaises(trade.Halt, self.b.start,D("1"),*args)
        self.assertIsNone(self.b.state())

    def test_wrong_or_oversize_ticket(self):
        self.start("2", mode="fast")
        for item in [(),[BTC],(POOL,), (BTC,BTC), (replace(BTC,count=2),),
                     (replace(BTC,count=True),), (replace(BTC,duration=-1),),
                     (replace(BTC,quote=replace(BTC.quote,yes=D(".521"))),),
                     (replace(BTC,quote=replace(BTC.quote,no=D(".48"))),)]:
            self.assertRaises(trade.Halt,self.b.reserve,item)
        self.assertEqual(self.b.state()["reserved"], "0.00")

    def test_unreachable_incentive_rejected_at_reservation(self):
        self.start()
        unpaid = replace(POOL, quote=replace(POOL.quote, target=D(1000)))
        self.assertRaisesRegex(trade.Halt, "incentive minimum", self.b.reserve, (unpaid,))
        self.assertEqual(self.b.state()["reserved"], "0.00")

    def test_one_cent_blocked_at_every_entry_point(self):
        self.start()
        for ticket in (BTC, POOL):
            with self.subTest(series=ticket.quote.series), patch("time.time", return_value=NOW):
                q = replace(ticket.quote, no=D(".99") - ticket.quote.yes)
                thin = replace(ticket, quote=q)
                self.assertRaises(trade.Halt, trade.plan, [q], D(5))
                self.assertRaises(trade.Halt, thin.requests, NOW)
                self.assertIsNone(continuous.pick([q], "both", None, set(), D(5)))
                self.assertEqual(continuous.pick([ticket.quote], "both", None, set(), D(5)), ticket)
                self.assertRaises(trade.Halt, self.b.reserve, (thin,))
                self.assertEqual(self.b.state()["reserved"], "0.00")

    def test_old_one_cent_totals_and_pending_batch_stay_readable(self):
        self.start()
        batch = [dict(ticker=BTC.quote.ticker, series=trade.FAST, yes_cents=53,
                      no_cents=46, count=1, seconds=30)]
        self.db.execute("""UPDATE campaigns SET cycles=1, gross=990000, spread=10000,
                           used=990000, reserved=1030000, watermark=0, batch=?""", (json.dumps(batch),))
        self.close()
        self.open()
        s = self.b.state()
        self.assertEqual(s["totals"]["spread"], "0.01")
        self.assertEqual(s["reserved"], "1.03")
        self.assertFalse(s["resume"])
        self.assertRaises(trade.Halt, self.b.finish, [])
        self.b.stop("unverified old batch")
        self.assertFalse(self.b.state()["active"])

    def test_restart_preserves_unknown_batch_and_blocks_resume(self):
        self.start()
        self.b.reserve((BTC,POOL))
        s = self.b.state()
        self.assertEqual((s["reserved"],s["remaining"]), ("2.02","2.98"))
        self.assertFalse(s["resume"])
        self.close()
        self.open()
        self.assertEqual(s,self.b.state())
        batch = json.loads(self.db.execute("SELECT batch FROM campaigns").fetchone()[0])
        self.assertEqual(batch[0],dict(ticker=BTC.quote.ticker,series=trade.FAST,yes_cents=53,
                                        no_cents=45,count=1,seconds=30))
        self.assertRaises(trade.Halt, self.b.reserve, (BTC,))
        self.assertRaises(trade.Halt, self.start)
        self.assertRaises(trade.Halt, self.b.finish, [])
        self.b.stop("uncertain")
        self.assertEqual(self.b.state(),{**s,"active":False,"reason":"uncertain"})
        self.assertRaises(trade.Halt,self.b.finish,[])
        self.start()
        self.assertEqual(self.db.execute("SELECT reserved FROM campaigns ORDER BY id").fetchone()[0],2020000)

    def test_default_charges_full_premiums_and_fees(self):
        self.start("2.02")
        self.b.reserve((BTC,POOL))
        orders = [self.record(BTC,"bid","1",".000001","executed"),
                  self.record(BTC,"ask","1",".0025","executed"),
                  self.record(POOL,"ask",".18",".004")]
        self.b.finish(orders[::-1])
        s = self.b.state()
        self.assertEqual((s["used"],s["remaining"],s["cycles"]), ("1.107101","0.912899",1))
        self.assertEqual(s["reserved"],"0.00")
        self.assertTrue(s["resume"])
        self.assertRaises(trade.Halt,self.b.finish,orders)
        self.assertRaises(trade.Halt,self.b.reserve,(POOL,))
        self.close()
        self.open()
        self.assertEqual(s,self.b.state())

    def test_recycle_exact_principal_only_within_ticker_and_cycle(self):
        self.start(recycle=True)
        self.b.reserve((BTC,POOL))
        self.b.finish([self.record(BTC,"bid",".83",".001"),
                       self.record(BTC,"ask",".30",".002"),
                       self.record(POOL,"ask",".53",".000006")])
        # 0.53 x .53 YES + 0.53 x .67 NO, distinct markets, plus all fees.
        self.assertEqual(self.b.state()["used"], "0.639006")
        self.b.reserve((BTC,))
        self.b.finish([self.record(BTC,"ask",".53")])
        self.assertEqual(self.b.state()["used"], "0.877506")
        self.b.reserve((BTC,))
        self.b.finish([self.record(BTC,"bid","1",".001","executed"),
                       self.record(BTC,"ask","1",".001","executed")])
        self.assertEqual(self.b.state()["used"], "0.879506")
        self.assertEqual(self.b.state()["cycles"],3)

    def test_skipped_orders_or_preflight_stop(self):
        self.start()
        self.b.reserve((BTC,))
        self.b.finish([])
        self.b.reserve((BTC,))
        self.record(BTC,"bid",status="rejected")
        self.b.finish([])
        self.assertEqual(self.b.state()["cycles"],2)
        self.assertEqual(self.b.state()["used"],"0.00")

    def test_unreported_attempt_and_stale_cycle_invalid(self):
        self.start()
        self.b.reserve((BTC,))
        one = self.record(BTC,"bid",".12")
        self.assertRaises(trade.Halt,self.b.finish,[])
        self.assertRaises(trade.Halt,self.b.finish,[one,one])
        self.assertRaises(trade.Halt,self.b.finish,[replace(one,filled=D(0))])
        self.assertEqual(self.b.state()["reserved"],"1.02")
        self.b.finish([one])
        self.b.reserve((BTC,))
        self.assertRaises(trade.Halt,self.b.finish,[one])
        self.assertEqual(self.b.state()["used"],"0.0636")

    def test_bad_terminal_records_do_not_release_budget(self):
        for bad in [dict(status="resting"),dict(status="unknown"),dict(count="-1"),
                    dict(count=".333"),dict(count="2"),dict(status="executed",count=".15"),
                    dict(fees=".002"),dict(count=".01",fees="-.0001"),
                    dict(count="1",fees="2"),dict(price="0.5200"),
                    dict(post_only=False),dict(subaccount=1),dict(ticker=POOL.quote.ticker)]:
            with self.subTest(bad=bad):
                self.start()
                self.b.reserve((BTC,))
                before=self.b.state()
                self.assertRaises(trade.Halt,self.b.finish,[self.record(BTC,"bid",**bad)])
                self.assertEqual(self.b.state(),before)
                self.b.stop("reviewed in fixture")

    def test_duplicate_side(self):
        self.start()
        self.b.reserve((BTC,))
        orders = [self.record(BTC,"bid",".1"), self.record(BTC,"bid",".1")]
        self.assertRaises(trade.Halt, self.b.finish, orders)
        self.assertEqual(self.b.state()["reserved"],"1.02")

    def test_failed_sql_rolls_back(self):
        self.start()
        self.b.reserve((BTC,))
        before = self.b.state()
        self.db.execute("""CREATE TRIGGER fail_release AFTER UPDATE ON campaigns
                           BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.assertRaises(trade.Halt,self.b.finish,[])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.b.state(),before)
        self.close()
        self.assertRaises(trade.Halt,self.b.state)

    def test_concurrent_reservations_one_winner(self):
        self.start()
        def attempt(_):
            try:
                self.b.reserve((BTC,))
                return 1
            except trade.Halt:
                return 0
        with ThreadPoolExecutor(4) as workers:
            self.assertEqual(sum(workers.map(attempt,range(12))),1)
        with sqlite3.connect(self.folder/"orders.sqlite",isolation_level=None) as reader:
            self.assertEqual(budget.Budget(reader).state()["reserved"],"1.02")
        reader.close()


if __name__ == "__main__":
    unittest.main()
