"""Mac-only, per-login dashboard service. This module never starts trading.

Start.command checks 'open' before setup and uses 'start' after approval.
Stop.command persists STOP and requests cancellation without closing the UI.
Run ./Stop.command --unload from the extracted folder to also remove login
startup after the controller confirms it is idle. Start.command can reinstall.
"""

import fcntl
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import time


SOURCE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(SOURCE))

import local_http


ROOT = Path.home() / "Library" / "Application Support" / "Kalshi-Trader"
LABEL = "local.kalshi-trader.dashboard"
PLIST = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
SERVICE = DOMAIN + "/" + LABEL
FILES = (
    "dashboard.py", "engine.py", "trade.py", "account_feed.py", "scan_feed.py",
    "markets.py", "gpt_api.py", "pulse.py", "local_http.py", "vault.py",
    "local_keys.py", "kalshi_api.py", "fills.py", "continuous.py", "budget.py",
    "daemon.py", "app.js", "index.html", "style.css",
)


class ServiceError(RuntimeError):
    pass


def _private_root():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = ROOT.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ServiceError("Unsafe service directory.")
    ROOT.chmod(0o700)


def _write(path, data):
    # Replace, never follow, an existing file. Flush STOP before contacting HTTP.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        os.fchmod(out.fileno(), 0o600)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _lock(name):
    fd = os.open(ROOT / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stream = os.fdopen(fd, "r+b")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ServiceError("Unsafe service lock.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except BaseException:
        stream.close()
        raise


def _launch(*args):
    return subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          timeout=30, check=False)


def _loaded():
    status = _launch("print", SERVICE)
    if status.returncode == 0:
        return True
    if status.returncode == 113 or b"Could not find service" in status.stderr:
        return False
    raise ServiceError("Cannot check the login service. Open Terminal as the logged-in Mac user.")


def _install():
    # LaunchAgents must never depend on the original Downloads folder.
    # Each service registration gets a new private, self-contained release.
    PLIST.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if PLIST.parent.is_symlink() or PLIST.parent.stat().st_uid != os.getuid():
        raise ServiceError("Unsafe LaunchAgents directory.")
    if any((SOURCE / name).is_symlink() or not (SOURCE / name).is_file() for name in FILES):
        raise ServiceError("Extract the complete Kalshi-Trader folder before starting.")
    release = Path(tempfile.mkdtemp(dir=ROOT, prefix="app-"))
    for name in FILES:
        data = (SOURCE / name).read_bytes()
        if name.endswith(".py"):
            compile(data, name, "exec")
        (release / name).write_bytes(data)
        (release / name).chmod(0o600)
    # Keep the venv executable path intact. Resolving its symlink loses isolation.
    job = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-I", "-B", str(release / "dashboard.py"), "--background"],
        "WorkingDirectory": str(release),
        "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
        "LimitLoadToSessionType": "Aqua", "Umask": 0o077,
        "ThrottleInterval": 30, "ExitTimeOut": 120,
    }
    _write(PLIST, plistlib.dumps(job))


def _open():
    if local_http.reopen(ROOT):
        print("Dashboard opened. Existing settings are unchanged.")
        return True
    return False


def start(install):
    """Return 3 only when a new installation is needed. Never replace a loaded app."""
    _private_root()
    with _lock("launcher.lock"):
        if _open():
            return 0
        if _loaded():
            # Without -k kickstart never kills a running instance.
            _launch("kickstart", SERVICE)
        else:
            with _lock("session.lock"):
                if not install:
                    return 3
                if sys.prefix == sys.base_prefix or Path(sys.prefix).parent != ROOT:
                    raise ServiceError("Use the private runtime from Start.command.")
                _install()
            if _launch("bootstrap", DOMAIN, str(PLIST)).returncode != 0:
                raise ServiceError("Login startup unavailable. Check System Settings > Login Items, then reopen Start.command.")
        for _ in range(40):
            if _open():
                return 0
            time.sleep(0.25)
        raise ServiceError("Dashboard did not respond. Reopen Start.command or use Stop.command to stop trading.")


def stop(unload=False):
    """Persist the stop first. Only an idle service may be unloaded."""
    _private_root()
    _write(ROOT / "STOP", b"STOP\n")
    confirmed = local_http.emergency_stop(ROOT)
    print("Stop saved." + (" Controller notified." if confirmed else " Controller did not confirm."))
    print("Verify open orders and positions in Kalshi. Fills cannot be canceled.")
    if not unload:
        return 0 if confirmed else 1
    with _lock("launcher.lock"):
        if _loaded():
            if not confirmed or not local_http.inactive(ROOT):
                raise ServiceError("Service left running for cleanup. Wait for idle and retry Stop.command --unload.")
            if _launch("bootout", SERVICE).returncode != 0:
                raise ServiceError("The service did not confirm unload. Check Login Items.")
        else:
            # A manually started dashboard can still hold the trading journal.
            with _lock("session.lock"):
                pass
        PLIST.unlink(missing_ok=True)
    print("Dashboard login startup removed. Account records and the stop marker are preserved.")
    return 0


def main():
    if sys.platform != "darwin" or os.getuid() == 0:
        raise ServiceError("Open Start.command or Stop.command as a regular Mac user.")
    os.umask(0o077)
    action = sys.argv[1:]
    if action in (["start"], ["open"]):
        return start(action == ["start"])
    if action in (["stop"], ["unload"]):
        return stop(action == ["unload"])
    raise ServiceError("Use Start.command or Stop.command.")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ServiceError as exc:
        sys.exit(str(exc))
    except BlockingIOError:
        sys.exit("Another dashboard or launcher is busy. No restart attempted.")
    except (OSError, subprocess.SubprocessError, SyntaxError):
        sys.exit("Mac service change unconfirmed. Check the dashboard and Kalshi directly.")
