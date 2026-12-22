"""Opt-in, local login Keychain item for the Mac user's Kalshi signing key."""

import ctypes as c
import hmac
import os
import pwd
import re
import sys
import threading
from contextlib import contextmanager

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from kalshi_api import Client, InvalidResponse


_LOCK = threading.Lock()
_SERVICE, _ACCOUNT = b"Kalshi-Trader.local.login.v1", b"primary-ed25519"
_ITEM = (len(_SERVICE), _SERVICE, len(_ACCOUNT), _ACCOUNT)
_MISSING, _DUPLICATE = -25300, -25299
_ERROR = "Login Keychain unavailable or access denied. Reconnect manually on your Mac."
_REF, _U32 = c.c_void_p, c.c_uint32


def _libraries():
    security = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
    core = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    core.CFRelease.argtypes, core.CFRelease.restype = [_REF], None
    ref_out, int_out = c.POINTER(_REF), c.POINTER(_U32)
    item = [_REF, _U32, c.c_char_p, _U32, c.c_char_p]
    for name, args in (
        ("SecKeychainGetUserInteractionAllowed", [c.POINTER(c.c_ubyte)]),
        ("SecKeychainSetUserInteractionAllowed", [c.c_ubyte]),
        ("SecKeychainOpen", [c.c_char_p, ref_out]),
        ("SecKeychainGetStatus", [_REF, int_out]),
        ("SecKeychainAddGenericPassword", item + [_U32, _REF, ref_out]),
        ("SecKeychainFindGenericPassword", item + [int_out, ref_out, ref_out]),
        ("SecKeychainItemFreeContent", [_REF, _REF]),
        ("SecKeychainItemDelete", [_REF]),
    ):
        fn = getattr(security, name)
        fn.argtypes, fn.restype = args, c.c_int32
    return security, core


def _check(status):
    if status != 0:
        raise InvalidResponse(_ERROR)


@contextmanager
def _login():
    if sys.platform != "darwin":
        raise InvalidResponse("Login Keychain requires macOS.")
    # The interaction setting is process-wide. Disable dialogs before opening
    # the explicit login keychain, then restore the previous setting.
    with _LOCK:
        try:
            sec, core = _libraries()
            home = pwd.getpwuid(os.getuid()).pw_dir
            path = os.fsencode(os.path.join(home, "Library", "Keychains", "login.keychain-db"))
            previous, chain, flags = c.c_ubyte(), _REF(), _U32()
            _check(sec.SecKeychainGetUserInteractionAllowed(c.byref(previous)))
            _check(sec.SecKeychainSetUserInteractionAllowed(0))
            try:
                _check(sec.SecKeychainOpen(path, c.byref(chain)))
                if not chain.value:
                    raise InvalidResponse(_ERROR)
                _check(sec.SecKeychainGetStatus(chain, c.byref(flags)))
                if not flags.value & 1:  # kSecUnlockStateStatus
                    raise InvalidResponse("Unlock the login Keychain on your Mac first.")
                yield sec, core, chain
            finally:
                if chain.value:
                    core.CFRelease(chain)
                _check(sec.SecKeychainSetUserInteractionAllowed(previous.value))
        except (OSError, KeyError, ValueError, TypeError, AttributeError,
                c.ArgumentError, UnsupportedAlgorithm):
            raise InvalidResponse(_ERROR) from None


@contextmanager
def _read(sec, chain):
    length, ptr = _U32(), _REF()
    status = sec.SecKeychainFindGenericPassword(
        chain, *_ITEM, c.byref(length), c.byref(ptr), None)
    if status == _MISSING:
        raise InvalidResponse("No saved Kalshi key. Connect manually on your Mac.")
    _check(status)
    try:
        if not ptr.value or not 40 <= length.value <= 160:
            raise InvalidResponse(_ERROR)
        view = (c.c_ubyte * length.value).from_address(ptr.value)
        with memoryview(view).cast("B") as contents:
            yield contents
    finally:
        if ptr.value:
            _check(sec.SecKeychainItemFreeContent(None, ptr))


def save(client: Client) -> None:
    """Only call after explicit opt-in. Store both ID and seed in the secret field."""
    if not (isinstance(client, Client) and client._verified is True
            and isinstance(client._key, Ed25519PrivateKey)
            and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", client._key_id)):
        raise InvalidResponse("Verify your Kalshi key before enabling login access.")
    with _login() as (sec, _, chain):
        data = bytearray(client._key_id, "ascii")
        data.extend(client._key.private_bytes_raw())
        try:
            buf = (c.c_ubyte * len(data)).from_buffer(data)
            status = sec.SecKeychainAddGenericPassword(chain, *_ITEM, len(data), buf, None)
            if status == _DUPLICATE:
                # Never overwrite an existing item with potentially different ACLs.
                with _read(sec, chain) as old:
                    if not hmac.compare_digest(data, old):
                        raise InvalidResponse("Remove the previous saved Kalshi key first.")
            else:
                _check(status)
        finally:
            data[:] = bytes(len(data))


def load() -> Client:
    """Restore only after a fresh, read-only Kalshi identity and scope check."""
    with _login() as (sec, _, chain):
        with _read(sec, chain) as data:
            key_id = bytes(data[:-32]).decode("ascii")
            key = Ed25519PrivateKey.from_private_bytes(data[-32:])
    try:
        client = Client(key_id, key)
        client.get("/api_keys")
        if not client._verified:
            raise InvalidResponse("Kalshi could not verify the saved key.")
        return client
    except (OSError, ValueError):
        raise InvalidResponse("Kalshi could not verify the saved key.") from None


def forget() -> None:
    """Delete this application's item without retrieving its secret."""
    with _login() as (sec, core, chain):
        item = _REF()
        status = sec.SecKeychainFindGenericPassword(chain, *_ITEM, None, None, c.byref(item))
        if status == _MISSING:
            return
        _check(status)
        if not item.value:
            raise InvalidResponse(_ERROR)
        try:
            _check(sec.SecKeychainItemDelete(item))
        finally:
            core.CFRelease(item)
