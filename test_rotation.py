"""Accelerated, offline market rollovers with real order-journal/accounting code."""
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import io
import socket
import tempfile
import unittest
from unittest.mock import patch

import continuous
import markets
import trade
from test_continuous import OfflineDesk
from test_trader import FAST, NOW


class Rotation(unittest.TestCase):
    def test_week_with_daily_clean_restarts_and_one_authorization(self):
        # Compress time to one reconciled cycle per market window. Reopen the
        # journal from disk each day and reconstruct the blocked ticker set.
        with ExitStack() as st:
            st.enter_context(redirect_stdout(io.StringIO()))
            st.enter_context(patch.object(socket.socket,"connect",side_effect=AssertionError))
            folder=Path(st.enter_context(tempfile.TemporaryDirectory()))
            now=NOW
            st.enter_context(patch("time.time",lambda:now))
            st.enter_context(patch.object(markets,"revalidate",side_effect=lambda a,q:q))
            st.enter_context(patch.object(markets,"sample",side_effect=lambda a,q:
                markets.Book(q.yes,q.no,Decimal(21),Decimal(22),Decimal(500),Decimal(500),continuous.time.monotonic())))
            vault=st.enter_context(patch.object(continuous,"vault"))
            for day in range(7):
                with trade.journal(folder) as db:
                    d=OfflineDesk(db,folder)
                    runner=continuous.Runner(d)
                    if day==0:
                        runner.start(dict(cap="5.00",mode="fast",resume=True,recycle=True))
                        vault.load.return_value=d.api
                    else:
                        runner.restore()
                        d.scanner=None
                    runner.blocked=continuous.exposed_since(db,NOW)
                    self.assertEqual(len(runner.blocked),day)
                    for i in range(96):
                        now=NOW+900*(96*day+i)
                        d.account_time=now
                        d.quotes=[replace(FAST,ticker=f"KXBTC15M-TEST-{day}-{i}",until=now+900,close=now+900)]
                        d.api.fill_mode="first" if i==0 else "matched"
                        self.assertIsNone(runner.step())
                        s=d.budget.state()
                        self.assertEqual(s["cap"],"5.00")
                        self.assertEqual(s["cycles"],96*day+i+1)
                        self.assertEqual(Decimal(s["remaining"]),Decimal("5.00")-Decimal(".47")*(day+1))
                        self.assertEqual(s["totals"]["unmatched"],s["used"])
                        self.assertEqual(s["reserved"],"0.00")
            self.assertEqual(s["remaining"],"1.71")
            self.assertEqual(s["cycles"],672)
            self.assertEqual(len(d.api.created),1337)
            self.assertEqual(len({p["client_order_id"] for p in d.api.created}),1337)
            vault.save.assert_called_once()
            self.assertEqual(vault.load.call_count,6)
            continuous.persist_stop(folder)
            with trade.journal(folder) as db:
                with self.assertRaises(trade.Halt):
                    continuous.Runner(OfflineDesk(db,folder)).restore()
            self.assertEqual(vault.load.call_count,6)

    def test_two_days_keep_same_limit_and_unmatched_cost(self):
        with ExitStack() as st:
            st.enter_context(redirect_stdout(io.StringIO()))
            st.enter_context(patch.object(socket.socket,"connect",side_effect=AssertionError))
            folder=Path(st.enter_context(tempfile.TemporaryDirectory()))
            d=OfflineDesk(st.enter_context(trade.journal(folder)),folder)
            now=NOW
            st.enter_context(patch("time.time",lambda:now))
            st.enter_context(patch.object(markets,"revalidate",side_effect=lambda a,q:q))
            st.enter_context(patch.object(markets,"sample",side_effect=lambda a,q:
                markets.Book(q.yes,q.no,Decimal(21),Decimal(22),Decimal(500),Decimal(500),continuous.time.monotonic())))
            r=continuous.Runner(d)
            r.start(dict(cap="5.00",mode="fast",resume=False,recycle=True))
            for i in range(192):
                now=NOW+900*i
                d.account_time=now
                d.quotes=[replace(FAST,ticker=f"KXBTC15M-TEST-{i}",until=now+900,close=now+900)]
                d.api.fill_mode="first" if i==0 else "matched"
                self.assertIsNone(r.step())
                state=d.budget.state()
                self.assertEqual(state["remaining"],"4.53")
                self.assertEqual(state["used"],"0.47")
                self.assertEqual(state["reserved"],"0.00")
            self.assertEqual(d.budget.state()["cycles"],192)
            self.assertEqual(len(d.api.created),383)
            self.assertEqual(len(set(p["client_order_id"] for p in d.api.created)),383)
            continuous.persist_stop(folder)
            r.step()
            self.assertEqual(len(d.api.created),383)


if __name__ == "__main__":
    unittest.main()
