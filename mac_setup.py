"""Launch the checkout with automatic resumption blocked. No private API calls."""
from contextlib import ExitStack
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import daemon
import local_http


_BUSY = ("The existing dashboard may be active or awaiting recovery. "
         "Check Kalshi and your dashboard. Use Stop.command to stop it, then wait for idle.")
_UPDATE = ("The installed dashboard could not be matched to this checkout. "
           "Check Kalshi, stop the previous dashboard and wait for idle. "
           "From this folder run /bin/zsh -f Stop.command --unload, then reopen "
           "Open Dashboard and VS Code.command to reinstall via Start.command.")
_STOP = b"STOP\n"


def _regular(path):
    return stat.S_ISREG(path.lstat().st_mode)


def _same_release():
    """Compare the launch agent's dashboard and assets without executing its contents."""
    try:
        if not _regular(daemon.PLIST):
            return False
        spec = plistlib.loads(daemon.PLIST.read_bytes())
        app = Path(spec["WorkingDirectory"])
        if (spec["Label"] != daemon.LABEL or app.parent != daemon.ROOT
                or not app.name.startswith("app-") or app.is_symlink()
                or spec["ProgramArguments"][1:] !=
                ["-I", "-B", str(app / "dashboard.py"), "--background"]):
            return False
        return all(_regular(app / name) and _regular(daemon.SOURCE / name)
                   and (app / name).read_bytes() == (daemon.SOURCE / name).read_bytes()
                   for name in daemon.FILES)
    except (OSError, KeyError, ValueError, TypeError, plistlib.InvalidFileException):
        return False


def _prepare():
    daemon._private_root()
    with daemon._lock("launcher.lock"), ExitStack() as locks:
        # Exclude a cold worker until the marker has been flushed. A running
        # worker holds session.lock already, so only proceed if it reports idle.
        try:
            locks.enter_context(daemon._lock("session.lock"))
        except BlockingIOError:
            if not local_http.inactive(daemon.ROOT):
                raise daemon.ServiceError(_BUSY) from None
            if not daemon._loaded() or not _same_release():
                raise daemon.ServiceError(_UPDATE)
        daemon._write(daemon.ROOT / "STOP", _STOP)
        if daemon._loaded() and not _same_release():
            raise daemon.ServiceError(_UPDATE)


def _verify():
    with daemon._lock("launcher.lock"):
        if not daemon._loaded() or not local_http.inactive(daemon.ROOT):
            raise daemon.ServiceError("Idle startup could not be verified. If setup was canceled, "
                                      "reopen the launcher and type INSTALL. Otherwise check Kalshi.")
        if not _same_release():
            raise daemon.ServiceError(_UPDATE)
        marker = daemon.ROOT / "STOP"
        if not marker.exists() or not _regular(marker) or marker.read_bytes() != _STOP:
            raise daemon.ServiceError(_BUSY)


def setup():
    _prepare()
    print("Automatic resume blocked. Wait for verification before starting a new run.", flush=True)
    subprocess.run(["/bin/zsh", "-f", "./Open in VS Code.command"],
                   cwd=daemon.SOURCE, check=True)
    subprocess.run(["/bin/zsh", "-f", "./Start.command"],
                   cwd=daemon.SOURCE, check=True)
    _verify()
    print("Dashboard verified idle or offline. Installed files match this checkout. "
          "No trading was started by setup.")


if __name__ == "__main__":
    if sys.platform != "darwin" or os.getuid() == 0:
        sys.exit("Open the combined launcher on macOS as a regular user.")
    os.umask(0o077)
    try:
        setup()
    except daemon.ServiceError as exc:
        sys.exit(str(exc))
    except BlockingIOError:
        sys.exit("Another launcher is busy. Check the dashboard before trying again.")
    except (OSError, subprocess.SubprocessError):
        sys.exit("Setup incomplete. Check the messages above and verify trading status in Kalshi.")
