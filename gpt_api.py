"""Describe public order book conditions for human review.

Requires an OpenAI API project with access to gpt-6-luna and permission to
create Responses (POST /v1/responses). This uses separately metered API calls.
Judge.calls includes failed attempts. Token counts include only reported usage
and exclude any requests for which no usage was received.

https://developers.openai.com/api/docs/models/gpt-6-luna
https://developers.openai.com/api/docs/guides/structured-outputs
https://developers.openai.com/api/reference/resources/responses/methods/create
"""

import getpass
import http.client
import json
import re
import ssl
import sys
import time
import warnings

import certifi


MODEL = "gpt-6-luna"
_CHOICES = ("STABLE", "UNSTABLE", "UNCLEAR")
_TICKERS = {
    "15m": re.compile(r"KXBTC15M-[0-9]{2}[A-Z]{3}[0-9]{6}-[0-9]{2}"),
    "incentive": re.compile(r"KXBTCPRICE-[0-9]{1,9}-[0-9]{2}[A-Z]{3}[0-9]{2}"),
}
_FIELDS = frozenset({
    "yes_cents", "no_cents", "yes_top", "no_top", "yes_depth", "no_depth",
    "seconds_left", "change_5s_cents", "range_5s_cents", "samples",
})
_INSTRUCTIONS = (
    "Classify current public Kalshi BTC order book conditions. Describe stability "
    "only. Give no advice or predictions. Bid prices, five-second YES bid change "
    "and range are cents. Spread is 100 minus both bids. Top sizes and total "
    "depths are whole contracts. Seconds left ends at market or incentive close. "
    "STABLE requires several consistent samples, a narrow spread and meaningful "
    "two-sided depth near the top. UNSTABLE means abrupt moves, severe imbalance "
    "or fragile liquidity. Use UNCLEAR for insufficient or conflicting evidence. "
    "Still prices in a slow market may be stale."
)


class JudgeError(RuntimeError):
    """No valid public-market classification."""


def _require(condition, message="Invalid GPT classification."):
    if not condition:
        raise JudgeError(message)


def _snapshot(data):
    # Rebuild from primitive values only. Never forward extra fields or prose.
    problem = "Expected a public BTC quote snapshot."
    _require(type(data) is dict and set(data) == _FIELDS | {"ticker", "mode"}, problem)
    mode, ticker = data["mode"], data["ticker"]
    _require(type(mode) is str and mode in _TICKERS and type(ticker) is str
             and _TICKERS[mode].fullmatch(ticker), problem)
    clean = {"ticker": ticker, "mode": mode}
    for name in sorted(_FIELDS):
        n = data[name]
        _require(type(n) is int and (-100 if name == "change_5s_cents" else 0) <= n <= 10**12, problem)
        clean[name] = n
    _require(1 <= clean["samples"] <= 6 and clean["seconds_left"] > 0
             and 0 < clean["yes_cents"] and 0 < clean["no_cents"]
             and clean["yes_cents"] + clean["no_cents"] < 100
             and clean["yes_top"] <= clean["yes_depth"] and clean["no_top"] <= clean["no_depth"]
             and abs(clean["change_5s_cents"]) <= clean["range_5s_cents"] <= 100, problem)
    return json.dumps(clean, separators=(",", ":"))


def _unique(entries):
    obj = dict(entries)
    _require(len(entries) == len(obj))
    return obj


class Judge:
    def __init__(self, key: str):
        _require(type(key) is str and re.fullmatch(r"sk-[A-Za-z0-9_-]{12,512}", key),
                 "Invalid OpenAI API key format.")
        self._key = key
        self.calls = self.input_tokens = self.output_tokens = 0
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self._tls.load_verify_locations(cafile=certifi.where())

    def decide(self, snapshot: dict) -> str:
        payload = {
            "model": MODEL, "input": _snapshot(snapshot), "instructions": _INSTRUCTIONS,
            "store": False, "tools": [], "tool_choice": "none", "service_tier": "default",
            "max_output_tokens": 64, "reasoning": {"effort": "none"},
            "text": {"format": {
                "type": "json_schema", "name": "book_conditions", "strict": True,
                "schema": {
                    "type": "object", "additionalProperties": False, "required": ["condition"],
                    "properties": {"condition": {"type": "string", "enum": _CHOICES}},
                },
            }},
        }
        # A direct HTTPSConnection never reads proxy settings or follows redirects.
        conn = http.client.HTTPSConnection("api.openai.com", timeout=5, context=self._tls)
        conn.set_debuglevel(0)
        started = time.monotonic()
        self.calls += 1
        try:
            conn.request("POST", "/v1/responses", body=json.dumps(payload).encode(), headers={
                "Authorization": "Bearer " + self._key, "Content-Type": "application/json",
                "Accept": "application/json", "User-Agent": "PersonalKalshiTrader/1.0",
            })
            response = conn.getresponse()
            _require(response.status == 200, f"OpenAI HTTP {response.status}. No GPT classification.")
            _require(response.headers.get_content_type() == "application/json")
            raw = response.read(65537)
            _require(len(raw) <= 65536 and time.monotonic() - started < 5, "Oversized or late GPT response.")
            result = json.loads(raw, object_pairs_hook=_unique)
            _require(type(result) is dict)
            usage = result.get("usage") or {}
            for field in ("input_tokens", "output_tokens"):
                value = usage.get(field, 0)
                _require(type(value) is int and value >= 0)
                setattr(self, field, getattr(self, field) + value)
            _require(result["status"] == "completed" and not result.get("error")
                     and not result.get("incomplete_details") and result.get("store") is not True)
            _require(re.fullmatch(MODEL + r"(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?", result["model"]))
            items = result["output"]
            _require(isinstance(items, list) and len(items) == 1)
            message = items[0]
            _require(message["type"] == "message" and message["role"] == "assistant"
                     and message["status"] == "completed" and len(message["content"]) == 1)
            part = message["content"][0]
            _require(part["type"] == "output_text", "GPT declined to classify this book.")
            label = json.loads(part["text"], object_pairs_hook=_unique)
            _require(type(label) is dict and set(label) == {"condition"}
                     and label["condition"] in _CHOICES)
            return label["condition"]
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError,
                TypeError, AttributeError, RecursionError):
            raise JudgeError("OpenAI unavailable or invalid response. No GPT classification.") from None
        finally:
            conn.close()


def from_terminal() -> Judge:
    if sys.platform != "darwin" or not sys.stdin.isatty():
        raise JudgeError("Open macOS Terminal to enter an OpenAI API key locally.")
    print(f"GPT review uses {MODEL}. OpenAI bills API usage separately.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass("OpenAI API key for Responses only (hidden): ").strip()
        except (getpass.GetPassWarning, EOFError, OSError):
            raise JudgeError("Hidden key entry unavailable.") from None
    return Judge(key)
