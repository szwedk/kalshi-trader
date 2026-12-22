"""Offline crash and stop boundaries. No launch agents, Keychain access or orders."""
import io
import socket
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

import budget
import continuous
import dashboard
import markets
import trade
from test_continuous import OfflineAPI, OfflineDesk
from test_trader import FAST, NOW


class StopAndRestart(unittest.TestCase):
    def setUp(self):
        st = ExitStack()
        self.addCleanup(st.close)
        self.folder = Path(st.enter_context(tempfile.TemporaryDirectory()))
        self.network = st.enter_context(patch.object(
            socket.socket, "connect", side_effect=AssertionError("Offline")))
        st.enter_context(patch("threading.Thread.start"))
        st.enter_context(patch("time.time", return_value=NOW))
        st.enter_context(patch("time.monotonic", return_value=0))
        st.enter_context(redirect_stdout(io.StringIO()))
        self.keychain = st.enter_context(patch.object(continuous, "vault"))
        self.api = OfflineAPI()
        self.ticket = trade.Ticket(FAST, 1, 30)

    def tearDown(self):
        self.network.assert_not_called()
        self.keychain.load.assert_not_called()

    def authorized(self, db):
        b = budget.Budget(db)
        b.start(D("5.00"), "fast", True, continuous.fingerprint(self.api), True)
        return b

    def check_restart_blocked(self):
        with trade.journal(self.folder) as db:
            desk = dashboard.Desk(db, self.folder)
            self.assertFalse(desk.auto)
            self.assertFalse(desk.budget.state()["active"])
            self.assertFalse(desk.budget.state()["resume"])
            self.assertTrue(desk.commands.empty())
            self.assertIsNone(desk.state()["campaign"])

    def login(self, desk, api):
        key_id = "offline-key-one" if api is self.api else "offline-key-two"
        with patch.object(dashboard.local_keys, "connect", return_value=api) as connect:
            desk.handle("connect", dict(key_id=key_id, gpt_key=""))
        connect.assert_called_once_with(key_id)

    def other_identity(self):
        other = OfflineAPI()
        other._key.public_key.return_value.public_bytes_raw.return_value = b"another offline identity"
        self.assertNotEqual(continuous.fingerprint(self.api), continuous.fingerprint(other))
        return other

    def test_pending_recovery_requires_original_signing_identity_after_restart(self):
        other = self.other_identity()
        with trade.journal(self.folder) as db:
            desk = dashboard.Desk(db, self.folder)
            self.login(desk, self.api)
            self.assertEqual(desk.state()["phase"], "idle")
            order = trade.Order(self.ticket.requests(NOW)[0])
            order.submit(self.api, db)
            desk.handle("disconnect", {})
            self.assertFalse(desk.state()["connected"])
        with trade.journal(self.folder) as db:
            desk = dashboard.Desk(db, self.folder)
            with self.assertRaises(trade.Halt):
                self.login(desk, other)
            self.assertFalse(desk.state()["connected"])
            self.assertNotIn(order.cid, str(desk.state()))
            self.assertFalse(other.canceled or other.created)
            self.assertTrue(continuous.unresolved(db))
            self.login(desk, self.api)
            self.assertEqual(desk.state()["phase"], "recovery")
            desk.handle("recover", {"confirm": "CANCEL"})
            self.assertEqual(desk.state()["phase"], "idle")
            self.assertFalse(continuous.unresolved(db))
            self.assertEqual(self.api.canceled, [order.oid])
            self.assertEqual(len(self.api.created), 1)

    def test_public_key_reused_under_another_id_is_a_different_login(self):
        other = OfflineAPI()
        self.assertEqual(continuous.fingerprint(other), continuous.fingerprint(self.api))
        other._key_id = "offline-key-two"
        self.assertNotEqual(continuous.fingerprint(other), continuous.fingerprint(self.api))

    def test_account_error_during_quotes_saves_an_emergency_stop(self):
        with trade.journal(self.folder) as db:
            desk = dashboard.Desk(db, self.folder)
            self.login(desk, self.api)
            self.authorized(db).reserve((self.ticket,))
            desk.auto = True
            desk.phase = "continuous"
            continuous.Runner(desk).publish("Quoting")
            with patch.object(desk.quit, "wait", side_effect=[False,False,True]), \
                    patch.object(dashboard.account_feed, "AccountFeed", side_effect=TimeoutError):
                desk.portfolio()
            self.assertTrue(continuous.stopped(self.folder))
            self.assertTrue(desk.stop.is_set())
            self.assertEqual(desk.phase, "stopping")
            self.assertIn("Account updates failed", desk.error)
            self.assertFalse(self.api.created)

    def test_disconnect_clears_private_state_and_other_key_cannot_see_campaign(self):
        other = self.other_identity()
        with trade.journal(self.folder) as db:
            self.authorized(db).stop("previous campaign")
            desk = dashboard.Desk(db, self.folder)
            self.assertIsNone(desk.state()["campaign"])
            self.login(desk, self.api)
            signed_in = desk.state()
            self.assertTrue(signed_in["connected"])
            self.assertEqual(signed_in["campaign"]["cap"], "5.00")
            self.assertNotIn("account", signed_in["campaign"])
            desk.account = {"cash": "19.52"}
            desk.account_time = NOW
            desk.event("Account-specific activity")
            desk.detail = "Account-specific detail"
            desk.manual = True
            desk.handle("disconnect", {})
            offline = desk.state()
            self.assertEqual(offline["phase"], "offline")
            self.assertFalse(offline["connected"] or offline["manual"] or offline["ai"])
            self.assertIsNone(offline["account"])
            self.assertEqual(offline["account_time"], 0)
            self.assertFalse(offline["logs"] or offline["detail"])
            self.assertIsNone(offline["campaign"])
            self.login(desk, other)
            signed_in = desk.state()
            self.assertTrue(signed_in["connected"])
            self.assertEqual(signed_in["phase"], "idle")
            self.assertIsNone(signed_in["campaign"])
            self.assertNotIn("Account-specific", str(signed_in))
            self.assertNotIn(continuous.fingerprint(self.api), str(signed_in))
            self.assertFalse(self.api.created or other.created)

    def test_stopped_between_cycles_remains_stopped_at_login(self):
        with trade.journal(self.folder) as db:
            self.authorized(db)
            continuous.persist_stop(self.folder)
        self.check_restart_blocked()
        self.assertTrue(continuous.stopped(self.folder))

    def test_crash_after_reserve_before_intent(self):
        with trade.journal(self.folder) as db:
            self.authorized(db).reserve((self.ticket,))
        self.check_restart_blocked()
        with trade.journal(self.folder) as db:
            self.assertEqual(budget.Budget(db).state()["reserved"], "1.02")

    def test_crash_after_order_ack_never_reposts(self):
        with trade.journal(self.folder) as db:
            self.authorized(db).reserve((self.ticket,))
            order = trade.Order(self.ticket.requests(NOW)[0])
            order.submit(self.api, db)
        self.check_restart_blocked()
        with trade.journal(self.folder) as db:
            pending = dashboard.pending(db)
            self.assertEqual([o.cid for o in pending], [order.cid])
            trade.cleanup(self.api, db, pending, recovery=True)
            self.assertFalse(continuous.unresolved(db))
            self.assertFalse(budget.Budget(db).state()["resume"])
        self.assertEqual(len(self.api.created), 1)
        self.assertEqual(self.api.canceled, [order.oid])

    def test_unresolved_prior_intent_overrides_clean_campaign_state(self):
        with trade.journal(self.folder) as db:
            self.authorized(db)
            order = trade.Order(self.ticket.requests(NOW)[0])
            order.submit(self.api, db)
        self.check_restart_blocked()
        self.assertEqual(len(self.api.created), 1)

    def manual_desk(self, db):
        desk = dashboard.Desk(db, self.folder)
        self.login(desk, self.api)
        desk.scanner = Mock(books=[], issues={})
        desk.scanner.tick.return_value = [FAST]
        desk.handle("prepare", dict(mode="fast", cap="3.00", minutes=1, calls=10, gpt=False))
        auth = dict(id=desk.state()["review"]["id"], confirm="LIVE 3.00")
        self.assertTrue(desk.dispatch("confirm", auth)["ok"])
        return desk, auth

    def exercise_manual(self, desk, auth):
        book = markets.Book(FAST.yes, FAST.no, D(5), D(10), D(50), D(100), 0)
        with patch.object(markets, "refresh", return_value=FAST), \
                patch.object(markets, "sample", return_value=book):
            try:
                desk.handle("confirm", auth)
            except trade.Halt:
                self.assertTrue(continuous.stopped(self.folder))

    def test_manual_stop_before_worker_dequeues_confirmation(self):
        with trade.journal(self.folder) as db:
            desk, auth = self.manual_desk(db)
            continuous.persist_stop(self.folder)
            self.exercise_manual(desk, auth)
            self.assertFalse(self.api.created)
            self.assertFalse(continuous.unresolved(db))

    def test_manual_stop_during_intent_write_never_reaches_transport(self):
        with trade.journal(self.folder) as db:
            desk, auth = self.manual_desk(db)
            # The watchdog has not yet run. A filesystem-only Stop.command
            # must still be observed between journaling and network submission.
            db.create_function("stop_during_sync", 0, lambda: continuous.persist_stop(self.folder))
            db.execute("CREATE TEMP TRIGGER stop_on_intent AFTER INSERT ON orders "
                       "BEGIN SELECT stop_during_sync(); END")
            self.exercise_manual(desk, auth)
            self.assertTrue(continuous.stopped(self.folder))
            self.assertFalse(self.api.created)
            self.assertFalse(continuous.unresolved(db))

    def test_stop_racing_a_partial_fill_still_charges_the_unpaired_cost(self):
        book = markets.Book(FAST.yes, FAST.no, D(5), D(10), D(50), D(100), 0)
        with trade.journal(self.folder) as db, \
                patch.object(markets, "revalidate", return_value=FAST), \
                patch.object(markets, "sample", return_value=book):
            desk = OfflineDesk(db, self.folder)
            desk.api = self.api
            desk.stop.wait = Mock(side_effect=AssertionError("Expected immediate marker stop"))
            self.api.fill_mode = "resting"
            original = self.api.cancel

            def late_fill(oid, market_ticker):
                if self.api.orders[oid]["book_side"] == "ask":
                    self.api.orders[oid]["fill_count_fp"] = "0.25"
                original(oid, market_ticker)

            self.api.cancel = late_fill

            def stop_on_open_pair(row):
                if len(self.api.created) == 2:
                    continuous.persist_stop(self.folder)

            desk.notify = stop_on_open_pair
            runner = continuous.Runner(desk)
            runner.run(dict(mode="fast", cap="5.00", recycle=True, resume=False))
            state = desk.budget.state()
            self.assertFalse(state["active"])
            self.assertEqual(len(self.api.canceled), 2)
            self.assertEqual(state["reserved"], "0.00")
            self.assertEqual(D(state["used"]), D("0.25") * FAST.no)
            self.assertEqual(continuous.exposed_since(db, NOW), {FAST.ticker})
            self.assertIn(FAST.ticker, runner.blocked)
