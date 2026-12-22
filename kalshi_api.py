"""Direct Kalshi production REST access for a local Mac terminal.

No network activity on import. Methods issue at most one request each.
Never retry an uncertain write. Reconcile the order with the exchange first.
"""

import base64
import getpass
import http.client
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import time
import threading
import warnings
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

import certifi
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key


_HOST = "external-api.kalshi.com"
_PREFIX = "/trade-api/v2"
_ORDERS = "/portfolio/events/orders"
_READ = re.compile(
    r"/(?:api_keys|incentive_programs|exchange/status|portfolio/(?:balance|"
    r"positions|orders(?:/[a-zA-Z0-9_-]+)?|fills|credit_history)|"
    r"(?:markets|series|events)(?:/[a-zA-Z0-9_.-]+)*)"
)
_TICKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}")
_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
_SCOPE = {"read", "write::trade"}
_FIELDS = {"ticker","side","price","count","client_order_id","post_only","cancel_order_on_pause",
           "self_trade_prevention_type","time_in_force","expiration_time","subaccount","exchange_index"}


def _valid_order(p):
    """Reject unsupported orders at the final transport boundary as well as in the engine."""
    if type(p) is not dict or set(p) != _FIELDS:
        return False
    ticker = p["ticker"]
    if (not isinstance(ticker, str) or not _TICKER.fullmatch(ticker)
            or not ticker.startswith(("KXBTC15M-", "KXBTCPRICE-"))):
        return False
    life = 30 if ticker.startswith("KXBTC15M-") else 604800
    if not (p["post_only"] is True and p["cancel_order_on_pause"] is True
            and type(p["subaccount"]) is int and p["subaccount"] == 0
            and type(p["exchange_index"]) is int and p["exchange_index"] == -1
            and p["side"] in ("bid","ask")
            and p["time_in_force"] == "good_till_canceled"
            and p["self_trade_prevention_type"] == "taker_at_cross"
            and type(p["expiration_time"]) is int and 0 < p["expiration_time"] - time.time() <= life
            and isinstance(p["client_order_id"], str) and _ORDER_ID.fullmatch(p["client_order_id"])
            and isinstance(p["count"], str) and re.fullmatch(r"[1-9][0-9]{0,2}\.00", p["count"])
            and isinstance(p["price"], str) and re.fullmatch(r"0\.[0-9]{2}00", p["price"])):
        return False
    cents, count = int(p["price"][2:4]), int(p["count"][:-3])
    cost = cents if p["side"] == "bid" else 100 - cents
    return 5 <= cost <= 95 and count <= 500 and count * (cost + 2) <= 5000


class InvalidResponse(RuntimeError):
    """Sanitized exception. A write failure does not establish order state."""


class Rejected(InvalidResponse):
    """Definitive rejection of this create. No order to reconcile for this ID."""


def _no_nonfinite(_):
    raise ValueError("Non-finite JSON number")


class Client:
    """Use from_terminal() or verify a loaded key with get('/api_keys') first."""

    def __init__(self, key_id: str, key: Ed25519PrivateKey):
        if not isinstance(key_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key_id):
            raise InvalidResponse("Invalid Kalshi key ID format.")
        if not isinstance(key, Ed25519PrivateKey):
            raise InvalidResponse("An Ed25519 private key is required.")
        self._key_id, self._key = key_id, key
        self._verified = False
        self._tickers = {}
        self._ticker_lock = threading.Lock()
        self._region_until = None
        self._balance_lock = threading.Lock()
        self._next_balance = 0
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self._tls.verify_mode = ssl.CERT_REQUIRED
        self._tls.check_hostname = True
        self._tls.load_verify_locations(cafile=certifi.where())

    def _request(self, method, path, query=None, payload=None):
        if method != "GET" and not self._verified:
            raise InvalidResponse("Check the key's permissions before trading.")
        route = _PREFIX + path
        url = route + ("?" + urlencode(query, doseq=True) if query else "")
        body = None if payload is None else json.dumps(
            payload, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        # HTTPSConnection makes a single direct request. It does not read
        # proxy environment settings or follow redirects.
        connection = http.client.HTTPSConnection(_HOST, timeout=6, context=self._tls)
        connection.set_debuglevel(0)
        try:
            stamp = str(time.time_ns() // 1_000_000)
            # Kalshi signs the absolute path without query parameters or body.
            signature = self._key.sign((stamp + method + route).encode("ascii"))
            headers = {
                "KALSHI-ACCESS-KEY": self._key_id,
                "KALSHI-ACCESS-TIMESTAMP": stamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
                "User-Agent": "PersonalKalshiDesk/1.0",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, url, body=body, headers=headers)
            response = connection.getresponse()
            if method == "POST" and response.status in (400, 401, 403, 404, 410, 429):
                raise Rejected(f"Kalshi rejected the new order (HTTP {response.status}).")
            if response.status != (201 if method == "POST" else 200):
                raise InvalidResponse(f"Kalshi returned HTTP {response.status}.")
            if response.headers.get_content_type() != "application/json":
                raise InvalidResponse("Unexpected Kalshi response format.")
            data = json.loads(response.read(), parse_constant=_no_nonfinite)
            if path.endswith(("/orderbook", "/orderbooks")):
                dated = parsedate_to_datetime(response.headers.get("Date", ""))
                if dated.tzinfo is None or abs(time.time() - dated.timestamp()) >= 6:
                    raise InvalidResponse("Stale Kalshi order book.")
            if not isinstance(data, dict) or data.get("error") or data.get("errors"):
                raise InvalidResponse("Kalshi returned an error or malformed data.")
            return data
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise InvalidResponse("No valid response from Kalshi. Check account state.") from None
        finally:
            connection.close()

    def get(self, path: str, **query):
        if not _READ.fullmatch(path) or any(part in (".", "..") for part in path.split("/")):
            raise InvalidResponse("Unsupported Kalshi read path.")
        if path == "/api_keys":
            self._verified = False
        if path == "/portfolio/balance":
            with self._balance_lock:
                time.sleep(max(0, self._next_balance - time.monotonic()))
                try:
                    return self._request("GET", path, query=query)
                finally:
                    self._next_balance = time.monotonic()+1.05
        data = self._request("GET", path, query=query)
        if path == "/api_keys":
            keys = data.get("api_keys")
            if not isinstance(keys, list):
                raise InvalidResponse("Kalshi key metadata unavailable.")
            rows = [k for k in keys if isinstance(k, dict) and k.get("api_key_id") == self._key_id]
            row = rows[0] if len(rows) == 1 else {}
            scopes = row.get("scopes")
            if (not isinstance(scopes, list) or not all(isinstance(x, str) for x in scopes)
                    or set(scopes) != _SCOPE or len(scopes) != 2
                    or row.get("key_type") != "ed25519"
                    or row.get("subaccount") not in (None, 0) or row.get("fcm_subtrader_id")):
                raise InvalidResponse("Use a primary-account Ed25519 key with only read and write::trade.")
            expiry = data.get("api_key_region_expiration_ts")
            if expiry is not None and type(expiry) is not int:
                raise InvalidResponse("Cannot verify API region status.")
            self._region_until = expiry
            self._verified = True
        elif path == "/portfolio/orders":
            for order in data.get("orders", []):
                if (order.get("subaccount_number") in (None, 0)
                        and order.get("order_id") and order.get("ticker")):
                    self._remember(order["order_id"], order["ticker"])
        return data

    def _remember(self, oid, ticker):
        with self._ticker_lock:
            self._tickers[oid] = ticker
            if len(self._tickers) > 2048:
                del self._tickers[next(iter(self._tickers))]

    def create(self, payload: dict):
        """Submit exactly one V2 event order. Acknowledgement does not imply a fill."""
        if not _valid_order(payload):
            raise Rejected("Incomplete or unsupported event order.")
        if self._region_until is not None and self._region_until <= payload["expiration_time"]:
            raise Rejected("Update your API location attestation in Kalshi before trading.")
        data = self._request("POST", _ORDERS, payload=payload)
        oid = data.get("order_id")
        if (not isinstance(oid, str) or not _ORDER_ID.fullmatch(oid)
                or not {"fill_count", "remaining_count", "ts_ms"} <= data.keys()
                or (data.get("client_order_id") and data["client_order_id"] != payload.get("client_order_id"))):
            raise InvalidResponse("Unconfirmed order. Check open orders and fills before proceeding.")
        self._remember(oid, payload["ticker"])
        return data

    def cancel(self, order_id: str, market_ticker=None):
        """Cancel a single order, auto-routed to its shard by market ticker."""
        if not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id):
            raise InvalidResponse("Invalid individual order ID.")
        with self._ticker_lock:
            known = self._tickers.get(order_id)
        ticker = known if market_ticker is None else market_ticker
        if (not isinstance(ticker, str) or not _TICKER.fullmatch(ticker)
                or (known is not None and ticker != known)):
            raise InvalidResponse("A matching market ticker is required for cancellation.")
        data = self._request("DELETE", _ORDERS + "/" + order_id,
                             query={"market_ticker": ticker, "exchange_index": -1})
        if data.get("order_id") != order_id or not {"reduced_by", "ts_ms"} <= data.keys():
            raise InvalidResponse("Unconfirmed cancellation. Check open orders and fills.")
        with self._ticker_lock:
            self._tickers.pop(order_id, None)
        return data


def _hidden(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except (getpass.GetPassWarning, EOFError, OSError):
            raise InvalidResponse("A local terminal with hidden input is required.") from None


def from_terminal():
    """Prompt locally, load a selected PEM in memory, and verify its account scopes."""
    if sys.platform != "darwin" or not sys.stdin.isatty():
        raise InvalidResponse("Run this command directly in macOS Terminal.")
    key_id = _hidden("Kalshi API key ID (hidden): ").strip()
    script = 'POSIX path of (choose file with prompt "Select your Kalshi Ed25519 private key (PEM)")'
    try:
        selected = subprocess.run(["/usr/bin/osascript", "-e", script], check=True,
                                  capture_output=True, text=True).stdout.rstrip("\n")
        fd = os.open(selected, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise InvalidResponse("Select a regular PEM file.")
            pem = stream.read(16385)
        if len(pem) > 16384:
            raise InvalidResponse("Unexpected PEM file size.")
        password = None
        if b"-----BEGIN ENCRYPTED PRIVATE KEY-----" in pem:
            password = _hidden("Private key passphrase (hidden): ").encode("utf-8")
        key = load_pem_private_key(pem, password=password)
        del pem, password
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, UnsupportedAlgorithm):
        raise InvalidResponse("Key selection canceled or the selected PEM could not be loaded.") from None
    client = Client(key_id, key)
    client.get("/api_keys")
    return client
