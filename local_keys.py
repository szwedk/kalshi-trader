"""Mac-only key selection for the local dashboard. No I/O on import."""

import os
import re
import stat
import subprocess
import sys

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from kalshi_api import Client, InvalidResponse


_CHOOSE = 'POSIX path of (choose file with prompt "Select your Kalshi Ed25519 private key (PEM)")'
_UNLOCK = ('text returned of (display dialog "Enter the passphrase for the selected Kalshi key." '
           'default answer "" with hidden answer)')
_LIMIT = 16384


def _prompt(script: str) -> bytes:
    # Both scripts are constants. Neither paths nor secrets appear in argv.
    result = subprocess.run(
        ["/usr/bin/osascript", "-e", script], check=True, timeout=120,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    return result.stdout.removesuffix(b"\n")


def _read_pem(path: bytes) -> bytes:
    # Pin each directory while opening the next component. O_NOFOLLOW alone
    # on the file would still allow a symlink in a containing directory.
    parts = path.split(b"/")
    if parts[0] or len(parts) < 2 or any(p in (b"", b".", b"..") for p in parts[1:]):
        raise ValueError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = os.open("/", flags | os.O_DIRECTORY)
    try:
        for name in parts[1:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], flags, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        pem = stream.read(_LIMIT + 1)
    if not 0 < len(pem) <= _LIMIT:
        raise ValueError
    return pem


def _select_key() -> Ed25519PrivateKey:
    pem = _read_pem(_prompt(_CHOOSE))
    password = _prompt(_UNLOCK) if b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in pem else None
    key = load_pem_private_key(pem, password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise InvalidResponse("Select an Ed25519 private key.")
    return key


def connect(key_id: str) -> Client:
    """Load a key using native dialogs, then verify the key ID and trading scopes."""
    if sys.platform != "darwin":
        raise InvalidResponse("Open the dashboard on your Mac to select a Kalshi key.")
    if not isinstance(key_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key_id.strip()):
        raise InvalidResponse("Invalid Kalshi key ID format.")
    try:
        key = _select_key()
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, UnsupportedAlgorithm):
        raise InvalidResponse("Key selection canceled or the selected PEM could not be unlocked.") from None
    try:
        client = Client(key_id.strip(), key)
        client.get("/api_keys")
    except (OSError, ValueError):
        raise InvalidResponse("Could not verify the Kalshi key.") from None
    return client
