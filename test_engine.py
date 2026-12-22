"""Dashboard worker tests. Only in-memory responses and a temporary local journal."""
import io
import socket
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

import engine
import markets
import trade
from test_trader import FAST, POOL, NOW, CAP, TestTransport


class EngineTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        self.offline = stack.enter_context(patch.object(
            socket.socket, "connect", side_effect=AssertionError("No sockets allowed")))
        self.db = stack.enter_context(trade.journal(Path(stack.enter_context(tempfile.TemporaryDirectory()))))
        self.api = TestTransport()
        self.stop = threading.Event()
        self.elapsed = 0
        self.waits = []
        self.messages = []
        self.books = []
        self.on_wait = self.stop.set
        stack.enter_context(patch.object(self.stop, "wait", self.wait))
        stack.enter_context(patch.object(engine.time, "time", lambda: NOW + self.elapsed))
        stack.enter_context(patch.object(engine.time, "monotonic", lambda: self.elapsed))
        stack.enter_context(patch.object(engine.time, "sleep", return_value=None))
        self.refresh = stack.enter_context(patch.object(markets, "refresh", side_effect=lambda api, q: q))
        self.revalidate = stack.enter_context(patch.object(markets, "revalidate", side_effect=lambda api, q: q))
        self.sample = stack.enter_context(patch.object(markets, "sample", side_effect=self.book))
        self.real_report = engine.fills.report
        self.report = stack.enter_context(patch.object(engine.fills, "report"))

    def tearDown(self):
        self.offline.assert_not_called()
        self.assertNotIn("PRIVATE_KEY", str(self.messages) + str(self.books) + self.output.getvalue())

    def book(self, api, q):
        return markets.Book(q.yes, q.no, D(100), D(40), D(1400), D(1800), self.elapsed)

    def wait(self, seconds):
        self.waits.append(seconds)
        self.elapsed += seconds
        self.assertLess(len(self.waits), 100, "Worker did not stop")
        self.on_wait()
        return self.stop.is_set()

    def session(self, *quotes, tickets=None, review=None, notify=None, event=None):
        if tickets is None:
            tickets = trade.plan(quotes or [FAST], CAP, 3)
        return engine.execute(self.api, self.db, tickets, CAP, self.stop, notify or self.books.append,
                              event or self.messages.append, review)

    def test_both_tickets_one_session_stop_reconciles_only_own(self):
        orders = self.session(FAST, POOL)
        self.assertEqual(len(orders), 4)
        self.assertEqual(len({o.cid for o in orders}), 4)
        self.assertEqual(set(self.api.canceled), set(self.api.orders))
        self.assertTrue(all(o.status == "canceled" for o in orders))
        self.assertTrue(all(p["post_only"] and p["cancel_order_on_pause"] for p in self.api.created))
        self.assertEqual(self.waits, [1])
        self.assertEqual(self.books[0], dict(ticker=FAST.ticker, yes="0.5200", no="0.4700",
                                             yes_size="100", no_size="40", ts=NOW))
        self.assertTrue(all(set(b) == set(self.books[0]) for b in self.books))
        self.assertFalse(trade.recover(self.api, self.db))

    def test_stop_before_recheck(self):
        self.stop.set()
        self.assertEqual(self.session(), [])
        self.assertFalse(self.api.lookups or self.api.created)

    def test_oversize_and_duplicate_series_are_blocked(self):
        ticket = trade.plan([FAST], CAP)[0]
        for tickets in ((ticket, ticket), (replace(ticket, count=100),), (replace(ticket, count=0),),
                        (replace(ticket, duration=31),), ()):
            self.assertEqual(self.session(tickets=tickets), [])
        self.assertFalse(self.api.created)

    def test_cash_or_previous_order_blocks_even_after_confirmation(self):
        self.api.cash = "1"
        self.assertEqual(self.session(), [])
        self.api.cash = "50"
        self.db.execute("INSERT INTO orders(cid,ticket,status,created) VALUES('x','{}','unknown',1)")
        self.assertEqual(self.session(), [])
        self.assertIn("UNRESOLVED", str(self.messages))
        self.assertFalse(self.api.created)

    def test_skip_moved_market_never_reallocate(self):
        self.refresh.side_effect = lambda api, q: replace(q, yes=D(".51")) if q == FAST else q
        orders = self.session(FAST, POOL)
        self.assertEqual([(o.ticker, o.payload["count"]) for o in orders], [(POOL.ticker, "2.00")] * 2)

    def test_stop_after_intent_before_network(self):
        self.db.create_function("stop_worker", 0, self.stop.set)
        self.db.execute("CREATE TEMP TRIGGER on_intent AFTER INSERT ON orders "
                        "BEGIN SELECT stop_worker(); END")
        orders = self.session()
        self.assertFalse(self.api.created)
        self.assertEqual([o.status for o in orders], ["rejected"])
        self.assertFalse(trade.recover(self.api, self.db))

    def test_stop_after_first_ack_never_submits_second(self):
        create = self.api.create
        def first(p):
            self.stop.set()
            return create(p)
        self.api.create = first
        self.assertEqual(len(self.session()), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_change_between_legs(self):
        def moved(api, q):
            b = self.book(api, q)
            return replace(b, yes=D(".51")) if api.created else b
        self.sample.side_effect = moved
        self.assertEqual(len(self.session()), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])
        self.assertIn("prices moved", str(self.messages))

    def test_missing_depth_cancels_both(self):
        def empty(api, q):
            if len(api.created) == 2:
                raise markets.NoQuote("PRIVATE_KEY")
            return self.book(api, q)
        self.sample.side_effect = empty
        self.session()
        self.assertEqual(len(self.api.canceled), 2)
        self.assertEqual(self.waits, [])

    def test_terms_change_at_sixty_seconds(self):
        self.on_wait = lambda: None
        self.refresh.side_effect = [POOL, ValueError("PRIVATE_KEY")]
        self.session(POOL)
        self.assertEqual(self.waits, [1] * 60)
        self.assertEqual(len(self.api.canceled), 2)
        self.assertTrue(all(o["expiration_time"] == NOW + 180 for o in self.api.created))

    def test_rejection_cancels_first_order(self):
        self.api.failure = "reject"
        orders = self.session()
        self.assertEqual([o.status for o in orders], ["canceled", "rejected"])
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_lost_ack_recovers_without_resubmission(self):
        self.api.failure = "lost"
        self.api.cancel_error = True
        orders = self.session()
        self.assertEqual([o.status for o in orders], ["canceled"])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1", "offline-1"])

    def test_ambiguous_disconnect_remains_visible_and_blocking(self):
        self.api.create = Mock(side_effect=TimeoutError("PRIVATE_KEY"))
        orders = self.session()
        self.assertEqual(len(orders), 1)
        self.assertFalse(orders[0].terminal)
        self.assertIn("UNRESOLVED", str(self.messages))
        self.assertEqual(self.session(), [])
        self.api.create.assert_called_once()

    def test_early_fill_prevents_additional_orders_and_reports_exposure(self):
        def fill(row):
            row.update(status="executed", fill_count_fp=row["initial_count_fp"], remaining_count_fp="0")
        self.api.on_read = fill
        orders = self.session(FAST, POOL)
        self.assertEqual(len(orders), 1)
        self.assertIn("OPEN EXPOSURE", str(self.messages))
        self.assertIn("2.00 NO", str(self.messages))
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args, (self.api, orders))
        self.report.call_args.kwargs["emit"]("Reconciled totals.")
        self.assertIn("Reconciled totals.", self.messages)

    def test_partial_fill_unexpected_fee_and_failed_verification(self):
        def partial(row):
            if len(self.api.created) == 2 and row["status"] == "resting":
                row.update(fill_count_fp="0.25", remaining_count_fp="3.75", maker_fees_dollars="0.01")
        self.api.on_read = partial
        self.report.side_effect = ValueError("PRIVATE_KEY")
        self.session()
        self.assertEqual(len(self.api.canceled), 2)
        self.assertIn("Filled 0.25", str(self.messages))
        self.assertIn("fees $0.010000", str(self.messages))
        self.assertIn("UNVERIFIED", str(self.messages))

    def test_optional_review_owns_samples_and_can_only_veto(self):
        review = Mock()
        def tick(api, quotes, active):
            self.assertTrue(active)
            self.assertEqual(quotes, [FAST])
            if len(api.created) == 2:
                raise RuntimeError("PRIVATE_KEY")
        review.tick.side_effect = tick
        self.session(review=review)
        self.sample.assert_not_called()
        review.start_watch.assert_called_once()
        self.assertEqual(len(self.api.canceled), 2)
        self.assertFalse(self.waits)

    def test_display_failure_does_not_block_cleanup(self):
        event = Mock(side_effect=RuntimeError("PRIVATE_KEY"))
        self.session(event=event)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_interrupted_shutdown_rechecks_order_ownership(self):
        cancel = self.api.cancel
        def interrupted(*args, **kwargs):
            self.api.cancel = cancel
            raise KeyboardInterrupt
        self.api.cancel = interrupted
        orders = self.session()
        self.assertEqual([o.status for o in orders], ["canceled", "canceled"])
        self.assertEqual(len(self.api.canceled), 2)
        self.assertIn("Cleanup interrupted", str(self.messages))

    def test_second_interruption_still_flags_pending(self):
        with patch.object(trade, "cleanup", side_effect=KeyboardInterrupt):
            orders = self.session()
        self.assertFalse(any(o.terminal for o in orders))
        self.assertIn("UNRESOLVED", str(self.messages))

    def test_expiry_without_fills(self):
        def expire(row):
            if self.elapsed >= 30:
                row.update(status="canceled", remaining_count_fp="0")
        self.api.on_read = expire
        self.on_wait = lambda: None
        orders = self.session()
        self.assertEqual(len(self.waits), 30)
        self.assertEqual([o.status for o in orders], ["canceled", "canceled"])
        self.assertFalse(self.api.canceled)
        self.report.assert_not_called()

    def test_receipt_reconciles_real_response_shape_into_activity_feed(self):
        self.report.side_effect = self.real_report
        get = self.api.get
        def read(path, **query):
            if path != "/portfolio/fills":
                return get(path, **query)
            oid = query["order_id"]
            row = self.api.orders[oid]
            side = row["book_side"]
            return dict(cursor="", fills=[dict(order_id=oid, fill_id="fill-"+oid,
                        ticker=row["ticker"], is_taker=False, book_side=side,
                        outcome_side="yes" if side == "bid" else "no",
                        yes_price_dollars=row["yes_price_dollars"],
                        no_price_dollars=str(1 - D(row["yes_price_dollars"])),
                        count_fp=row["initial_count_fp"], fee_cost="0.000000")])
        self.api.get = read
        def fill(row):
            if len(self.api.created) == 2:
                row.update(status="executed", fill_count_fp=row["initial_count_fp"], remaining_count_fp="0")
        self.api.on_read = fill
        orders = self.session()
        self.assertEqual([o.status for o in orders], ["executed", "executed"])
        self.assertIn("net after fees USD +0.040000", str(self.messages))
        self.assertNotIn("UNVERIFIED", str(self.messages))
        self.assertFalse(self.api.canceled)

    def cycle(self, tickets=None):
        if tickets is None:
            tickets = (trade.Ticket(FAST, 1, 30),)
        return engine.run_cycle(self.api, self.db, tickets, CAP, self.stop,
                                self.books.append, self.messages.append)

    def test_cycle_valid_stop_and_two_pairs(self):
        orders = self.cycle((trade.Ticket(FAST, 1, 30), trade.Ticket(POOL, 1, 60)))
        self.assertEqual([o.status for o in orders], ["canceled"] * 4)
        self.assertEqual(len({o.cid for o in orders}), 4)
        self.assertEqual(len(self.api.canceled), 4)
        self.assertTrue(all(o.payload["count"] == "1.00" for o in orders))

    def test_cycle_empty_or_ordinary_change(self):
        self.assertEqual(self.cycle(()), [])
        self.assertFalse(self.api.lookups)
        self.revalidate.side_effect = markets.NoQuote("PRIVATE_KEY")
        self.assertEqual(self.cycle(), [])
        self.revalidate.side_effect = lambda api, q: replace(q, yes=D(".50"))
        self.assertEqual(self.cycle(), [])
        self.assertFalse(self.api.created)

    def test_cycle_account_blocks_before_any_writes(self):
        self.api.positions = [dict(ticker=FAST.ticker, position_fp="1")]
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.api.positions = []
        self.api.cash = "0"
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertFalse(self.api.created)

    def test_cycle_rejects_oversize_or_repeated_ticket(self):
        single = trade.Ticket(FAST, 1, 30)
        for bad in [(replace(single, count=2),), (single, single)]:
            self.assertRaises(engine.CycleHalt, self.cycle, bad)
        self.assertFalse(self.api.created)

    def test_cycle_book_move_is_a_normal_cancellation(self):
        def move(api, q):
            b = self.book(api, q)
            return b if len(api.created) < 2 else replace(b, no=D(".45"))
        self.sample.side_effect = move
        orders = self.cycle()
        self.assertEqual([o.status for o in orders], ["canceled", "canceled"])
        self.assertEqual(len(self.api.canceled), 2)
        self.assertFalse(self.waits)

    def test_cycle_depth_failure_between_legs(self):
        self.sample.side_effect = [self.book(self.api, FAST), markets.NoQuote("PRIVATE_KEY")]
        self.assertEqual([o.status for o in self.cycle()], ["canceled"])
        self.assertEqual(len(self.api.created), 1)

    def test_cycle_rejects_unsafe_metadata_and_sanitizes_failure(self):
        self.revalidate.side_effect = ValueError("PRIVATE_KEY")
        with self.assertRaises(engine.CycleHalt) as cm:
            self.cycle()
        self.assertNotIn("PRIVATE_KEY", str(cm.exception))
        self.revalidate.side_effect = lambda api, q: replace(q, shard=42)
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertFalse(self.api.created)

    def test_cycle_periodic_fee_or_venue_failure_is_fatal(self):
        self.on_wait = lambda: None
        self.revalidate.side_effect = [POOL, ValueError("PRIVATE_KEY")]
        self.assertRaises(engine.CycleHalt, self.cycle, (trade.Ticket(POOL, 1, 180),))
        self.assertEqual(self.waits, [1] * 60)
        self.assertEqual(len(self.api.canceled), 2)

    def test_cycle_status_mismatch_never_cancels_wrong_order(self):
        self.api.on_read = lambda row: row.update(order_id="other-order")
        with self.assertRaisesRegex(engine.CycleHalt, "UNRESOLVED"):
            self.cycle()
        self.assertFalse(self.api.canceled)
        self.assertEqual(len(self.api.created), 1)

    def test_cycle_dropped_ack_is_fatal_even_if_recovered(self):
        self.api.failure = "lost"
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_rejection_is_fatal_and_cancels_first_leg(self):
        self.api.failure = "reject"
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.api.canceled, ["offline-1"])
        self.assertEqual(len(self.api.created), 2)

    def test_cycle_no_cancel_retry_unresolved_blocks_next_run(self):
        self.api.cancel_error = True
        self.assertRaisesRegex(engine.CycleHalt, "UNRESOLVED", self.cycle)
        self.assertEqual(self.api.canceled, ["offline-1", "offline-2"])
        self.stop.clear()
        self.assertRaisesRegex(engine.CycleHalt, "UNRESOLVED", self.cycle)
        self.assertEqual(len(self.api.created), 2)

    def test_cycle_outage_at_stop_attempts_cancel_and_halts(self):
        def unavailable_once(row):
            self.api.on_read = lambda x: None
            raise TimeoutError("PRIVATE_KEY")
        def disconnect():
            self.api.on_read = unavailable_once
            self.stop.set()
        self.on_wait = disconnect
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.api.canceled, ["offline-1", "offline-2"])
        self.assertEqual(len(self.api.created), 2)

    def test_cycle_normal_expiry_returns_terminal_results(self):
        def expire(row):
            if self.elapsed == 30:
                row.update(status="canceled", remaining_count_fp="0")
        self.on_wait = lambda: None
        self.api.on_read = expire
        self.assertEqual([o.status for o in self.cycle()], ["canceled", "canceled"])
        self.assertEqual(len(self.waits), 30)
        self.assertFalse(self.api.canceled)

    def test_cycle_stop_during_sync_skips_outbound_order(self):
        self.db.create_function("stop_worker", 0, self.stop.set)
        self.db.execute("CREATE TEMP TRIGGER on_intent AFTER INSERT ON orders "
                        "BEGIN SELECT stop_worker(); END")
        self.assertEqual(self.cycle(), [])
        self.assertFalse(self.api.created)

    def test_cycle_bad_status_is_fatal_even_on_transient_read_error(self):
        def fail(row):
            self.api.on_read = lambda x: None
            raise trade.kalshi_api.InvalidResponse("PRIVATE_KEY")
        self.api.on_read = fail
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.api.canceled, ["offline-1"])
        self.assertEqual(len(self.api.created), 1)

    def test_cycle_initial_404_retries_only_status_read(self):
        lag = trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404.")
        pending = Mock(side_effect=[lag, lag, None])
        def after_lag(row):
            pending(row)
            row.update(status="executed", fill_count_fp="1", remaining_count_fp="0")
        self.api.on_read = after_lag
        self.on_wait = lambda: None
        self.assertEqual([o.status for o in self.cycle()], ["executed"])
        self.assertEqual(self.waits, [0.25, 0.5])
        self.assertEqual(pending.call_count, 3)
        self.assertEqual(len(self.api.created), 1)

    def test_cycle_initial_404_exhaustion_halts_and_cancels(self):
        lag = trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404.")
        self.api.on_read = Mock(side_effect=[lag, lag, lag, None, None])
        self.on_wait = lambda: None
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.waits, [0.25, 0.5])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_stop_interrupts_initial_404_wait(self):
        lag = trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404.")
        self.api.on_read = Mock(side_effect=[lag, None, None])
        self.assertEqual([o.status for o in self.cycle()], ["canceled"])
        self.assertEqual(self.waits, [0.25])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_clock_interrupts_initial_404_wait(self):
        lag = trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404.")
        self.api.on_read = Mock(side_effect=[lag, None, None])
        self.on_wait = lambda: setattr(self, "elapsed", self.elapsed + 10)
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.waits, [0.25])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_404_after_successful_status_is_not_retried(self):
        lag = trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404.")
        self.api.on_read = Mock(side_effect=[None, lag, None, None, None, None])
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(self.waits, [])
        self.assertEqual(len(self.api.created), 2)
        self.assertEqual(self.api.canceled, ["offline-1", "offline-2"])

    def test_cycle_non_404_errors_never_back_off(self):
        for error in (trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 401."),
                      trade.kalshi_api.InvalidResponse("Kalshi returned HTTP 404. extra"),
                      TimeoutError("Kalshi returned HTTP 404.")):
            self.api = TestTransport()
            self.api.on_read = Mock(side_effect=[error, None, None])
            self.assertRaises(engine.CycleHalt, self.cycle)
            self.assertEqual(self.waits, [])
            self.assertEqual(len(self.api.created), 1)
            self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_maker_violation_at_cancel_is_fatal(self):
        original = self.api.cancel
        def altered(oid, market_ticker):
            original(oid, market_ticker)
            self.api.orders[oid]["taker_fill_cost_dollars"] = "0.25"
        self.api.cancel = altered
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(len(self.api.canceled), 2)

    def test_cycle_positive_fee_before_second_leg_is_fatal(self):
        self.api.on_read = lambda row: row.update(maker_fees_dollars="0.01")
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, ["offline-1"])

    def test_cycle_fill_verified_and_returned(self):
        self.api.on_read = lambda row: row.update(status="executed", remaining_count_fp="0",
                                                   fill_count_fp="1")
        orders = self.cycle()
        self.assertEqual([o.filled for o in orders], [D("1")])
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args, (self.api, orders))

    def test_cycle_unverifiable_fill_never_returns_success(self):
        self.api.on_read = lambda row: row.update(status="executed", remaining_count_fp="0",
                                                   fill_count_fp="1")
        self.report.side_effect = engine.fills.AuditError("PRIVATE_KEY")
        self.assertRaisesRegex(engine.CycleHalt, "reconciliation", self.cycle)
        self.assertEqual(len(self.api.created), 1)

    def test_cycle_stale_book_stops_before_submission(self):
        self.sample.side_effect = lambda api, q: replace(self.book(api, q), observed=-4)
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertFalse(self.api.created)

    def test_cycle_late_no_quote_still_halts(self):
        def slow(api, q):
            self.elapsed += 4
            raise markets.NoQuote("PRIVATE_KEY")
        self.sample.side_effect = slow
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertFalse(self.api.created)

    def test_cycle_waking_from_sleep_cancels_orders_and_halts(self):
        def pause():
            self.elapsed += 60
        self.on_wait = pause
        self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(len(self.api.canceled), 2)

    def test_cycle_wall_jump_with_frozen_monotonic_clock(self):
        with patch.object(engine.time, "time", side_effect=lambda: NOW + int(self.elapsed) * 90):
            self.on_wait = lambda: None
            self.assertRaises(engine.CycleHalt, self.cycle)
        self.assertEqual(len(self.api.canceled), 2)


if __name__ == "__main__":
    unittest.main()
