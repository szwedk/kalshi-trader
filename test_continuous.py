"""Offline integration tests for Runner, the order engine and its SQLite budget."""
import io
import socket
import tempfile
import threading
import unittest
from contextlib import ExitStack, nullcontext, redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

import budget
import continuous as c
import markets
import trade
from test_trader import FAST, POOL, NOW, TestTransport


class OfflineAPI(TestTransport):
    """Only scripted responses. No network, credential, or persistence methods."""
    def __init__(self):
        super().__init__()
        self._verified = True
        self._key_id = "offline-key-one"
        self._key = Mock()
        self._key.public_key.return_value.public_bytes_raw.return_value = b"offline identity"
        self.fill_mode = "matched"
        self.bad_fill = False
        self.on_read = self.read_status
        self.fill_reads = []

    def read_status(self, row):
        if row["status"] != "resting":
            return
        paired = sum(p["ticker"] == row["ticker"] for p in self.created) % 2 == 0
        if self.fill_mode == "first" or (self.fill_mode == "matched" and paired):
            row.update(status="executed", fill_count_fp=row["initial_count_fp"], remaining_count_fp="0")

    def get(self, path, **query):
        if path != "/portfolio/fills":
            return super().get(path, **query)
        oid = query["order_id"]
        self.fill_reads.append(oid)
        row = self.orders[oid]
        side = row["book_side"]
        entries = []
        if D(row["fill_count_fp"]):
            entries.append(dict(order_id=oid, fill_id="fixture-"+oid, ticker=row["ticker"],
                                subaccount_number=0, is_taker=self.bad_fill, book_side=side,
                                outcome_side="yes" if side == "bid" else "no",
                                count_fp=row["fill_count_fp"], yes_price_dollars=row["yes_price_dollars"],
                                no_price_dollars=str(1-D(row["yes_price_dollars"])), fee_cost="0"))
        return dict(fills=entries, cursor="")


class OfflineDesk:
    def __init__(self, db, directory):
        self.directory, self.db = directory, db
        self.budget, self.api = budget.Budget(db), OfflineAPI()
        self.stop, self.quit = threading.Event(), threading.Event()
        self.lock = threading.RLock()
        self.account_time, self.account_error = NOW, ""
        self.account = dict(positions=[], orders=[], cash="50.00")
        self.quotes = [FAST, POOL]
        self.logs, self.books = [], []
        self.event, self.notify = self.logs.append, self.books.append
        self.auto, self.phase, self.detail, self.error = True, "starting", "", ""

    def refresh(self):
        return self.quotes


class ContinuousTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.network = stack.enter_context(patch.object(
            socket.socket, "connect", side_effect=AssertionError("Network disabled")))
        stack.enter_context(redirect_stdout(io.StringIO()))
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.d = OfflineDesk(stack.enter_context(trade.journal(folder)), folder)
        self.api, self.b = self.d.api, self.d.budget
        self.elapsed = 0.0
        self.config = dict(mode="both", cap="5.00", resume=False, recycle=False)
        stack.enter_context(patch.object(c.time, "time", lambda: NOW + self.elapsed))
        stack.enter_context(patch.object(c.time, "monotonic", lambda: self.elapsed))
        stack.enter_context(patch.object(self.d.stop, "wait", self.wait))
        stack.enter_context(patch.object(c, "keep_awake", return_value=nullcontext(None)))
        self.vault = stack.enter_context(patch.object(c, "vault"))
        self.vault.load.return_value = self.api
        self.revalidate = stack.enter_context(patch.object(markets, "revalidate", side_effect=lambda api,q:q))
        self.sample = stack.enter_context(patch.object(markets, "sample", side_effect=lambda api,q:
            markets.Book(q.yes,q.no,D(5),D(20),D(1500),D(2000),self.elapsed)))
        self.r = c.Runner(self.d)

    def wait(self, seconds):
        self.elapsed += seconds
        if self.elapsed > 120:
            raise AssertionError("Unbounded test loop")
        return self.d.stop.is_set()

    def tearDown(self):
        self.network.assert_not_called()
        self.assertLessEqual(self.elapsed, 120)

    def test_selection_alternates_only_among_authorized_series(self):
        choose = lambda mode, last=None, blocked=(): c.pick([FAST, POOL], mode, last, blocked, D("5"))
        self.assertEqual(choose("fast"), trade.Ticket(FAST, 1, 30))
        self.assertEqual(choose("pool"), trade.Ticket(POOL, 1, 60))
        self.assertEqual(choose("both", trade.FAST).quote, POOL)
        self.assertEqual(choose("both", trade.POOL).quote, FAST)
        self.assertEqual(choose("both", trade.FAST, {POOL.ticker}).quote, FAST)
        self.assertIsNone(choose("fast", blocked={FAST.ticker}))

    def test_selection_window_spread_and_reserve_boundaries(self):
        def pick(q, amount="5"):
            return c.pick([q], "both", None, set(), D(amount))
        self.assertIsNone(pick(replace(FAST, until=NOW+149)))
        self.assertIsNotNone(pick(replace(FAST, until=NOW+150)))
        self.assertIsNone(pick(replace(FAST, no=D(".49"))))
        self.assertIsNone(pick(replace(FAST, no=D(".43"))))
        self.assertEqual(pick(replace(FAST, no=D(".44")), ".99").reserved, D(".99"))
        self.assertIsNone(pick(FAST, "1.01"))
        self.assertEqual(pick(FAST, "1.02").reserved, D("1.02"))

    def test_unreachable_payout_never_reserves_or_submits(self):
        self.r.start(self.config)
        before = self.b.state()
        self.d.quotes = [replace(POOL, target=D("1000"))]
        self.assertIsNone(self.r.step())
        self.assertEqual(self.b.state(), before)
        self.assertIn("$1 payout", self.d.detail)
        self.assertFalse(self.api.created)
        self.revalidate.assert_not_called()
        self.d.quotes.append(FAST)
        self.r.last = trade.FAST
        self.assertIsNone(self.r.step())
        self.assertEqual([p["ticker"] for p in self.api.created], [FAST.ticker]*2)

    def test_one_cent_is_skipped_before_reservation_two_cents_can_quote(self):
        self.r.start(self.config)
        before = self.b.state()
        self.d.quotes = [replace(q, yes=q.yes+D(".01")) for q in (FAST, POOL)]
        self.assertIsNone(self.r.step())
        self.assertEqual(self.b.state(), before)
        self.assertFalse(self.api.created)
        self.revalidate.assert_not_called()
        self.d.quotes = [self.d.quotes[0], POOL]
        self.assertIsNone(self.r.step())
        self.assertEqual([p["ticker"] for p in self.api.created], [POOL.ticker]*2)
        self.assertEqual(self.b.state()["totals"]["spread"], "0.02")

    def test_actual_cycle_per_series_with_verified_receipts_and_budget(self):
        self.r.start(self.config)
        self.r.step()
        self.assertEqual(self.b.state()["used"], "0.98")
        self.assertNotIn("account", self.d.campaign)
        self.r.step()
        self.assertEqual([p["ticker"] for p in self.api.created], [FAST.ticker]*2+[POOL.ticker]*2)
        self.assertEqual([p["expiration_time"] for p in self.api.created], [NOW+30]*2+[NOW+60]*2)
        self.assertTrue(all(p["post_only"] and p["count"] == "1.00" for p in self.api.created))
        self.assertEqual(set(self.api.fill_reads), set(self.api.orders))
        self.assertIn("net after fees", str(self.d.logs))
        self.assertEqual(self.b.state()["cycles"], 2)
        self.assertEqual(self.b.state()["remaining"], "3.04")
        self.assertEqual(self.b.state()["reserved"], "0.00")
        self.assertFalse(c.exposed_since(self.d.db, NOW))
        self.assertFalse(c.unresolved(self.d.db))

    def test_matched_recycling_does_not_raise_limit(self):
        self.r.start(dict(self.config, cap="1.03", recycle=True))
        self.r.step()
        self.r.step()
        self.assertEqual(self.b.state()["cycles"], 2)
        self.assertEqual(self.b.state()["remaining"], "1.03")

    def test_one_sided_fill_stays_blocked_during_account_lag(self):
        self.api.fill_mode = "first"
        self.r.start(dict(self.config, recycle=True))
        self.r.step()
        self.assertEqual(self.b.state()["used"], "0.47")
        self.assertIn(FAST.ticker, self.r.blocked)
        self.assertEqual(c.exposed_since(self.d.db, NOW), {FAST.ticker})
        self.r.step()
        self.r.step()
        self.assertEqual([p["ticker"] for p in self.api.created], [FAST.ticker, POOL.ticker])
        self.assertEqual(self.b.state()["used"], "0.66")
        self.assertIn("OPEN EXPOSURE", str(self.d.logs))

    def test_account_and_own_order_guards(self):
        self.r.start(self.config)
        self.d.account_time = NOW-16
        self.r.step()
        self.d.account_time = NOW
        self.d.account_error = "stale"
        self.r.step()
        self.d.account_error = ""
        self.d.account["positions"] = [dict(ticker=FAST.ticker)]
        self.d.account["orders"] = [dict(ticker=POOL.ticker)]
        self.r.step()
        self.assertFalse(self.api.created)
        self.assertEqual(self.b.state()["cycles"], 0)

    def test_changed_book_releases_full_reservation(self):
        self.r.start(self.config)
        self.revalidate.side_effect = lambda api,q:replace(q,yes=D(".49"))
        self.r.step()
        self.assertFalse(self.api.created)
        self.assertEqual(self.b.state()["remaining"], "5.00")
        self.assertEqual(self.b.state()["reserved"], "0.00")

    def test_stop_file_during_quoting_cancels_and_settles(self):
        self.api.fill_mode = "resting"
        self.r.start(self.config)
        def callback(row):
            if len(self.api.created) == 2:
                c.persist_stop(self.d.directory)
        self.d.notify = callback
        self.r.step()
        self.assertTrue(self.r.gate.is_set())
        self.assertEqual(self.api.canceled, ["offline-1", "offline-2"])
        self.assertEqual(self.b.state()["remaining"], "5.00")

    def test_limit_ends_full_runner_after_one_cycle(self):
        self.r.run(dict(self.config, cap="1.03"))
        state = self.b.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["cycles"], 1)
        self.assertEqual(state["remaining"], "0.05")
        self.assertEqual(self.d.phase, "idle")
        self.assertFalse(self.d.error)
        self.assertFalse(self.vault.mock_calls)

    def test_reconciliation_failure_blocks_reentry_and_keeps_reservation(self):
        self.api.bad_fill = True
        self.r.run(self.config)
        self.assertIn("reconciliation", self.d.error)
        self.assertEqual(len(self.api.created), 2)
        state = self.b.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["reserved"], "1.02")
        self.assertEqual(state["cycles"], 0)

    def test_unknown_submission_enters_recovery(self):
        self.api.create = Mock(side_effect=TimeoutError("private diagnostic"))
        self.r.run(self.config)
        self.api.create.assert_called_once()
        self.assertEqual(self.d.phase, "recovery")
        self.assertTrue(c.unresolved(self.d.db))
        self.assertFalse(self.b.state()["active"])
        self.assertNotIn("private diagnostic", str(self.d.logs))

    def test_account_change_blocks_cycle(self):
        self.r.start(self.config)
        self.api._key.public_key.return_value.public_bytes_raw.return_value = b"different fixture"
        self.assertRaises(trade.Halt, self.r.step)
        self.assertFalse(self.api.created)

    def test_cash_and_minimum_authorization(self):
        self.assertRaises(trade.Halt, self.r.start, dict(self.config, cap="1.02"))
        self.api.cash = "0.50"
        self.assertRaises(trade.Halt, self.r.start, self.config)
        self.assertIsNone(self.b.state())
        self.assertFalse(self.api.created)

    def test_restore_requires_original_identity_and_clean_reservation(self):
        self.r.start(dict(self.config, resume=True))
        self.vault.save.assert_called_once_with(self.api)
        other = OfflineAPI()
        other._key.public_key.return_value.public_bytes_raw.return_value = b"other fixture"
        self.vault.load.return_value = other
        self.assertRaises(trade.Halt, c.Runner(self.d).restore)
        self.vault.load.return_value = self.api
        self.b.reserve((trade.Ticket(FAST, 1, 30),))
        self.assertRaises(trade.Halt, c.Runner(self.d).restore)
        self.assertFalse(self.api.created)

    def test_quit_suspends_only_opted_in_run_then_stop_blocks_restore(self):
        def quit_on_refresh():
            self.d.quit.set()
            return []
        self.d.refresh = quit_on_refresh
        self.r.run(dict(self.config, resume=True))
        self.assertTrue(self.b.state()["resume"])
        self.vault.forget.assert_not_called()
        self.d.quit.clear()
        restored = c.Runner(self.d)
        restored.restore()
        self.assertIs(self.d.api, self.api)
        c.persist_stop(self.d.directory)
        self.assertRaises(trade.Halt, c.Runner(self.d).restore)
        self.assertFalse(self.api.created)


if __name__ == "__main__":
    unittest.main()
