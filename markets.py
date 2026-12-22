"""Read-only Kalshi event quote checks. No orders, account data or stored quotes."""

import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, DecimalException


@dataclass(frozen=True)
class Quote:
    series: str
    ticker: str
    label: str
    shard: int
    yes: Decimal
    no: Decimal
    until: int
    pool: Decimal
    period_seconds: int = 0
    close: int = 0
    program_id: str = ""
    target: Decimal = Decimal(0)
    grid: tuple = field(default=(), repr=False)
    terms: tuple = field(default=(), repr=False)


@dataclass(frozen=True)
class Book:
    yes: Decimal
    no: Decimal
    yes_size: Decimal
    no_size: Decimal
    yes_depth: Decimal
    no_depth: Decimal
    observed: float


class NoQuote(ValueError):
    """Valid data, but the current book or time window is unsuitable."""


_FAST = "KXBTC15M"
_POOL = "KXBTCPRICE"
_CENT = Decimal("0.01")
_LOW = Decimal("0.05")
_HIGH = Decimal("0.95")
MIN_SPREAD = Decimal("0.02")  # Gross USD per fully matched pair, before fees.


def qualifying_prices(yes, no):
    """Common entry rule for both quoting modes. Never apply it to old fills."""
    return (all(isinstance(p, Decimal) and p.is_finite() and
                _LOW <= p <= _HIGH and p % _CENT == 0 for p in (yes, no))
            and 1 - yes - no >= MIN_SPREAD)


def incentive_reachable(pool, target):
    """Necessary condition for a sole one-pair bot to reach the $1 minimum.

    Each side has at least target / 5 contracts with full weight. Even with
    both bids scoring every second, our share is at most min(1, 5 / target).
    This optimistic bound says nothing about fills or actual eligibility.
    """
    return (pool.is_finite() and target.is_finite() and target > 0
            and pool >= 1 and 5 * pool >= target)


def _check(ok, why):
    if not ok:
        raise ValueError(why)


def _number(x):
    s = str(x)
    _check(re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,8})?", s), "Invalid market number.")
    return Decimal(s)


def _stamp(text):
    # Python 3.9's fromisoformat accepts only 3 or 6 fractional digits.
    text = re.sub(r"\.(\d+)(?=Z|[+-])", lambda m: "." + m[1][:6].ljust(6, "0"), text)
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    _check(moment.tzinfo is not None, "Market timestamp has no time zone.")
    return int(moment.timestamp())


def _rows(client, path, field, **params):
    seen = set()
    for _ in range(20):
        page = client.get(path, **params)
        _check(isinstance(page[field], list), "Invalid market data page.")
        yield from page[field]
        cursor = page.get("next_cursor") or page.get("cursor")
        if not cursor:
            return
        _check(isinstance(cursor, str) and cursor not in seen, "Invalid market data cursor.")
        seen.add(cursor)
        params["cursor"] = cursor
    raise ValueError("Incomplete market data.")


def _standard(record, suffix=""):
    kind = record.get("fee_type" + suffix)
    rate = record.get("fee_multiplier" + suffix)
    if suffix and kind is None and rate is None:
        return True
    return kind == "quadratic" and _number(rate) == 1


def _fees_safe(change, series, suffix=""):
    # Cover the longest permitted quote lifetime, with time for revalidation.
    seconds = 7 * 86400 if series == _POOL else 30
    return (_standard(change, suffix)
            or _stamp(change["scheduled_ts"]) > time.time() + seconds + 150)


def _venue(client, series):
    info = client.get("/series/" + series)["series"]
    _check(info["ticker"] == series and info["category"] == "Crypto" and _standard(info),
           "Series identity or standard fee schedule changed.")
    shard = info["exchange_index"]
    _check(type(shard) is int and shard >= 0, "Invalid market shard.")
    status = client.get("/exchange/status")
    rows = [x for x in status["exchange_index_statuses"] if x["exchange_index"] == shard]
    _check(len(rows) == 1 and all(x["trading_active"] is True and x["exchange_active"] is True
                                 for x in (status, rows[0])), "Exchange or market shard is paused.")
    for change in _rows(client, "/series/fee_changes", "series_fee_change_arr", series_ticker=series):
        _check(change["series_ticker"] == series and _fees_safe(change, series),
               "Series fees are changing soon.")
    return shard


def _event_ok(client, series, event, shard):
    info = client.get("/events/" + event)["event"]
    _check(info["event_ticker"] == event and info["series_ticker"] == series
           and info["exchange_index"] == shard, "Event identity changed.")
    return _standard(info, "_override") and all(
        change["event_ticker"] == event and change["series_ticker"] == series
        and _fees_safe(change, series, "_override")
        for change in _rows(client, "/events/fee_changes", "event_fee_changes", event_ticker=event)
    )


def _programs(client):
    result = {}
    for item in _rows(client, "/incentive_programs", "incentive_programs", series_ticker=_POOL,
                      status="active", type="liquidity", limit=1000):
        if (item["series_ticker"] != _POOL or item["incentive_type"] != "liquidity"
                or item["paid_out"] is not False):
            continue
        start, end = _stamp(item["start_date"]), _stamp(item["end_date"])
        if not start <= time.time() < end:
            continue
        ticker = item["market_ticker"]
        # Never combine simultaneous programs or report one twice.
        result[ticker] = item if ticker not in result else None
    return result


def _label(m, series, close):
    date = datetime.fromtimestamp(close, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if series == _FAST:
        _check(m["strike_type"] == "greater_or_equal", "Unexpected BTC 15-minute rule.")
        return "BTC 15m up or flat at " + date
    word, key = {"less": ("below", "cap_strike"), "greater": ("above", "floor_strike")}[m["strike_type"]]
    return f"BTC {word} ${_number(m[key]):,} by {date}"


def _grid(bands):
    grid = []
    for band in bands:
        start, end, step = (_number(band[k]) for k in ("start", "end", "step"))
        _check(start == (grid[-1][1] if grid else 0) and start < end <= 1 and step > 0
               and (end - start) % step == 0, "Invalid price grid.")
        grid.append((start, end, step))
    _check(grid and grid[-1][1] == 1, "Incomplete price grid.")
    return tuple(grid)


def _bid(levels, grid, complement=False):
    _check(isinstance(levels, list), "Invalid order book side.")
    top = total = size = Decimal(0)
    for level in levels:
        _check(isinstance(level, list) and len(level) == 2
               and all(isinstance(v, str) for v in level), "Invalid order book level.")
        price, size = map(_number, level)
        _check(top < price < 1 and size > 0 and size % _CENT == 0, "Invalid order book level.")
        # V2 asks are quoted as YES dollars even though the book reports NO bids.
        ask_or_bid = 1 - price if complement else price
        _check(price % Decimal("0.0001") == 0 and any(
            start <= ask_or_bid <= end and (ask_or_bid - start) % step == 0
            for start, end, step in grid), "Off-grid price.")
        top = price
        total += size
    return top, size, total


def _book(client, prior, cutoff):
    # Client.get enforces the response HTTP Date. observed is the local
    # monotonic receipt time, not a matching-engine event timestamp.
    response = client.get("/markets/" + prior.ticker + "/orderbook")
    observed = time.monotonic()
    book = response["orderbook_fp"]
    yes, ysize, ydepth = _bid(book["yes_dollars"], prior.grid)
    no, nsize, ndepth = _bid(book["no_dollars"], prior.grid, complement=True)
    _check(yes + no <= 1, "Crossed order book.")
    if min(prior.until, prior.close) < time.time() + cutoff:
        raise NoQuote("Too near market close or incentive end.")
    if not qualifying_prices(yes, no) or min(ydepth, ndepth) < max(1, prior.target):
        raise NoQuote("No qualifying pair of whole-cent bids with sufficient spread and depth.")
    return Book(yes, no, ysize, nsize, ydepth, ndepth, observed)


def sample(client, prior: Quote) -> Book:
    """Fetch one fresh book for a previously validated market, without new selection."""
    try:
        _check(isinstance(prior, Quote) and prior.series in (_FAST, _POOL)
               and re.fullmatch(prior.series + r"-[A-Z0-9-]{1,80}", prior.ticker)
               and prior.grid and 0 < prior.until <= prior.close, "Expected a validated BTC quote.")
        return _book(client, prior, 125)
    except (KeyError, TypeError, AttributeError, OverflowError, DecimalException) as exc:
        raise ValueError("Incomplete or invalid order book.") from exc


def _terms(series, m, shard, program):
    ticker = m["ticker"]
    close = until = _stamp(m["close_time"])
    period, pool, target, pid = 0, Decimal(0), Decimal(0), ""
    if program:
        _check(program["event_ticker"] == m["event_ticker"], "Program and event disagree.")
        end = _stamp(program["end_date"])
        until = min(close, end)
        period = end - _stamp(program["start_date"])
        pool = _number(program["period_reward"]) / 10000  # centi-cents to shared USD
        target, pid = _number(program["target_size_fp"]), program["id"]
        _check(isinstance(pid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid)
               and target > 0 and pool > 0 and period > 0,
               "Missing incentive details.")
    terms = tuple(m.get(k) for k in ("rules_primary", "rules_secondary", "early_close_condition",
                                     "can_close_early", "strike_type", "floor_strike", "cap_strike"))
    _check(all(isinstance(v, (str, bool, int, float, type(None))) for v in terms),
           "Invalid market terms.")
    if program:
        terms += (end, _number(program.get("discount_factor_bps", 0)))
    return Quote(series, ticker, _label(m, series, close), shard, Decimal(0), Decimal(0),
                 until, pool, period, close, pid, target, _grid(m["price_ranges"]), terms)


def _read(client, series, prior=None, periodic=False):
    ticker = prior.ticker if prior is not None else None
    _check(series in (_FAST, _POOL), "Unsupported market series.")
    shard = _venue(client, series)
    programs = _programs(client) if series == _POOL else {}
    if ticker is None:
        markets = list(_rows(client, "/markets", "markets", status="open", series_ticker=series,
                             limit=1000))
    else:
        _check(re.fullmatch(series + r"-[A-Z0-9-]{1,80}", ticker), "Invalid market ticker.")
        markets = [client.get("/markets/" + ticker)["market"]]
        _check(markets[0]["ticker"] == ticker, "Unexpected market returned.")
    # Keep other markets visible for manual review if no reachable pool qualifies.
    def rank(m):
        bid = _number(m["yes_bid_dollars"])
        other = _number(m["no_bid_dollars"])
        program = programs.get(m["ticker"])
        reachable = series == _FAST or (program and incentive_reachable(
            _number(program["period_reward"]) / 10000, _number(program["target_size_fp"])))
        return (not reachable, min(bid, other) < _LOW, _stamp(m["close_time"]),
                abs(bid - other), m["ticker"])

    events = {}
    for m in (sorted(markets, key=rank) if ticker is None else markets):
        key, event = m["ticker"], m["event_ticker"]
        program = programs.get(key)
        if series == _POOL and not program:
            continue
        _check(re.fullmatch(series + r"-[A-Z0-9-]{1,80}", event)
               and re.fullmatch(event + r"-[A-Z0-9-]{1,80}", key)
               and m["exchange_index"] == shard and m["market_type"] == "binary"
               and _number(m["notional_value_dollars"]) == 1, "Unexpected contract identity.")
        if m["status"] != "active" or m.get("result") or _stamp(m["open_time"]) > time.time():
            continue
        if event not in events:
            events[event] = _event_ok(client, series, event, shard)
        if not events[event]:
            continue
        q = _terms(series, m, shard, program)
        if prior is not None:
            _check(q == replace(prior, yes=Decimal(0), no=Decimal(0)),
                   "BTC market or incentive terms changed.")
        try:
            book = _book(client, q, 125 if periodic else 150)
        except NoQuote:
            if prior is not None:
                raise
            continue
        return replace(q, yes=book.yes, no=book.no)
    raise ValueError("No qualifying BTC quote. Check time remaining, fees, spread, depth and program.")


def discover(client, series: str) -> Quote:
    """Find one live eligible BTC quote without placing an order."""
    try:
        return _read(client, series)
    except (KeyError, TypeError, AttributeError, OverflowError, DecimalException) as exc:
        raise ValueError("Incomplete or invalid Kalshi market information.") from exc


def refresh(client, prior: Quote) -> Quote:
    """Fail closed if the exact previously selected contract or terms changed."""
    _check(isinstance(prior, Quote), "Expected a BTC quote.")
    try:
        new = _read(client, prior.series, prior)
    except (KeyError, TypeError, AttributeError, OverflowError, DecimalException) as exc:
        raise ValueError("Incomplete or invalid Kalshi market information.") from exc
    _check(new == prior, "BTC quote or incentive changed. Review a new quote.")
    return new


def revalidate(client, prior: Quote) -> Quote:
    """Recheck venue, fees, program and contract. Only the two bid prices may move."""
    _check(isinstance(prior, Quote), "Expected a BTC quote.")
    if min(prior.until, prior.close) < time.time() + 125:
        raise NoQuote("Too near market close or incentive end.")
    try:
        return _read(client, prior.series, prior, periodic=True)
    except (KeyError, TypeError, AttributeError, OverflowError, DecimalException) as exc:
        raise ValueError("Incomplete or invalid Kalshi market information.") from exc
