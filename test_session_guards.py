"""Offline integration tests of approval expiry and real-money control boundaries."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from decimal import Decimal as D
from contextlib import ExitStack
from threading import Event
import dashboard as d
from test_trader import TestTransport, NOW, FAST

class DashboardGuards(unittest.TestCase):
    def setUp(self):
        ctx=ExitStack()
        self.addCleanup(ctx.close)
        self.api=TestTransport()
        self.api._verified=True
        self.api._key_id="offline-key-one"
        self.api._key=Mock()
        self.api._key.public_key.return_value.public_bytes_raw.return_value=b"offline-public"
        self.db=ctx.enter_context(d.trade.journal(Path(ctx.enter_context(tempfile.TemporaryDirectory()))))
        ctx.enter_context(patch("threading.Thread.start"))
        ctx.enter_context(patch("time.time",return_value=NOW))
        self.desk=d.Desk(self.db)
        self.desk.api=self.api
        self.desk.phase="idle"
        self.desk.scanner=Mock(books=[],issues={})
        self.desk.scanner.tick.return_value=[FAST]
        self.input=dict(mode="fast",cap="4.00",minutes=1,calls=10,gpt=False)
        self.mock=ctx.enter_context(patch.object(d.engine,"execute",return_value=[]))
    def prepare(self):
        self.desk.handle("prepare",self.input)
        r=self.desk.state()["review"]
        return dict(id=r["id"],confirm="LIVE 4.00")
    def test_no_order_on_prepare_or_unapproved(self):
        auth=self.prepare()
        self.assertFalse(self.desk.dispatch("confirm",dict(auth,id="stale"))["ok"])
        self.assertFalse(self.desk.dispatch("confirm",dict(auth,confirm="LIVE 4"))["ok"])
        self.assertTrue(self.desk.dispatch("stop",{})["ok"])
        self.assertFalse(self.desk.dispatch("confirm",auth)["ok"])
        self.mock.assert_not_called()
        self.assertFalse(self.api.created)
    def test_replay_and_stop_before_worker(self):
        auth=self.prepare()
        self.assertTrue(self.desk.dispatch("confirm",auth)["ok"])
        self.assertFalse(self.desk.dispatch("confirm",auth)["ok"])
        self.assertTrue(self.desk.dispatch("stop",{})["ok"])
        with self.assertRaises(d.trade.Halt):self.desk.handle("confirm",auth)
        self.mock.assert_not_called()
    def test_expired_on_worker_dequeue(self):
        auth=self.prepare()
        self.assertTrue(self.desk.dispatch("confirm",auth)["ok"])
        with patch("time.time",return_value=NOW+46):
            with self.assertRaises(d.trade.Halt):self.desk.handle("confirm",auth)
        self.mock.assert_not_called()
    def test_expired_in_engine(self):
        tickets=d.trade.plan([FAST],D(4))
        with patch.object(d.engine.markets,"refresh",side_effect=lambda a,q:q):
            session=d.engine._Session(self.api,self.db,Event(),lambda x:None,lambda x:None,None,NOW)
            session.checked=session.started
            with self.assertRaises(d.kalshi_api.Rejected):
                session.create(tickets[0].requests(NOW)[0])
        self.assertFalse(self.api.created)
    def test_recover_unknown_no_retries(self):
        payload=d.trade.plan([FAST],D(4))[0].requests(NOW)[0]
        self.db.execute("INSERT INTO orders(cid,ticket,status,created) VALUES(?,?,?,?)",
                       (payload["client_order_id"],json.dumps(payload),"unknown",NOW))
        self.desk.phase="recovery"
        self.assertFalse(self.desk.dispatch("prepare",self.input)["ok"])
        with patch.object(d.trade,"cleanup"),patch("time.time",return_value=NOW+100):
            self.desk.handle("recover",{})
            self.assertTrue(self.desk.state()["manual"])
            self.assertFalse(self.desk.dispatch("reviewed",{"confirm":"bad"})["ok"])
            self.desk.handle("reviewed",{"confirm":"CHECKED"})
        self.assertFalse(d.pending(self.db))
        self.assertFalse(self.api.created)
    def test_order_options_and_gpt_default(self):
        auth=self.prepare()
        self.assertTrue(self.desk.dispatch("confirm",auth)["ok"])
        self.desk.handle("confirm",auth)
        self.mock.assert_called_once()
        self.assertEqual(self.mock.call_args.kwargs["authorized_until"],NOW+45)
        self.assertIsNone(self.mock.call_args.args[-1])
        self.assertFalse(self.desk.dispatch("prepare",dict(self.input,gpt=True))["ok"])
    def test_secrets_never_sent_to_state(self):
        self.desk.phase="offline"
        fields={"key_id":"nonsecret-offline-placeholder","gpt_key":"not-a-key-placeholder"}
        with patch.object(d.gpt_api,"Judge"),patch.object(d.local_keys,"connect",return_value=self.api):
            self.desk.handle("connect",fields)
        for v in fields.values():
            self.assertNotIn(v,json.dumps(self.desk.state()))

if __name__ == "__main__":unittest.main()
