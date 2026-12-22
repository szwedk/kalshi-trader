"""Offline tests with temporary generated keys and no GUI or network access."""

import io
import os
import socket
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

sys.path.append(str(Path(__file__).resolve().parent))
import kalshi_api
import local_keys


KEY_ID = "offline-key-id"
PASSWORD = "  private test passphrase π  ".encode()


class LocalKeysTests(unittest.TestCase):
    def mock(self, obj, attr, **kwargs):
        p = patch.object(obj, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        self.mock(socket, "create_connection", side_effect=AssertionError("Network disabled"))
        self.mock(socket.socket, "connect", side_effect=AssertionError("Network disabled"))
        self.dialog = self.mock(subprocess, "run", autospec=True)
        self.request = self.mock(kalshi_api.Client, "_request", autospec=True)
        self.request.return_value = {"api_keys": [{
            "api_key_id": KEY_ID, "key_type": "ed25519", "scopes": ["read", "write::trade"]
        }]}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.path = self.folder / 'private "test" key.pem'
        self.key = ed25519.Ed25519PrivateKey.generate()
        self.mock(sys, "platform", new="darwin")
        self.mock(sys, "stdin", new=None)

    def choose(self, path, *extra):
        self.dialog.side_effect = [
            subprocess.CompletedProcess([], 0, os.fsencode(path) + b"\n"), *extra
        ]

    def save(self, key, encrypted=False):
        enc = ser.BestAvailableEncryption(PASSWORD) if encrypted else ser.NoEncryption()
        self.path.write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, enc))

    def rejected(self, key_id=KEY_ID):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                local_keys.connect(key_id)
            except kalshi_api.InvalidResponse:
                detail = traceback.format_exc()
            else:
                self.fail("Expected a safe connection failure")
        self.assertEqual(output.getvalue(), "")
        for private in (str(self.path), KEY_ID, PASSWORD.decode(), "BEGIN PRIVATE KEY"):
            self.assertNotIn(private, detail)

    def test_plain_and_encrypted_selection(self):
        for encrypted in (False, True):
            with self.subTest(encrypted=encrypted):
                self.dialog.reset_mock()
                self.request.reset_mock()
                self.save(self.key, encrypted)
                self.choose(self.path, subprocess.CompletedProcess([], 0, PASSWORD + b"\n"))
                client = local_keys.connect(" " + KEY_ID + " ")
                self.request.assert_called_once_with(client, "GET", "/api_keys", query={})
                self.assertTrue(client._verified)
                self.key.public_key().verify(client._key.sign(b"test"), b"test")
                self.assertEqual(self.dialog.call_count, 2 if encrypted else 1)
                self.assertIn("choose file", self.dialog.call_args_list[0].args[0][2])
                if encrypted:
                    self.assertIn("with hidden answer", self.dialog.call_args.args[0][2])
                for call in self.dialog.call_args_list:
                    self.assertEqual(call.args[0][:2], ["/usr/bin/osascript", "-e"])
                    self.assertTrue(call.kwargs["check"])
                    self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)
                    self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                    self.assertEqual(call.kwargs["stdout"], subprocess.PIPE)
                    self.assertNotIn(KEY_ID, str(call))
                    self.assertNotIn(str(self.path), str(call))
                    self.assertNotIn("private test passphrase", str(call))

    def test_platform_and_id_checked_before_dialog(self):
        for invalid in (None, 3, "", "short", "../not-valid", "a" * 129):
            self.rejected(invalid)
        with patch.object(sys, "platform", "linux"):
            self.rejected()
        self.dialog.assert_not_called()
        self.request.assert_not_called()

    def test_bad_selection_never_authenticates(self):
        self.save(self.key)
        link = self.folder / "link"
        link.symlink_to(self.path)
        parent_link = self.folder / "parent-link"
        parent_link.symlink_to(self.folder, target_is_directory=True)
        fifo = self.folder / "pipe"
        os.mkfifo(fifo)
        for path in (link, parent_link / self.path.name, fifo, self.folder,
                     self.folder / "absent", "relative.pem", ""):
            self.choose(path)
            self.rejected()
        for data in (b"", b"not a key", self.path.read_bytes() + b" " * 16384):
            self.path.write_bytes(data)
            self.choose(self.path)
            self.rejected()
        self.save(x25519.X25519PrivateKey.generate())
        self.choose(self.path)
        self.rejected()
        self.request.assert_not_called()

    def test_cancellation_timeout_and_bad_password(self):
        self.save(self.key, encrypted=True)
        self.dialog.side_effect = subprocess.CalledProcessError(1, str(self.path), stderr=PASSWORD)
        self.rejected()
        self.choose(self.path, subprocess.TimeoutExpired(str(self.path), 120, output=PASSWORD))
        self.rejected()
        self.choose(self.path, subprocess.CompletedProcess([], 0, b"wrong\n"))
        self.rejected()
        self.request.assert_not_called()

    def test_account_scope_and_verification_failure(self):
        self.save(self.key)
        self.request.return_value["api_keys"][0]["scopes"].append("write::transfer")
        self.choose(self.path)
        self.rejected()
        self.request.assert_called_once()
        self.request.reset_mock()
        self.request.side_effect = OSError(str(self.path))
        self.choose(self.path)
        self.rejected()
        self.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
