"""Offline tests. Run with the private runtime's python3 -I -B ./test_api.py."""

import base64
import importlib.util
import json
import socket
import ssl
import unittest
from email.message import Message
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit


spec = importlib.util.spec_from_file_location("kalshi_api", Path(__file__).with_name("kalshi_api.py"))
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

KEY_ID = "offline-test-key"
OID = "offline-order-id"
TICKER = "KXBTC15M-OFFLINE-TEST"
NOW = 1_800_000_000
ORDER = {
    "ticker": TICKER, "side": "bid", "price": "0.5100", "count": "1.00",
    "expiration_time": NOW+30, "exchange_index": -1, "subaccount": 0, "cancel_order_on_pause": True,
    "time_in_force": "good_till_canceled", "post_only": True,
    "self_trade_prevention_type": "taker_at_cross", "client_order_id": "offline-test",
}


class ClientTests(unittest.TestCase):
    def patched(self, obj, name, **options):
        replacement = patch.object(obj, name, **options)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def setUp(self):
        # Both transport and socket are intercepted. Never read any local key.
        self.patched(socket, "create_connection", side_effect=AssertionError("Network disabled"))
        self.patched(socket.socket, "connect", side_effect=AssertionError("Network disabled"))
        self.transport = self.patched(api.http.client, "HTTPSConnection", autospec=True)
        self.connection = self.transport.return_value
        self.patched(api.time, "time", return_value=NOW)
        self.patched(api.time, "time_ns", return_value=NOW * 10**9)
        self.key = api.Ed25519PrivateKey.generate()
        self.client = api.Client(KEY_ID, self.key)

    def reply(self, data, status=200, age=0, mime="application/json"):
        headers = Message()
        headers["Content-Type"] = mime
        headers["Date"] = formatdate(NOW - age, usegmt=True)
        response = Mock(status=status, headers=headers)
        response.read.return_value = json.dumps(data).encode()
        self.connection.getresponse.return_value = response

    def authorize(self, **changes):
        key = dict(api_key_id=KEY_ID, key_type="ed25519", scopes=["read", "write::trade"])
        self.reply({"api_keys": [{**key, **changes}]})
        self.client.get("/api_keys")

    def check_request(self, method, path):
        args, kwargs = self.connection.request.call_args
        actual_method, url = args
        self.assertEqual(actual_method, method)
        self.assertEqual(urlsplit(url).path, "/trade-api/v2" + path)
        headers = kwargs["headers"]
        self.assertEqual(headers["KALSHI-ACCESS-KEY"], KEY_ID)
        self.assertEqual(headers["KALSHI-ACCESS-TIMESTAMP"], str(NOW * 1000))
        message = f"{NOW * 1000}{method}/trade-api/v2{path}".encode()
        signature = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"], validate=True)
        self.key.public_key().verify(signature, message)
        return parse_qs(urlsplit(url).query)

    def test_tls_host_and_query_excluded_from_signature(self):
        self.reply({"balance": 100})
        self.client.get("/portfolio/balance", subaccount=0, exchange_index=2)
        args, kwargs = self.transport.call_args
        self.assertEqual(args, ("external-api.kalshi.com",))
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(self.check_request("GET", "/portfolio/balance"),
                         {"subaccount": ["0"], "exchange_index": ["2"]})
        self.connection.close.assert_called_once()

    def test_no_writes_without_exact_scope(self):
        with self.assertRaises(api.InvalidResponse):
            self.client.create(ORDER)
        with self.assertRaises(api.InvalidResponse):
            self.client.cancel(OID, TICKER)
        self.transport.assert_not_called()
        for scopes in (["read"], ["write::trade"], ["read", "write"],
                       ["read", "write::trade", "write::transfer"]):
            self.authorize()
            with self.assertRaises(api.InvalidResponse):
                self.authorize(scopes=scopes)
            with self.assertRaises(api.InvalidResponse):
                self.client.create(ORDER)

    def test_key_identity_account_and_type(self):
        for params in ({"key_type": "rsa"}, {"api_key_id": "other-key"},
                       {"subaccount": 1}, {"fcm_subtrader_id": "other"}):
            with self.subTest(params=params), self.assertRaises(api.InvalidResponse):
                self.authorize(**params)

    def test_paths_and_unroutable_cancels(self):
        for path in ("https://example.invalid", "/markets/../markets",
                     "/portfolio/transfers", "/orders?test=1", "//example.invalid"):
            with self.assertRaises(api.InvalidResponse):
                self.client.get(path)
        self.transport.assert_not_called()
        self.authorize()
        with self.assertRaises(api.InvalidResponse):
            self.client.cancel(OID)
        with self.assertRaises(api.InvalidResponse):
            self.client.cancel("../orders", TICKER)
        self.assertEqual(self.transport.call_count, 1)

    def test_v2_create_and_single_shard_routed_cancel(self):
        self.authorize()
        ack = dict(order_id=OID, client_order_id=ORDER["client_order_id"],
                   ts_ms=NOW * 1000, remaining_count="1.00", fill_count="0.00")
        self.reply(ack, status=201)
        self.assertEqual(self.client.create(ORDER), ack)
        self.check_request("POST", "/portfolio/events/orders")
        self.assertEqual(json.loads(self.connection.request.call_args.kwargs["body"]), ORDER)
        with self.assertRaises(api.InvalidResponse):
            self.client.cancel(OID, market_ticker="OTHER")
        self.reply(dict(order_id=OID, reduced_by="1.00", ts_ms=NOW * 1000))
        self.client.cancel(OID)
        self.assertEqual(self.check_request("DELETE", "/portfolio/events/orders/" + OID),
                         {"market_ticker": [TICKER], "exchange_index": ["-1"]})

    def test_unapproved_payload_and_expired_region_never_reach_network(self):
        self.authorize()
        before = self.transport.call_count
        for changes in (dict(ticker="OTHER"),dict(post_only=False),dict(subaccount=1),
                        dict(side="yes"),dict(price="0.9999"),dict(count="0.25"),dict(count="100.00"),
                        dict(expiration_time=NOW),dict(expiration_time=NOW+31),dict(extra=True),
                        dict(cancel_order_on_pause=False),dict(time_in_force="immediate_or_cancel")):
            with self.subTest(changes=changes), self.assertRaises(api.Rejected):
                self.client.create(dict(ORDER, **changes))
        self.client._region_until = NOW+25
        with self.assertRaises(api.Rejected):
            self.client.create(ORDER)
        self.assertEqual(self.transport.call_count,before)

    def test_order_routing_cache_is_bounded(self):
        for i in range(3000):
            self.client._remember("offline-"+str(i), TICKER)
        self.assertEqual(len(self.client._tickers),2048)
        self.assertIn("offline-2999",self.client._tickers)

    def test_explicit_cancel_and_wrong_acknowledgement(self):
        self.authorize()
        self.reply(dict(order_id="other-order", ts_ms=NOW * 1000, reduced_by="1.00"))
        with self.assertRaises(api.InvalidResponse):
            self.client.cancel(OID, market_ticker=TICKER)
        self.reply(dict(order_id=OID), status=201)
        with self.assertRaises(api.InvalidResponse):
            self.client.create(ORDER)

    def test_reject_stale_or_malformed_book(self):
        path = "/markets/" + TICKER + "/orderbook"
        self.reply({"orderbook_fp": {}}, age=5)
        self.assertIn("orderbook_fp", self.client.get(path))
        for case in (dict(age=6), dict(age=-10), dict(mime="text/html")):
            self.reply({}, **case)
            with self.assertRaises(api.InvalidResponse):
                self.client.get(path)
        for malformed in ({"error": {"message": KEY_ID}}, {"p": float("nan")}, []):
            self.reply(malformed)
            with self.assertRaises(api.InvalidResponse):
                self.client.get(path)

    def test_no_redirects_retries_or_error_body_disclosure(self):
        self.authorize()
        for status in (301, 307, 400, 401, 403, 429, 500):
            self.reply({"error": KEY_ID}, status=status)
            before = self.connection.request.call_count
            with self.assertRaises(api.InvalidResponse) as caught:
                self.client.create(ORDER)
            self.assertNotIn(KEY_ID, str(caught.exception))
            self.assertEqual(self.connection.request.call_count, before + 1)
        self.connection.getresponse.side_effect = TimeoutError(KEY_ID)
        before = self.connection.request.call_count
        with self.assertRaises(api.InvalidResponse) as caught:
            self.client.create(ORDER)
        self.assertNotIn(KEY_ID, str(caught.exception))
        self.assertEqual(self.connection.request.call_count, before + 1)


if __name__ == "__main__":
    unittest.main()
