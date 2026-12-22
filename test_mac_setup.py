"""Offline launch checks using throwaway locks, files and fake services."""
from contextlib import ExitStack, redirect_stdout
import io
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import daemon
import local_http
import mac_setup


class IdleSetupTests(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        folder = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        self.root = folder / "private root"
        self.marker = self.root / "STOP"
        ctx.enter_context(patch.object(daemon, "ROOT", self.root))
        ctx.enter_context(patch.object(daemon, "PLIST", folder / "LaunchAgents" / "test.plist"))
        ctx.enter_context(redirect_stdout(io.StringIO()))
        self.loaded = ctx.enter_context(patch.object(daemon, "_loaded", return_value=False))
        self.idle = ctx.enter_context(patch.object(local_http, "inactive", return_value=True))
        self.run = ctx.enter_context(patch.object(subprocess, "run"))
        ctx.enter_context(patch.object(local_http, "_local_action", side_effect=AssertionError))
        daemon._private_root()

    def installed(self):
        daemon._install()
        self.loaded.return_value = True
        return Path(plistlib.loads(daemon.PLIST.read_bytes())["WorkingDirectory"])

    def test_cold_setup_blocks_resume_before_opening_either_app(self):
        def command(args, **kwargs):
            self.assertTrue(kwargs["check"])
            self.assertEqual(self.marker.read_bytes(), b"STOP\n")
            with daemon._lock("launcher.lock"), daemon._lock("session.lock"):
                if args[-1] == "./Start.command":
                    self.installed()
        self.run.side_effect = command
        mac_setup.setup()
        self.assertEqual([c.args[0][-1] for c in self.run.call_args_list],
                         ["./Open in VS Code.command", "./Start.command"])
        self.idle.assert_called_once_with(self.root)

    def test_marker_write_holds_both_locks(self):
        def check_locks(path, data):
            for name in ("launcher.lock", "session.lock"):
                with self.assertRaises(BlockingIOError):
                    daemon._lock(name)
        with patch.object(daemon, "_write", side_effect=check_locks) as write:
            mac_setup._prepare()
            write.assert_called_once_with(self.marker, b"STOP\n")

    def test_busy_or_unreachable_does_not_stop_existing_worker(self):
        self.installed()
        self.idle.return_value = False
        with daemon._lock("session.lock"), self.assertRaises(daemon.ServiceError):
            mac_setup.setup()
        self.assertFalse(self.marker.exists())
        self.run.assert_not_called()

    def test_running_idle_rechecked_after_opening(self):
        self.installed()
        with daemon._lock("session.lock"):
            mac_setup.setup()
        self.assertEqual(self.idle.call_count, 2)
        self.assertTrue(self.marker.exists())

    def test_stale_service_rejected_before_launch(self):
        app = self.installed()
        (app / "app.js").write_text("earlier release")
        with self.assertRaisesRegex(daemon.ServiceError, "--unload"):
            mac_setup.setup()
        self.assertTrue(self.marker.exists())
        self.run.assert_not_called()

    def test_missing_install_or_unconfirmed_status_is_not_success(self):
        with self.assertRaises(daemon.ServiceError):
            mac_setup.setup()
        self.installed()
        self.idle.return_value = False
        with self.assertRaises(daemon.ServiceError):
            mac_setup._verify()

    def test_missing_stop_or_changed_app_blocks_verification(self):
        app = self.installed()
        with self.assertRaises(daemon.ServiceError):
            mac_setup._verify()
        self.marker.write_bytes(b"STOP\n")
        (app / "dashboard.py").write_text("other version")
        with self.assertRaisesRegex(daemon.ServiceError, "--unload"):
            mac_setup._verify()

    def test_failed_editor_does_not_start_service(self):
        self.run.side_effect = subprocess.CalledProcessError(1,"editor")
        with self.assertRaises(subprocess.CalledProcessError):
            mac_setup.setup()
        self.assertEqual(self.run.call_count, 1)
        self.assertTrue(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
