"""Loopback-only transport tests. No GUI, trading controller, keys or network services."""

import contextlib
import http.client
import io
import json
import os
import signal
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import local_http as transport


class BrowserHTTP(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for file in ("index.html", "app.js", "style.css", "private.txt"):
            (self.root / file).write_text("fixture " + file)
        assets = patch.object(transport, "_ROOT", self.root)
        assets.start()
        self.addCleanup(assets.stop)
        self.dispatch = Mock(return_value={"ok": True})
        self.server = transport.build_server(self.dispatch)
        self.addCleanup(self.server.server_close)
        self.worker = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.auth = ("Authorization", "Bearer " + self.server.token)
        self.origin = ("Origin", self.server.origin)
        self.json = ("Content-Type", "application/json")
        self.post = (self.auth, self.origin, self.json)

    def request(self, path, headers=(), method="GET", body=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", self.server.host)
            for name, value in headers:
                conn.putheader(name, value)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_ephemeral_session_and_assets(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertRegex(self.server.url, r"^http://127\.0\.0\.1:[0-9]+/#[A-Za-z0-9_-]{43}$")
        with transport.build_server(self.dispatch) as second:
            self.assertNotEqual(second.token, self.server.token)
        for path in ("/", "/index.html", "/style.css", "/app.js"):
            status, headers, raw = self.request(path)
            self.assertEqual(status, 200)
            self.assertEqual(raw, b"fixture " + (path[1:] or "index.html").encode())
            self.assertNotIn(self.server.token, raw.decode())
            self.assertIn("no-store", headers["Cache-Control"])
            self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.dispatch.assert_not_called()

    def test_only_exact_assets_and_actions(self):
        for path in ("/private.txt", "/app.js?debug", "/../private.txt", "/api/state?key=x",
                     "/api/path/other", "/%2E%2Fapp.js", "//app.js"):
            self.assertGreaterEqual(self.request(path, (self.auth,))[0], 400)
        for path in ("/api/state", "/api/a/b", "/api/a?x=1", "/api/../connect",
                     "/api/a%2Fb", "/api/", "/api/A"):
            self.assertGreaterEqual(self.request(path, self.post, "POST", b"{}")[0], 400)
        (self.root / "app.js").unlink()
        (self.root / "app.js").symlink_to(self.root / "private.txt")
        self.assertEqual(self.request("/app.js")[0], 404)
        self.dispatch.assert_not_called()

    def test_read_state_and_post(self):
        status, headers, raw = self.request("/api/state", (self.auth,))
        self.assertEqual((status, json.loads(raw)), (200, {"ok": True}))
        self.assertIn("no-store", headers["Cache-Control"])
        self.dispatch.assert_called_once_with("state", {})
        raw = b'{"limit":10, "settings":{"mode":"manual"}}'
        headers = (self.auth, self.origin, ("Content-Type", "application/json; charset=utf-8"))
        self.assertEqual(self.request("/api/preview", headers, "POST", raw)[0], 200)
        self.dispatch.assert_called_with("preview", json.loads(raw))

    def test_host_token_origin_and_cors(self):
        for extra in ((), (("Authorization", "Bearer wrong"),), (self.auth, self.auth),
                      (self.auth, ("Host", self.server.host)),
                      (self.auth, ("Origin", "https://example.org")),
                      (self.auth, ("Sec-Fetch-Site", "cross-site"))):
            self.assertIn(self.request("/api/state", extra)[0], (401, 403))
        for fields in ((self.auth, self.json), (self.origin, self.json),
                       (self.auth, self.json, ("Origin", "null")), self.post + (self.origin,)):
            self.assertIn(self.request("/api/connect", fields, "POST", b"{}")[0], (401, 403))
        status, headers, _ = self.request("/api/connect", self.post, "OPTIONS")
        self.assertEqual(status, 405)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.dispatch.assert_not_called()

    def test_strict_json_and_limits(self):
        for body in (b"", b"null", b"[]", b"\xff", b'{"x":NaN}', b'{"x":1e999}',
                     b'{"x": {"k":1,"k":2}}', b'{}' + b' ' * 2047):
            self.assertIn(self.request("/api/connect", self.post, "POST", body)[0], (400, 413))
        for extra in ((self.json,), (("Content-Length", "2"),), (("Transfer-Encoding", "chunked"),)):
            self.assertIn(self.request("/api/connect", self.post + extra, "POST", b"{}")[0],
                          (400, 415))
        self.dispatch.assert_not_called()
        self.assertEqual(self.request("/api/connect", self.post, "POST", b"{}"+b" "*2046)[0], 200)

    def test_sanitized_failures_and_no_logging(self):
        stream = io.StringIO()
        self.dispatch.side_effect = RuntimeError("sensitive details")
        with contextlib.redirect_stderr(stream), contextlib.redirect_stdout(stream):
            status, _, raw = self.request("/api/state", (self.auth,))
            self.assertEqual(status, 500)
            self.assertNotIn(b"sensitive details", raw)
            self.assertNotIn(self.server.token.encode(), raw)
            self.assertFalse(json.loads(raw)["ok"])
            self.request("/missing")
        self.assertEqual(stream.getvalue(), "")

    def test_status_not_blocked_by_native_dialog(self):
        entered, release = threading.Event(), threading.Event()

        def route(action, body):
            if action == "connect":
                entered.set()
                release.wait(2)
            return {"ok": True}

        self.dispatch.side_effect = route
        dialog = threading.Thread(target=self.request, args=("/api/connect", self.post, "POST", b"{}"))
        dialog.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(self.request("/api/state", (self.auth,))[0], 200)
            self.assertTrue(dialog.is_alive())
        finally:
            release.set()
            dialog.join(2)

    def test_marker_ownership_access_and_acknowledgement(self):
        filename = self.root / transport._SESSION
        self.assertFalse(transport.reopen(self.root, open_browser=False))
        with transport._publish(self.server, self.root):
            self.assertEqual(stat.S_IMODE(filename.stat().st_mode), 0o600)
            self.assertEqual(filename.stat().st_uid, os.geteuid())
            self.assertEqual(filename.stat().st_nlink, 1)
            self.assertEqual(filename.read_text(), self.server.url)
            self.assertTrue(transport.reopen(self.root, open_browser=False))
            self.dispatch.assert_called_once_with("state", {})
            with patch.object(transport.sys, "platform", "darwin"), \
                    patch.object(transport.webbrowser, "get") as browser:
                self.assertTrue(transport.reopen(self.root))
                browser.return_value.open.assert_called_once_with(self.server.url, new=1)
            self.assertTrue(transport.emergency_stop(self.root))
            self.dispatch.assert_called_with("stop", {})
            for phase in ("preparing", "running", "stopping", "recovery", "offline", "idle"):
                self.dispatch.return_value = dict(ok=True, phase=phase)
                self.assertEqual(transport.inactive(self.root), phase in ("idle", "offline"))
            self.dispatch.return_value = {"ok": False}
            with patch.object(transport, "_open") as browser:
                self.assertFalse(transport.reopen(self.root))
                browser.assert_not_called()
            self.assertFalse(transport.emergency_stop(self.root))
        self.assertFalse(filename.exists())
        self.assertFalse(transport.inactive(self.root))
        self.assertFalse(transport.emergency_stop(self.root))

    def test_stale_session_and_concurrent_publishers(self):
        filename = self.root / transport._SESSION
        filename.write_text(self.server.url)
        filename.chmod(0o600)
        # A prior process could have died before removing its URL.
        self.assertFalse(transport.reopen(self.root, open_browser=False))
        self.dispatch.assert_not_called()
        with transport._publish(self.server, self.root):
            with transport.build_server(self.dispatch) as second, self.assertRaises(RuntimeError):
                with transport._publish(second, self.root):
                    self.fail("Replaced an active dashboard.")
            self.assertTrue(transport.reopen(self.root, open_browser=False))
            filename.unlink()
            filename.write_text("replacement")
        self.assertEqual(filename.read_text(), "replacement")

    def test_marker_errors_do_not_send_any_request(self):
        filename = self.root / transport._SESSION
        bad_urls = ("https://example.org/", self.server.url.replace("127.0.0.1", "localhost"),
                    self.server.url.replace("127.0.0.1", "127.0.0.1@example.org"),
                    self.server.url.replace("127.0.0.1", "127.0.0.2"), self.server.url + "\n",
                    self.server.url.replace("/#", "/?key="), self.server.url[:-1])
        with transport._publish(self.server, self.root), \
                patch.object(http.client, "HTTPConnection") as connection:
            for url in bad_urls:
                filename.write_text(url)
                self.assertFalse(transport.reopen(self.root, open_browser=False))
                self.assertFalse(transport.emergency_stop(self.root))
            filename.write_text(self.server.url)
            filename.chmod(0o644)
            self.assertFalse(transport.inactive(self.root))
            filename.chmod(0o600)
            os.link(filename, self.root / "link")
            self.assertFalse(transport.emergency_stop(self.root))
            connection.assert_not_called()

    def test_marker_directory_and_symlink_guards(self):
        filename = self.root / transport._SESSION
        filename.symlink_to(self.root / "private.txt")
        with self.assertRaises(ValueError), transport._publish(self.server, self.root):
            self.fail("Symlink was followed.")
        self.assertFalse(transport.emergency_stop(self.root))
        self.assertEqual((self.root / "private.txt").read_text(), "fixture private.txt")
        self.assertTrue(filename.is_symlink())
        filename.unlink()
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError), transport._publish(self.server, link):
            self.fail("Directory symlink was followed.")
        self.root.chmod(0o755)
        try:
            with self.assertRaises(ValueError), transport._publish(self.server, self.root):
                self.fail("Used a shared directory.")
        finally:
            self.root.chmod(0o700)

    def test_replaced_marker_during_health_check_never_launches_browser(self):
        def move_marker(action, body):
            (self.root / transport._SESSION).unlink()
            return {"ok": True}

        self.dispatch.side_effect = move_marker
        with transport._publish(self.server, self.root), patch.object(transport, "_open") as browser:
            self.assertFalse(transport.reopen(self.root))
            browser.assert_not_called()


class Shutdown(unittest.TestCase):
    def test_controller_cannot_resume_when_http_publication_fails(self):
        ready, shutdown = Mock(), Mock()
        with patch.object(transport.sys, "platform", "darwin"), \
                patch.object(transport, "_publish", side_effect=OSError("no marker")):
            with self.assertRaises(OSError):
                transport.serve(Mock(), shutdown, background=True, ready=ready)
        ready.assert_not_called()
        shutdown.assert_called_once_with()

    def test_background_serves_without_browser_and_cleans_up_on_signals(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(transport.sys, "platform", "darwin"), \
                patch.object(transport.webbrowser, "get") as get:
            filename = Path(directory) / transport._SESSION
            result = []
            callback = Mock()

            def check():
                # Let the main test thread run the real HTTP loop and signal handlers.
                for _ in range(150):
                    if transport.reopen(directory, open_browser=False):
                        result.append(True)
                        break
                    threading.Event().wait(.01)
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)

            worker = threading.Thread(target=check, daemon=True)
            worker.start()
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                transport.serve(Mock(return_value={"ok": True}), callback,
                                background=True, directory=directory)
            worker.join(2)
            self.assertEqual(result, [True])
            self.assertFalse(filename.exists())
            self.assertEqual(stream.getvalue(), "")
            get.assert_not_called()
            callback.assert_called_once_with()

    def test_signal_closes_server_and_calls_shutdown_once(self):
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            callback = Mock()
            original = signal.getsignal(sig)
            with patch.object(transport.sys, "platform", "darwin"), \
                    patch.object(transport.webbrowser, "get") as get, \
                    patch.object(transport._Server, "serve_forever",
                                 side_effect=lambda **kw: signal.getsignal(sig)(sig, None)):
                transport.serve(Mock(), callback)
            get.return_value.open.assert_called_once()
            callback.assert_called_once_with()
            self.assertEqual(signal.getsignal(sig), original)


if __name__ == "__main__":
    unittest.main()
