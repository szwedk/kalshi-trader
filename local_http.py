"""Per-launch loopback transport. Only the local controller handles trading state."""

import fcntl
import http.client
import json
import math
import os
import re
import secrets
import signal
import stat
import sys
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event


_ROOT = Path(__file__).resolve().parent
_ASSETS = {
    "/": ("index.html", "text/html"),
    "/index.html": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
_CSP = ("default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
        "object-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; font-src 'self'; worker-src 'none'")
_ACTION = re.compile(r"/api/([a-z][a-z0-9_-]{0,31})")
_JSON = re.compile(r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I)


def _asset(name):
    # Only names from _ASSETS are opened. Reject replacement links and devices.
    fd = os.open(_ROOT / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Dashboard assets must be regular files.")
        return stream.read()


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys.")
    return result


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Invalid JSON number.")
    return value


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, dispatch):
        self.dispatch = dispatch
        self.closing = Event()
        self.stop_requested = False
        self.token = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", 0), _Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.url = self.origin + "/#" + self.token

    def service_actions(self):
        if self.stop_requested:
            raise KeyboardInterrupt

    def handle_error(self, request, client_address):
        # Do not log request contents or exception tracebacks.
        pass

    def server_close(self):
        self.closing.set()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    # A slow native dialog must not block concurrent status reads. The timeout
    # applies to socket I/O only, never to the controller's execution time.
    timeout = 7

    def log_message(self, *args):
        pass

    def _reply(self, status, content, kind="application/json"):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler's default page may echo untrusted request data.
        if code == 501:
            code = 405
        error = (b'{"ok":false,"error":"Action unconfirmed. Check status before retrying."}'
                 if code >= 500 else b'{"ok":false,"error":"Request rejected."}')
        self._reply(code, error)

    def _accepted(self):
        # parse_request can normalize leading slashes. Require an exact target.
        if (self.request_version not in ("HTTP/1.0", "HTTP/1.1")
                or self.requestline != f"{self.command} {self.path} {self.request_version}"
                or self.headers.defects
                or any(k in self.headers for k in ("Transfer-Encoding", "Content-Encoding", "Expect"))):
            self.send_error(400)
            return False
        if (self.headers.get_all("Host") != [self.server.host]
                or self.headers.get_all("Origin", []) not in ([], [self.server.origin])
                or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["none"], ["same-origin"])):
            self.send_error(403)
            return False
        if self.command == "POST" and self.headers.get_all("Origin") != [self.server.origin]:
            self.send_error(403)
            return False
        return True

    def _authenticated(self):
        values = self.headers.get_all("Authorization", [])
        expected = ("Bearer " + self.server.token).encode("ascii")
        if len(values) != 1 or not secrets.compare_digest(values[0].encode("latin1"), expected):
            self.send_error(401)
            return False
        return True

    def _dispatch(self, action, body):
        if self.server.stop_requested or self.server.closing.is_set():
            return self.send_error(503)
        try:
            result = self.server.dispatch(action, body)
            if not isinstance(result, dict):
                raise ValueError("Unexpected controller response.")
            data = json.dumps(result, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except Exception:
            return self.send_error(500)
        self._reply(200, data)

    def do_GET(self):
        if not self._accepted():
            return
        if self.headers.get_all("Content-Length", []) not in ([], ["0"]):
            return self.send_error(400)
        if self.path == "/api/state":
            if self._authenticated():
                self._dispatch("state", {})
            return
        asset = _ASSETS.get(self.path)
        if asset is None:
            return self.send_error(404)
        try:
            data = _asset(asset[0])
        except (OSError, ValueError):
            return self.send_error(404)
        self._reply(200, data, asset[1])

    def do_POST(self):
        if not self._accepted() or not self._authenticated():
            return
        match = _ACTION.fullmatch(self.path)
        if not match or match[1] == "state":
            return self.send_error(404)
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or not _JSON.fullmatch(types[0]):
            return self.send_error(415)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            return self.send_error(400)
        count = int(lengths[0])
        if count > 2048:
            return self.send_error(413)
        try:
            raw = self.rfile.read(count)
            if len(raw) != count:
                return self.send_error(400)
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                              parse_constant=_finite, parse_float=_finite)
            if not isinstance(body, dict):
                return self.send_error(400)
        except (ValueError, RecursionError, OverflowError):
            return self.send_error(400)
        self._dispatch(match[1], body)


def build_server(dispatch):
    """Bind an ephemeral loopback port without opening a browser or starting a thread."""
    return _Server(dispatch)


_SESSION = ".dashboard-session"
_LOCAL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/#([A-Za-z0-9_-]{43})")


@contextmanager
def _private_dir(directory):
    fd = os.open(Path(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Use a private dashboard directory owned by the current user.")
        yield fd
    finally:
        os.close(fd)


def _same_file(folder, name, info):
    try:
        return os.path.samestat(info, os.stat(name, dir_fd=folder, follow_symlinks=False))
    except FileNotFoundError:
        return False


@contextmanager
def _marker(folder):
    # Never follow a link, open a device or block on a pipe in place of the file.
    info = os.stat(_SESSION, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Invalid dashboard session file.")
    fd = os.open(_SESSION, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        actual = os.fstat(fd)
        if (not os.path.samestat(actual, info) or actual.st_uid != os.geteuid()
                or stat.S_IMODE(actual.st_mode) != 0o600 or actual.st_nlink != 1):
            raise ValueError("Unsafe dashboard session file.")
        url = os.read(fd, 128).decode("ascii")
        match = _LOCAL.fullmatch(url)
        if not match or not 1024 <= int(match[1]) <= 65535:
            raise ValueError("Invalid local dashboard address.")
        yield fd, actual, url, int(match[1]), match[2]
    finally:
        os.close(fd)


def _running(fd):
    # The publishing process holds an exclusive lock until the URL is removed.
    # A crash releases the lock. Never send a stale token to a reused port.
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


@contextmanager
def _publish(server, directory):
    if directory is None:
        yield
        return
    with _private_dir(directory) as folder:
        try:
            with _marker(folder) as (old, info, *_):
                if _running(old) or not _same_file(folder, _SESSION, info):
                    raise RuntimeError("The local dashboard is already running.")
                os.unlink(_SESSION, dir_fd=folder)
        except FileNotFoundError:
            pass
        name = _SESSION + "." + secrets.token_hex(12)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=folder)
        info = os.fstat(fd)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            payload = server.url.encode("ascii")
            if os.write(fd, payload) != len(payload):
                raise OSError("Could not publish the local dashboard.")
            os.fsync(fd)
            # Publish the complete file without overwriting a racing publisher.
            os.link(name, _SESSION, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            os.unlink(name, dir_fd=folder)
            yield
        finally:
            try:
                for entry in (_SESSION, name):
                    if _same_file(folder, entry, info):
                        os.unlink(entry, dir_fd=folder)
            finally:
                os.close(fd)


def _open(url):
    # Select the native default browser instead of a BROWSER shell command.
    if sys.platform != "darwin":
        return False
    try:
        return bool(webbrowser.get("macosx").open(url, new=1))
    except Exception:
        return False


def _local_action(directory, *, stop=False, launch=False, idle=False):
    try:
        with _private_dir(directory) as folder, _marker(folder) as marker:
            fd, info, url, port, token = marker
            if not _running(fd) or not _same_file(folder, _SESSION, info):
                return False
            # A numeric loopback address and HTTPConnection avoid proxies, DNS
            # aliases, redirects and accidental forwarding of the bearer token.
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
            client.set_debuglevel(0)
            try:
                headers = {"Authorization": "Bearer " + token,
                           "Origin": f"http://127.0.0.1:{port}", "Accept": "application/json"}
                if stop:
                    headers["Content-Type"] = "application/json"
                    client.request("POST", "/api/stop", body=b"{}", headers=headers)
                else:
                    client.request("GET", "/api/state", headers=headers)
                response = client.getresponse()
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    return False
                size = int(response.getheader("Content-Length", "0"))
                if not 0 < size <= 2 * 1024 * 1024:
                    return False
                body = response.read(size)
                if len(body) != size:
                    return False
                result = json.loads(body.decode("utf-8"), object_pairs_hook=_object,
                                    parse_float=_finite, parse_constant=_finite)
            finally:
                client.close()
            if not isinstance(result, dict) or result.get("ok") is not True:
                return False
            if idle and result.get("phase") not in ("offline", "idle"):
                return False
            if not _running(fd) or not _same_file(folder, _SESSION, info):
                return False
            return _open(url) if launch else True
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, http.client.HTTPException):
        return False


def reopen(directory, *, open_browser=True) -> bool:
    """Verify the current local dashboard, then optionally open it on this Mac."""
    return _local_action(directory, launch=open_browser)


def emergency_stop(directory) -> bool:
    """Request a stop once. True confirms acknowledgement, not cancellation or exit."""
    return _local_action(directory, stop=True)


def inactive(directory) -> bool:
    """Report only a confirmed offline or idle controller, never an unreachable one."""
    return _local_action(directory, idle=True)


def serve(dispatch, shutdown, *, background=False, directory=None, ready=None):
    """Run on the Mac main thread. Release the controller on every exit path."""
    handlers = {}
    server = None
    stopping = False

    def interrupt(signum, frame):
        # A second signal must not interrupt marker cleanup or order shutdown.
        nonlocal stopping
        stopping = True
        if server is not None:
            server.stop_requested = True

    try:
        if sys.platform != "darwin":
            raise RuntimeError("Open the dashboard on macOS.")
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, interrupt)
        with build_server(dispatch) as server, _publish(server, directory):
            if not stopping and not background and not _open(server.url):
                raise RuntimeError("Could not open the local dashboard.")
            if not stopping and ready is not None:
                ready()
            if not stopping:
                server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            shutdown()
        finally:
            for sig, old in handlers.items():
                signal.signal(sig, old)
