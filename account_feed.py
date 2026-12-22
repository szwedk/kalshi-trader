"""Read a primary Kalshi Predictions account. Only display fields leave this module."""

import re
from datetime import datetime
from decimal import Decimal


class FeedError(ValueError):
    """Malformed or inconsistent private data. Never include response values."""


def _check(valid):
    if not valid:
        raise FeedError("Invalid Kalshi account snapshot.")


def _primary(row):
    _check(type(row) is dict)
    for name in ("subaccount_number", "subaccount"):
        n = row.get(name)
        _check(n is None or (type(n) is int and n == 0))


def _amount(value, *, optional=False, signed=False, quantity=False):
    if optional and value is None:
        return None
    pattern = (r"-?" if signed else "") + r"[0-9]{1,18}"
    pattern += r"(?:\.[0-9]{1,2})?" if quantity else r"(?:\.[0-9]{1,6})?"
    _check(type(value) is str and re.fullmatch(pattern, value))
    if quantity and not signed:
        _check(Decimal(value) > 0)
    return value


def _iso(value):
    if value is None:
        return None
    _check(type(value) is str)
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.[0-9]{1,9})?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value)
    _check(match)
    try:
        datetime.fromisoformat(match[1] + match[2].replace("Z", "+00:00"))
    except ValueError:
        raise FeedError("Invalid Kalshi timestamp.") from None
    return value


def _ticker(row):
    _primary(row)
    ticker = row.get("ticker")
    _check(type(ticker) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", ticker))
    _check(row.get("market_ticker", ticker) == ticker)
    return ticker


def _exposure(row, count_field):
    # Canonical outcome direction includes sells of the opposite leg.
    ticker = _ticker(row)
    book = row.get("book_side")
    _check(book in (None, "bid", "ask"))
    inferred = {"bid": "yes", "ask": "no"}.get(book)
    outcome = row.get("outcome_side", inferred)
    _check(outcome in ("yes", "no") and (not inferred or inferred == outcome))
    price = _amount(row.get(outcome + "_price_dollars"))
    _check(0 < Decimal(price) < 1)
    other = row.get("yes_price_dollars" if outcome == "no" else "no_price_dollars")
    if other is not None:
        _check(Decimal(_amount(other)) + Decimal(price) == 1)
    return {"ticker": ticker, "side": outcome.upper(), "price": price,
            "count": _amount(row.get(count_field), quantity=True)}


def _page(page, key, limit):
    _check(type(page) is dict and type(page.get(key)) is list)
    cursor = page.get("cursor", "")
    _check(type(cursor) is str)
    return page[key][:limit], bool(cursor) or len(page[key]) > limit


class AccountFeed:
    """One bounded, read-only snapshot across all exchange indexes.

    The displayed portfolio and cash fields are independent API values. Realized
    P&L on open positions is before fees. A page limit or cursor sets truncated.
    """

    def __init__(self, api):
        self._api = api

    def fetch(self) -> dict:
        get = self._api.get
        balance = get("/portfolio/balance", subaccount=0)
        _primary(balance)
        updated = balance.get("updated_ts")
        _check(updated is None or (type(updated) is int and 0 <= updated <= 253402300799))
        cash = _amount(balance.get("balance_dollars"), optional=True, signed=True)
        portfolio = _amount(balance.get("portfolio_value_dollars"), optional=True, signed=True)
        # Do not include balance_breakdown, which may span other subaccounts.
        rows, more_orders = _page(get("/portfolio/orders", subaccount=0, status="resting",
                                      limit=1000), "orders", 1000)
        orders = []
        for row in rows:
            entry = _exposure(row, "remaining_count_fp")
            _check(row.get("status") == "resting")
            orders.append(dict(entry, status="resting", expires=_iso(row.get("expiration_time"))))

        # Kalshi's position page size counts events, not individual markets.
        rows, more_positions = _page(get("/portfolio/positions", subaccount=0, count_filter="position",
                                         settlement_status="unsettled", limit=1000), "market_positions", 1000)
        positions = []
        for row in rows:
            ticker = _ticker(row)
            count = _amount(row.get("position_fp"), signed=True, quantity=True)
            if Decimal(count) != 0:
                positions.append({
                    "ticker": ticker, "count": count,
                    "fees": _amount(row.get("fees_paid_dollars"), optional=True),
                    "realized": _amount(row.get("realized_pnl_dollars"), optional=True, signed=True),
                })

        rows, more_fills = _page(get("/portfolio/fills", subaccount=0, limit=20), "fills", 20)
        fills = []
        for row in rows:
            entry = _exposure(row, "count_fp")
            _check(type(row.get("is_taker")) is bool)
            fills.append(dict(entry, fee=_amount(row.get("fee_cost")),
                              time=_iso(row.get("created_time")), maker=not row["is_taker"]))
        return {
            "cash": cash, "portfolio": portfolio, "updated": updated, "orders": orders,
            "positions": positions, "fills": fills,
            "truncated": more_orders or more_positions or more_fills,
        }
