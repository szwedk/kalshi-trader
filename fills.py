"""Reconcile terminal event orders using only GET /portfolio/fills."""

import re
from collections import defaultdict
from decimal import Decimal


class AuditError(ValueError):
    """A session result could not be verified."""


def _check(condition, message):
    if not condition:
        raise AuditError(message)


def _number(value, digits=6):
    _check(isinstance(value, str) and re.fullmatch(
        r"[0-9]{1,16}(?:[.][0-9]{1," + str(digits) + r"})?", value
    ), "Invalid fixed-point amount in ticket or fills.")
    return Decimal(value)


def _rows(api, oid):
    query = {"order_id": oid, "subaccount": 0, "limit": 1000}
    seen = set()
    while True:
        page = api.get("/portfolio/fills", **query)
        _check(isinstance(page, dict) and isinstance(page.get("fills"), list)
               and isinstance(page.get("cursor"), str), "Incomplete fill page.")
        yield from page["fills"]
        cursor = page["cursor"]
        if not cursor:
            return
        _check(cursor not in seen and len(seen) < 100, "Fill pagination did not finish.")
        seen.add(cursor)
        query["cursor"] = cursor


def _reconcile(api, order, seen):
    p = order.payload
    _check(order.terminal and order.oid and p.get("post_only") is True
           and p.get("subaccount") == 0 and p.get("side") in ("bid", "ask"),
           "Expected a terminal primary-account maker order.")
    outcome = "yes" if p["side"] == "bid" else "no"
    limit = _number(p["price"])
    count = _number(p["count"], 2)
    _check(0 < limit < 1 and 0 <= order.filled <= count and count > 0
           and (order.status == "canceled" or order.filled == count),
           "Terminal order totals do not match the ticket.")
    qty = cost = fees = Decimal(0)
    for f in _rows(api, order.oid):
        _check(isinstance(f, dict) and f.get("order_id") == order.oid
               and f.get("ticker") == order.ticker and f.get("market_ticker", order.ticker) == order.ticker
               and f.get("subaccount_number") in (0, None)
               and f.get("is_taker") is False and f.get("outcome_side") == outcome
               and f.get("book_side") == p["side"], "Fill does not match the order or maker side.")
        fid = f.get("fill_id")
        _check(isinstance(fid, str) and fid and fid not in seen, "Missing or duplicate fill ID.")
        seen.add(fid)
        yes, no = _number(f.get("yes_price_dollars")), _number(f.get("no_price_dollars"))
        n = _number(f.get("count_fp"), 2)
        _check(yes + no == 1 and yes == limit and 0 < n <= order.filled - qty,
               "Unexpected maker fill price or quantity.")
        qty += n
        cost += n * (yes if outcome == "yes" else no)
        fees += _number(f.get("fee_cost"))
    _check(qty == order.filled and fees == order.fees, "Fills or fees differ from terminal order totals.")
    return outcome, qty, cost, fees


def report(api, orders, emit=print):
    """Print results only after all orders, fills and fee totals reconcile."""
    totals = defaultdict(lambda: defaultdict(Decimal))
    order_ids, seen = set(), set()
    for order in orders:
        _check(order.oid not in order_ids, "Duplicate session order.")
        order_ids.add(order.oid)
        side, qty, cost, fees = _reconcile(api, order, seen)
        row = totals[order.ticker]
        row[side] += qty
        row["cost"] += cost
        row["fees"] += fees
    _check(totals, "No terminal orders to verify.")
    emit("Verified session fills only. Incentives and other account activity excluded.")
    for ticker, row in totals.items():
        yes, no, cost, fees = row["yes"], row["no"], row["cost"], row["fees"]
        paid = cost + fees
        emit(f"{ticker}  YES {yes} / NO {no}  costs ${cost:.6f}  fees ${fees:.6f}")
        if yes != no:
            emit(f"Unmatched exposure {abs(yes-no)} {'YES' if yes > no else 'NO'}. "
                  f"If held through settlement, net USD if YES {yes-paid:+.6f}, if NO {no-paid:+.6f}.")
        elif yes:
            emit(f"Matched payout ${yes:.6f}  net after fees USD {yes-paid:+.6f}")
        else:
            emit("No fills.")
