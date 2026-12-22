"""Offline-only structured output and privacy checks. No API credentials used."""

import importlib.util
import json
import socket
import ssl
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("gpt_api", Path(__file__).with_name("gpt_api.py"))
gpt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gpt)

KEY = "sk-offline-fixture-only"
PUBLIC = {
    "ticker": "KXBTC15M-26DEC211845-45", "mode": "15m", "yes_cents": 51, "no_cents": 47,
    "yes_top": 10, "no_top": 15, "yes_depth": 800, "no_depth": 850,
    "seconds_left": 125, "change_5s_cents": -1, "range_5s_cents": 2, "samples": 6,
}


def result(condition="UNCLEAR"):
    return {
        "model": gpt.MODEL, "status": "completed", "store": False,
        "output": [{
            "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": json.dumps({"condition": condition})}],
        }],
        "usage": {"input_tokens": 251, "output_tokens": 8},
    }


class PublicConditionsTests(unittest.TestCase):
    def replace(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        self.replace(socket, "create_connection", side_effect=AssertionError("Network disabled"))
        self.replace(socket.socket, "connect", side_effect=AssertionError("Network disabled"))
        self.transport = self.replace(gpt.http.client, "HTTPSConnection", autospec=True)
        self.conn = self.transport.return_value
        self.judge = gpt.Judge(KEY)

    def response(self, body, status=200, mime="application/json"):
        headers = Message()
        headers["Content-Type"] = mime
        resp = Mock(status=status, headers=headers)
        resp.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.conn.getresponse.return_value = resp

    def test_transport_and_minimal_payload(self):
        self.response(result("STABLE"))
        self.assertEqual(self.judge.decide(PUBLIC), "STABLE")
        args, kwargs = self.transport.call_args
        self.assertEqual(args, ("api.openai.com",))
        self.assertEqual(kwargs["timeout"], 5)
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, ssl.CERT_REQUIRED)
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ("POST", "/v1/responses"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY.encode(), kwargs["body"])
        body = json.loads(kwargs["body"])
        self.assertEqual(json.loads(body["input"]), PUBLIC)
        self.assertFalse(body["store"])
        self.assertEqual((body["tools"], body["tool_choice"]), ([], "none"))
        self.assertEqual(body["model"], "gpt-6-luna")
        self.assertEqual(body["reasoning"]["effort"], "none")
        self.assertLessEqual(body["max_output_tokens"], 100)
        fmt = body["text"]["format"]
        self.assertTrue(fmt["strict"])
        self.assertEqual(fmt["schema"]["properties"]["condition"]["enum"],
                         ["STABLE", "UNSTABLE", "UNCLEAR"])
        self.assertFalse(fmt["schema"]["additionalProperties"])
        self.conn.close.assert_called_once()

    def test_incentive_and_cumulative_usage(self):
        data = dict(PUBLIC, mode="incentive", ticker="KXBTCPRICE-25000-26DEC27", samples=1,
                    change_5s_cents=0, range_5s_cents=0)
        for label in ("UNCLEAR", "UNSTABLE"):
            self.response(result(label))
            self.assertEqual(self.judge.decide(data), label)
        self.assertEqual((self.judge.calls, self.judge.input_tokens, self.judge.output_tokens),
                         (2, 502, 16))

    def test_block_unknown_fields_private_data_and_invalid_types_before_http(self):
        for change in ({"already_quoting": True}, {"balance": 1000}, {"order_id": "private"},
                       {"yes_top": KEY}, {"no_top": True}, {"yes_depth": -1}, {"samples": 7},
                       {"mode": "incentive"}, {"ticker": PUBLIC["ticker"] + " extra text"},
                       {"yes_cents": 53}, {"range_5s_cents": 0}):
            with self.subTest(change=change), self.assertRaises(gpt.JudgeError):
                self.judge.decide({**PUBLIC, **change})
        self.transport.assert_not_called()
        self.assertEqual(self.judge.calls, 0)

    def test_refusal_and_invalid_or_ambiguous_content(self):
        refusal = result()
        refusal["output"][0]["content"] = [{"type": "refusal", "refusal": "declined"}]
        extra = result()
        extra["output"].append({"type": "function_call"})
        for body in (refusal, extra, result("QUOTE"), result("stable"), result("WAIT"),
                     dict(result(), status="incomplete"), dict(result(), store=True),
                     dict(result(), model="other-model"), dict(result(), output=[]),
                     {"error": {"message": KEY}}, b"invalid", b"x" * 65537):
            self.response(body)
            with self.assertRaises(gpt.JudgeError):
                self.judge.decide(PUBLIC)
        for raw in ('{"condition":"STABLE","condition":"UNCLEAR"}',
                    '{"condition":"STABLE","comment":"extra"}', "null", "{"):
            body = result()
            body["output"][0]["content"][0]["text"] = raw
            self.response(body)
            with self.assertRaises(gpt.JudgeError):
                self.judge.decide(PUBLIC)

    def test_no_redirects_or_retries_and_sanitized_errors(self):
        for attempt, status in enumerate((301, 307, 400, 401, 403, 429, 500), start=1):
            self.response({"error": KEY}, status)
            with self.assertRaises(gpt.JudgeError) as err:
                self.judge.decide(PUBLIC)
            self.assertNotIn(KEY, str(err.exception))
            self.assertEqual(self.conn.request.call_count, attempt)
            self.assertEqual(self.judge.calls, attempt)
        self.assertEqual(self.judge.input_tokens, 0)

    def test_timeout_and_late_result(self):
        self.conn.getresponse.side_effect = TimeoutError(KEY)
        with self.assertRaises(gpt.JudgeError) as err:
            self.judge.decide(PUBLIC)
        self.assertNotIn(KEY, str(err.exception))
        self.conn.getresponse.side_effect = None
        self.response(result())
        with patch.object(gpt.time, "monotonic", side_effect=[1.0, 6.1]):
            with self.assertRaises(gpt.JudgeError):
                self.judge.decide(PUBLIC)
        self.assertEqual(self.conn.request.call_count, 2)

    def test_terminal_requires_interactive_input(self):
        with patch.object(gpt.sys, "stdin", Mock(isatty=lambda: False)):
            with self.assertRaises(gpt.JudgeError):
                gpt.from_terminal()
        self.transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()
