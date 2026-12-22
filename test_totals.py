"""Continuous fill accounting. All orders and journals are isolated fixtures."""
import unittest

import budget
import test_budget
import trade
from test_budget import BTC, POOL, REF


ZERO = dict(gross="0.00", fees="0.00", spread="0.00", unmatched="0.00")


class TotalsTests(unittest.TestCase):
    setUp = test_budget.BudgetTests.setUp
    start = test_budget.BudgetTests.start
    open = test_budget.BudgetTests.open
    close = test_budget.BudgetTests.close
    record = test_budget.BudgetTests.record

    def test_fifty_dollar_budget_without_reuse(self):
        self.start(cap="50")
        for _ in range(50):
            self.b.reserve((BTC,))
            self.assertIsNone(self.b.state()["downside"])
            self.b.finish([self.record(BTC, side, "1", "0", "executed") for side in ("bid", "ask")])
        state = self.b.state()
        self.assertEqual(state["remaining"], "1.00")
        self.assertEqual(state["downside"], "1.00")
        self.assertRaises(trade.Halt, self.b.reserve, (BTC,))

    def test_pairs_match_per_batch_per_market_only(self):
        for recycle in (False, True):
            with self.subTest(recycle=recycle):
                self.start(recycle=recycle)
                self.assertEqual(self.b.state()["totals"], ZERO)
                self.b.reserve((BTC,POOL))
                self.b.finish([self.record(BTC,"bid",".83",".001"),
                               self.record(BTC,"ask",".30",".002"),
                               self.record(POOL,"ask",".53",".000006")])
                # Only 0.30 BTC pairs. The 0.53 YES and NO are in different markets.
                self.assertEqual(self.b.state()["totals"], dict(
                    gross="0.93", fees="0.003006", spread="0.006", unmatched="0.636"))
                self.b.reserve((BTC,))
                self.b.finish([self.record(BTC,"ask",".53")])
                self.b.reserve((POOL,))
                self.b.finish([self.record(POOL,"bid","1",".000001","executed"),
                               self.record(POOL,"ask","1",".005","executed")])
                state = self.b.state()
                self.assertEqual(state["totals"], dict(
                    gross="2.1285", fees="0.008007", spread="0.046", unmatched="0.8745"))
                self.assertEqual(state["downside"], "-0.836507")
                self.assertEqual(state["used"], "0.882507" if recycle else "2.136507")
                self.close()
                self.open()
                self.assertEqual(self.b.state(),state)
                self.b.stop("end")
                self.assertEqual(self.b.state()["totals"], state["totals"])

    def test_migration_and_legacy_resume_never_report_partial_totals(self):
        self.db.execute("DROP TABLE campaigns")
        self.db.execute("""CREATE TABLE campaigns (
            id INTEGER PRIMARY KEY, active INTEGER NOT NULL, mode TEXT NOT NULL,
            cap INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
            reserved INTEGER NOT NULL DEFAULT 0, recycle INTEGER NOT NULL,
            resume INTEGER NOT NULL, account TEXT NOT NULL, cycles INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '', started INTEGER NOT NULL, batch TEXT, watermark INTEGER
        )""")
        self.db.execute("""INSERT INTO campaigns(active,mode,cap,used,recycle,resume,account,cycles,started)
                        VALUES(1,'fast',5000000,530000,0,1,?,1,1700000000)""",(REF,))
        self.b = budget.Budget(self.db)
        self.assertIsNone(self.b.state()["totals"])
        self.assertIsNone(self.b.state()["downside"])
        self.b.reserve((BTC,))
        self.b.finish([self.record(BTC,"bid","1",".000001","executed")])
        self.assertEqual(self.b.state()["used"], "1.060001")
        self.assertIsNone(self.b.state()["totals"])
        self.b.stop("end")
        self.start()
        self.assertEqual(self.b.state()["totals"], ZERO)

    def test_inconsistent_totals_block_new_reservations(self):
        self.start()
        self.b.reserve((BTC,))
        self.b.finish([self.record(BTC,"bid","1",".001","executed"),
                       self.record(BTC,"ask","1",".001","executed")])
        for sql in ("gross=NULL", "unmatched=-1", "fees=500", "spread=1",
                    "unmatched=1000000", "gross='not a number'"):
            with self.subTest(sql=sql):
                self.db.execute("UPDATE campaigns SET " + sql)
                with self.assertRaises(trade.Halt):
                    self.b.reserve((BTC,))
                self.db.execute("UPDATE campaigns SET gross=980000,unmatched=0,fees=2000,spread=20000")

    def test_invalid_sql_totals_roll_back_entire_cycle(self):
        self.start()
        self.b.reserve((BTC,))
        order = self.record(BTC,"ask",".01",".000001")
        before = self.b.state()
        self.db.execute("""CREATE TRIGGER bad_fee AFTER UPDATE OF gross ON campaigns
                        BEGIN UPDATE campaigns SET fees=fees+1 WHERE id=NEW.id; END""")
        with self.assertRaises(trade.Halt):
            self.b.finish([order])
        self.assertEqual(self.b.state(),before)
        self.db.execute("DROP TRIGGER bad_fee")
        self.b.finish([order])
        self.assertEqual(self.b.state()["totals"], dict(
            gross="0.0045",fees="0.000001",spread="0.00",unmatched="0.0045"))

    def test_reuse_can_exceed_total_cap_in_turnover(self):
        self.start(cap="1.03",recycle=True)
        for _ in range(3):
            self.b.reserve((BTC,))
            self.b.finish([self.record(BTC,"bid","1",status="executed"),
                           self.record(BTC,"ask","1",status="executed")])
        self.assertEqual(self.b.state()["totals"], dict(
            gross="2.94",fees="0.00",spread="0.06",unmatched="0.00"))
        self.assertEqual(self.b.state()["remaining"],"1.03")
