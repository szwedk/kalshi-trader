"""LaunchAgent, unattended and stop integration checks. No actual login services."""
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
import threading
import time
import unittest
from unittest.mock import patch, Mock

import daemon
import dashboard
import budget
import continuous
import trade
from test_continuous import OfflineAPI
from test_trader import FAST, CAP


class ServiceTests(unittest.TestCase):
    def setUp(self):
        s=ExitStack()
        self.addCleanup(s.close)
        base=Path(s.enter_context(tempfile.TemporaryDirectory()))
        self.root=base/'App'
        self.plist=base/'LaunchAgents'/'local.test.plist'
        s.enter_context(redirect_stdout(io.StringIO()))
        s.enter_context(patch.object(daemon,'ROOT',self.root))
        s.enter_context(patch.object(daemon,'PLIST',self.plist))
        self.launch=s.enter_context(patch.object(daemon,'_launch'))
        self.launch.return_value=Mock(returncode=0)
        self.web=s.enter_context(patch.object(daemon,'local_http'))
        self.web.reopen.return_value=False
        self.web.emergency_stop.return_value=True
        s.enter_context(patch.object(sys,"prefix",str(self.root/"private-python")))
        self.clock=s.enter_context(patch.object(daemon.time,'sleep'))

    def test_setup_needs_consent(self):
        self.launch.return_value=Mock(returncode=113)
        self.assertEqual(daemon.start(False),3)
        self.assertFalse(self.plist.exists())

    def test_launchd_install_and_manifest(self):
        self.launch.side_effect=[Mock(returncode=113),Mock(returncode=0)]
        self.web.reopen.side_effect=[False,True]
        self.assertEqual(daemon.start(True),0)
        spec=plistlib.loads(self.plist.read_bytes())
        self.assertEqual(spec['ProgramArguments'][1:3],['-I','-B'])
        self.assertEqual(spec['ProgramArguments'][-1],"--background")
        self.assertTrue(spec['RunAtLoad'])
        self.assertEqual(spec['KeepAlive'],{'SuccessfulExit':False})
        release=Path(spec["WorkingDirectory"])
        self.assertEqual(release.parent,self.root)
        self.assertEqual({f.name for f in release.iterdir()},set(daemon.FILES))
        self.assertNotIn("EnvironmentVariables",spec)
        self.assertEqual(os.stat(self.plist).st_mode & 0o777,0o600)
        self.launch.assert_called_with("bootstrap",daemon.DOMAIN,str(self.plist))

    def test_does_not_overwrite_or_reset_on_reopen(self):
        daemon._private_root()
        continuous.persist_stop(self.root)
        self.web.reopen.return_value=True
        self.assertEqual(daemon.start(True),0)
        self.assertTrue(continuous.stopped(self.root))
        self.launch.assert_not_called()

    def test_stop_without_browser(self):
        self.web.emergency_stop.return_value=False
        self.assertEqual(daemon.stop(),1)
        self.assertTrue(continuous.stopped(self.root))

    def test_refuses_unload_during_cleanup(self):
        self.web.inactive.return_value=False
        with self.assertRaises(daemon.ServiceError):
            daemon.stop(unload=True)
        self.assertTrue(continuous.stopped(self.root))
        self.launch.assert_called_once_with("print",daemon.SERVICE)

    def test_unload_keeps_stop(self):
        daemon._private_root()
        daemon._install()
        self.web.inactive.return_value=True
        self.assertEqual(daemon.stop(unload=True),0)
        self.launch.assert_called_with("bootout",daemon.SERVICE)
        self.assertTrue(continuous.stopped(self.root))
        self.assertFalse(self.plist.exists())


class DashboardRun(unittest.TestCase):
    def setUp(self):
        st=ExitStack()
        self.addCleanup(st.close)
        self.root=Path(st.enter_context(tempfile.TemporaryDirectory()))
        self.db=st.enter_context(trade.journal(self.root))
        st.enter_context(patch.object(threading.Thread,'start'))
        self.api=OfflineAPI()
        self.vault=st.enter_context(patch.object(continuous,'vault'))
        self.vault.load.return_value=self.api
        self.ledger=budget.Budget(self.db)

    def authorize(self):
        self.ledger.start(CAP,"both",True,continuous.fingerprint(self.api))

    def test_stopped_service_cannot_auto_trade(self):
        self.authorize()
        continuous.persist_stop(self.root)
        d=dashboard.Desk(self.db,self.root)
        self.assertFalse(d.auto)
        self.assertEqual(d.phase,"offline")
        self.assertFalse(d.budget.state()["active"])
        self.vault.load.assert_not_called()

    def test_crash_reserve_blocks_automatic_login(self):
        self.authorize()
        self.ledger.reserve((trade.Ticket(FAST,1,30),))
        d=dashboard.Desk(self.db,self.root)
        self.assertEqual(d.phase,"offline")
        self.assertFalse(d.budget.state()["active"])
        self.assertEqual(d.budget.state()["reserved"],"1.02")

    def test_clean_restart_same_limit_stop_before_restore(self):
        self.authorize()
        self.ledger.reserve((trade.Ticket(FAST,1,30),))
        self.ledger.finish([])
        d=dashboard.Desk(self.db,self.root)
        self.assertTrue(d.auto)
        self.assertEqual(d.phase,"resuming")
        self.assertEqual(d.campaign["cycles"],1)
        self.assertNotIn("account",d.campaign)
        self.assertTrue(d.dispatch("stop",{})["ok"])
        d.handle(*d.commands.get_nowait())
        self.vault.load.assert_not_called()
        self.assertFalse(d.budget.state()["active"])

    def test_start_exactly_once_stop_before_any_submission(self):
        d=dashboard.Desk(self.db,self.root)
        d.api=self.api
        d.account=dict(orders=[],positions=[])
        d.account_time=time.time()
        d.phase="idle"
        req=dict(nonce=d.state()["nonce"],cap="5",mode="both",resume=False,recycle=False)
        for cap in ("", "50.01", "1.02","NaN"):
            self.assertFalse(d.dispatch('start',dict(req,cap=cap))['ok'])
        self.assertTrue(d.dispatch('start',req)['ok'])
        self.assertFalse(d.dispatch('start',req)['ok'])
        d.last_seen=time.monotonic()-100
        with patch.object(d.quit,"wait",side_effect=[False,True]):
            d.watchdog()
        self.assertFalse(d.stop.is_set())
        self.assertTrue(d.dispatch('stop',{})['ok'])
        d.handle(*d.commands.get_nowait())
        self.assertFalse(d.dispatch('start',req)['ok'])
        self.assertTrue(continuous.stopped(self.root))
        self.assertFalse(self.api.created)
        self.vault.save.assert_not_called()


if __name__=="__main__":
    unittest.main()
