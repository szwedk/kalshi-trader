"""Single authorized, bounded session for two Kalshi event-market series on macOS."""

import fcntl
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parent))

import kalshi_api
import markets
import fills

FAST, POOL = "KXBTC15M", "KXBTCPRICE"
MAX_CAP, CENT = D("50"), D("0.01")
PAIR_BUFFER = D("0.04")  # reserve two cents per contract on each side
ROOT = Path.home() / "Library" / "Application Support" / "Kalshi-Trader"
FINAL = {"canceled", "executed", "rejected"}


def log(*args, **kwargs):
    # Terminal I/O failure must not prevent cancellation.
    try:
        print(*args, **kwargs)
    except (OSError, ValueError):
        pass


class Halt(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Halt(message)


def money(text):
    s = text.strip()
    require(re.fullmatch(r"[0-9]{1,2}(?:[.][0-9]{1,2})?", s) and 0 < D(s) <= MAX_CAP,
            "Enter a positive dollar amount up to 50.00, with at most two decimals.")
    return D(s)


def fixed(value):
    require(isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,16}(?:[.][0-9]{1,8})?", value),
            "Kalshi returned an invalid amount.")
    return D(value)


def local_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%b %d %Y %H:%M:%S %Z")


@dataclass(frozen=True)
class Ticket:
    quote: markets.Quote
    count: int
    duration: int

    @property
    def gross(self):
        return (self.quote.yes + self.quote.no) * self.count

    @property
    def reserved(self):
        # Direct-member fills of 0.01 contracts at whole-cent prices have
        # exact 0.0001 cash precision. Keep a separate cushion on both legs.
        return self.gross + self.count * PAIR_BUFFER

    def requests(self, now):
        q = self.quote
        require(markets.qualifying_prices(q.yes, q.no), "Ticket prices fail the minimum spread or price rules.")
        expiry = min(now + self.duration, q.until - 120)
        require(expiry >= now + 20, "Too close to contract close or program end.")
        result = []
        # Both V2 prices are expressed in YES dollars. Buying NO for N means
        # offering YES at 1-N. Submit the cheaper exposure first.
        for side, cost in sorted([("bid", q.yes), ("ask", q.no)], key=lambda x: x[1]):
            price = cost if side == "bid" else 1 - cost
            result.append(dict(
                ticker=q.ticker, side=side, price=f"{price:.4f}", count=f"{self.count}.00",
                client_order_id=str(uuid.uuid4()), post_only=True, cancel_order_on_pause=True,
                self_trade_prevention_type="taker_at_cross", time_in_force="good_till_canceled",
                expiration_time=expiry, subaccount=0, exchange_index=-1,
            ))
        return result


def plan(quotes, cap, minutes=1):
    require(0 < cap <= MAX_CAP and cap == cap.quantize(CENT), "Invalid session limit.")
    require(1 <= len(quotes) <= 2 and len({q.series for q in quotes}) == len(quotes),
            "Choose one market from each selected series.")
    require(isinstance(minutes, int) and 1 <= minutes <= 10080, "Enter 1 to 10080 whole minutes.")
    result = []
    for q in quotes:
        require(q.series in (FAST, POOL) and q.ticker.startswith(q.series + "-")
                and markets.qualifying_prices(q.yes, q.no),
                f"Quote outside allowed bounds or spread below ${markets.MIN_SPREAD}.")
        # Split equally. Never recycle proceeds or shift unused funds between markets.
        count = int((cap / len(quotes)) // (q.yes + q.no + PAIR_BUFFER))
        require(count > 0, "Limit too small for one pair per market with reserves.")
        result.append(Ticket(q, count, 30 if q.series == FAST else minutes * 60))
    require(sum(t.reserved for t in result) <= cap, "Session budget exceeded.")
    return tuple(result)


def check_account(api, tickets, cap):
    shards = {t.quote.shard for t in tickets}
    require(len(shards) == 1, "The two markets no longer share a cash balance. Choose one.")
    shard = next(iter(shards))
    balance = api.get("/portfolio/balance", subaccount=0, exchange_index=shard)
    cash = fixed(balance["balance_dollars"])
    require(0 < cap <= min(cash, MAX_CAP) and sum(t.reserved for t in tickets) <= cap,
            f"Limit or reserves exceed available primary cash on exchange {shard} (${cash:.2f}).")
    for t in tickets:
        k = t.quote.ticker
        data = api.get("/portfolio/orders", subaccount=0, status="resting", ticker=k, limit=10)
        require(data["orders"] == [] and not data.get("cursor"), f"Existing order on {k}.")
        data = api.get("/portfolio/positions", subaccount=0, ticker=k, count_filter="position")
        rows = data["market_positions"]
        require(isinstance(rows, list) and not data.get("cursor") and all(
            p["ticker"] == k and fixed(p["position_fp"]) == 0 for p in rows),
            f"Existing or unresolved position on {k}.")
    return cash


@contextmanager
def journal(folder):
    """Local lock and durable intent log. Store no key, signature or balance."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Halt("A trading session is already running on this Mac.") from None
        db = sqlite3.connect(folder / "orders.sqlite", isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS orders(
                cid TEXT PRIMARY KEY, ticket TEXT NOT NULL, oid TEXT,
                status TEXT NOT NULL, filled TEXT NOT NULL DEFAULT '0', fees TEXT,
                created INTEGER NOT NULL)""")
            yield db
        finally:
            db.close()


@dataclass
class Order:
    payload: dict
    oid: str = ""
    status: str = "unknown"
    filled: D = D(0)
    fees: D = D(0)

    @property
    def cid(self):
        return self.payload["client_order_id"]

    @property
    def ticker(self):
        return self.payload["ticker"]

    @property
    def side(self):
        return "YES" if self.payload["side"] == "bid" else "NO"

    @property
    def terminal(self):
        return self.status in FINAL

    def save(self, db):
        db.execute("UPDATE orders SET oid=?, status=?, filled=?, fees=? WHERE cid=?",
                   (self.oid, self.status, str(self.filled), str(self.fees), self.cid))

    def submit(self, api, db):
        # A crash or ambiguous response leaves a durable unknown, never a retry.
        db.execute("INSERT INTO orders(cid,ticket,status,created) VALUES(?,?,?,?)",
                   (self.cid, json.dumps(self.payload), "unknown", int(time.time())))
        try:
            ack = api.create(self.payload)
        except kalshi_api.Rejected:
            self.status = "rejected"
            self.save(db)
            raise
        self.oid = ack["order_id"]
        self.save(db)
        require(fixed(ack["fill_count"]) == 0 and fixed(ack["remaining_count"]) == D(self.payload["count"]),
                "Unexpected initial fill or remainder. Checking actual orders.")
        print(f"Accepted  {self.ticker}  {self.side}  order {self.oid}  expires "
              f"{local_time(self.payload['expiration_time'])}", flush=True)

    def update(self, api, db):
        if self.oid:
            data = api.get("/portfolio/orders/" + self.oid)["order"]
        else:
            result = api.get("/portfolio/orders", subaccount=0, ticker=self.ticker, limit=100)
            rows = [r for r in result["orders"] if r.get("client_order_id") == self.cid]
            require(len(rows) == 1, "Cannot yet tie this submission to a Kalshi order.")
            data = rows[0]
        p = self.payload
        require(data["client_order_id"] == self.cid and data["ticker"] == self.ticker
                and (not self.oid or data["order_id"] == self.oid)
                and data.get("subaccount_number") in (None, 0)
                and data["book_side"] == p["side"] and data["type"] == "limit"
                and fixed(data["yes_price_dollars"]) == D(p["price"])
                and fixed(data["initial_count_fp"]) == D(p["count"]),
                "Order does not match the authorized ticket.")
        self.oid = data["order_id"]
        status = data["status"]
        fill, remain = fixed(data["fill_count_fp"]), fixed(data["remaining_count_fp"])
        fees = fixed(data["maker_fees_dollars"]) + fixed(data["taker_fees_dollars"])
        qty = D(p["count"])
        require(0 <= self.filled <= fill <= qty and 0 <= remain <= qty - fill
                and ((status == "resting" and remain > 0 and fill + remain == qty)
                     or (status == "canceled" and remain == 0)
                     or (status == "executed" and fill == qty and remain == 0)),
                "Incomplete or inconsistent order state.")
        if status == "resting":
            expiration = markets._stamp(data["expiration_time"])
            require(expiration == p["expiration_time"], "Expiry mismatch.")
        if (self.status, self.filled, self.fees) != (status, fill, fees):
            self.status, self.filled, self.fees = status, fill, fees
            self.save(db)
            log(f"{self.ticker}  {self.side}  {status}  filled {fill}/{qty}  fees ${fees:.6f}", flush=True)
        require(fees <= CENT and fixed(data["taker_fill_cost_dollars"]) == 0,
                "Unexpected fees or taker execution.")


def cleanup(api, db, orders, recovery=False):
    """Cancel own orders. Retry only a cancellation confirmed still necessary."""
    attempted = {}
    for round_index in range(4):
        for o in orders:
            if o.terminal:
                continue
            try:
                if recovery or not o.oid or attempted.get(o.oid):
                    o.update(api, db)  # verify exact ownership and current state
                if o.terminal:
                    continue
                n = attempted.get(o.oid, 0)
                if o.oid and (n == 0 or (n < 3 and o.status == "resting")):
                    attempted[o.oid] = n + 1
                    try:
                        api.cancel(o.oid, market_ticker=o.ticker)
                    except Exception:
                        log("Cancel unconfirmed. Checking Kalshi order status.")
                o.update(api, db)
            except Exception:
                continue
        if all(o.terminal for o in orders):
            break
        if round_index < 3:
            time.sleep(1)
    for o in orders:
        if not o.terminal:
            log(f"UNRESOLVED  {o.ticker}  {o.side}  client ID {o.cid}  "
                f"requested expiry {local_time(o.payload['expiration_time'])}")
            log("Check Kalshi open orders, fills and positions immediately. Cancel any remaining quote there.")


def receipt(orders):
    for ticker in dict.fromkeys(o.ticker for o in orders):
        group = [o for o in orders if o.ticker == ticker]
        if any(not o.terminal for o in group):
            print(f"{ticker}  Final exposure unknown. Verify directly in Kalshi.")
            continue
        yes = sum((o.filled for o in group if o.side == "YES"), D(0))
        no = sum((o.filled for o in group if o.side == "NO"), D(0))
        print(f"{ticker}  Final fills YES {yes} / NO {no}. Reported fees ${sum(o.fees for o in group):.6f}.")
        if yes != no:
            print(f"OPEN EXPOSURE  {abs(yes-no)} {'YES' if yes>no else 'NO'} contracts."
                  " Manage them in Kalshi. Stopping does not close positions.")
        elif yes:
            print("Filled quantities offset. Verify realized cash and any rewards in your Kalshi statement.")


def recover(api, db):
    rows = db.execute("SELECT ticket,oid,status,filled,fees FROM orders "
                      "WHERE status NOT IN ('canceled','executed','rejected','reviewed')").fetchall()
    if not rows:
        return False
    orders = [Order(json.loads(p), oid or "", s, D(n), D(f or "0")) for p,oid,s,n,f in rows]
    print("Prior session unresolved. Checking only its orders. No new trades this run.")
    for o in orders:
        try:
            o.update(api, db)
        except Exception:
            pass
        print(o.ticker, o.side, o.status, o.cid)
    if any(not o.terminal for o in orders):
        if input("Type CANCEL to request cancellation of remaining prior quotes, or Enter to skip > ") == "CANCEL":
            cleanup(api, db, orders, recovery=True)
    for o in orders:
        if not o.terminal and not o.oid and time.time() > o.payload["expiration_time"] + 60:
            print("This submission has no matched order record. Check Kalshi history, fills and positions.")
            if input(f"Only after verifying no live order for {o.cid}, type REVIEWED > ") == "REVIEWED":
                db.execute("UPDATE orders SET status='reviewed' WHERE cid=?", (o.cid,))
    print("Verify positions and fills for the whole prior run in Kalshi before any new session.")
    unresolved = db.execute("SELECT COUNT(*) FROM orders "
                            "WHERE status NOT IN ('canceled','executed','rejected','reviewed')").fetchone()[0]
    require(not unresolved, "Prior orders unresolved. Check Kalshi open orders and positions.")
    return True


def poll(api, db, order):
    # The authoritative read model can briefly lag a new order.
    for delay in (0, .35, .8):
        if delay:
            time.sleep(delay)
        try:
            order.update(api, db)
            return
        except kalshi_api.InvalidResponse:
            if delay == .8:
                raise


def watch(api, db, orders, tickets):
    announced = set()
    heartbeat = time.monotonic()
    last_refresh = heartbeat
    while any(not o.terminal for o in orders):
        for o in orders:
            if not o.terminal:
                poll(api, db, o)
        if all(o.terminal for o in orders):
            break
        for o in orders:
            if o.filled and o.cid not in announced:
                print("FILL  The opposite quote may never fill. No replacement or market exit.", flush=True)
                announced.add(o.cid)
            if o.status == "canceled" and time.time() < o.payload["expiration_time"] - 2:
                raise Halt("A quote was canceled early. Stopping the session.")
        remaining = min(o.payload["expiration_time"] for o in orders if not o.terminal) - time.time()
        if remaining < -3:
            raise Halt("Expiry unconfirmed. Requesting cancellation.")
        if time.monotonic() - last_refresh >= 60:
            for t in tickets:
                if t.quote.series == POOL and any(
                        not o.terminal and o.ticker == t.quote.ticker for o in orders):
                    try:
                        markets.refresh(api, t.quote)
                    except ValueError as err:
                        raise Halt("Incentive conditions changed. Canceling open quotes.") from err
            last_refresh = time.monotonic()
        if time.monotonic() - heartbeat >= 30:
            print(f"Watching {sum(not o.terminal for o in orders)} order(s). "
                  f"Next expiry in {max(0, int(remaining))}s.", flush=True)
            heartbeat = time.monotonic()
        time.sleep(1 if remaining <= 60 else 5)


def execute(api, db, tickets, cap):
    # The caller already obtained the user's local authorization for these terms.
    require(tickets and len(tickets) <= 2 and 0 < cap <= MAX_CAP
            and sum(t.reserved for t in tickets) <= cap, "Refusing an over-budget session.")
    orders = []
    started = time.monotonic()
    try:
        for ticket in tickets:
            require(time.monotonic() - started < 45, "Session startup timed out.")
            # Do not start another market once any earlier fill or problem is observed.
            for o in orders:
                poll(api, db, o)
            if any(o.filled or o.status != "resting" for o in orders):
                print("Skipping remaining markets after a fill or state change.")
                break
            try:
                quote = markets.refresh(api, ticket.quote)
            except ValueError as err:
                print(f"Skipped {ticket.quote.ticker}. {err}")
                continue
            require(quote == ticket.quote and time.monotonic() - started < 45,
                    "Quote changed or session startup timed out.")
            checked = time.monotonic()
            # Repeat after discovery, which can take several network trips.
            for o in orders:
                poll(api, db, o)
            if any(o.filled or o.status != "resting" for o in orders):
                print("Skipping remaining markets after a fill or state change.")
                break
            requests = ticket.requests(int(time.time()))
            for payload in requests:
                require(time.monotonic() - checked < 3 and payload["expiration_time"] - time.time() >= 10,
                        "Submission window elapsed.")
                order = Order(payload)
                orders.append(order)
                order.submit(api, db)
        if orders:
            print("Monitoring on Kalshi. Ctrl+C requests cancellation of outstanding orders.", flush=True)
            watch(api, db, orders, tickets)
        else:
            print("No orders submitted.")
    finally:
        if any(not o.terminal for o in orders):
            log("Stopping. Checking and canceling only this session's remaining orders.", flush=True)
            try:
                cleanup(api, db, orders)
            except KeyboardInterrupt:
                log("Finishing cancellation checks. A force quit can leave live orders.")
                cleanup(api, db, orders)
        receipt(orders)
        require(all(o.terminal for o in orders), "Unconfirmed order state. Check Kalshi immediately.")
        if any(o.filled for o in orders):
            try:
                fills.report(api, [o for o in orders if o.status != "rejected"])
            except Exception:
                log("Trade detail has not reconciled. Check your Kalshi fills and statement before relying on results.")


def show(tickets, cap, cash):
    print(f"\nREAL MONEY    Primary cash on selected exchange ${cash:.2f}    Your run limit ${cap:.2f}")
    for t in tickets:
        q = t.quote
        duration = min(t.duration, q.until - 120 - int(time.time()))
        require(duration >= 20, "Too near the cutoff. No orders submitted.")
        print(f"\n{q.ticker}    {q.label}")
        print(f"  Buy {t.count} YES at ${q.yes:.2f} each and {t.count} NO at ${q.no:.2f} each.")
        print(f"  Gross ${t.gross:.2f}    Reserved ${t.reserved:.2f}    Rest for up to {duration}s.")
        print(f"  A fill on the more expensive side alone can lose ${max(q.yes,q.no)*t.count:.2f}.")
        if q.series == POOL:
            ceiling = q.pool * (duration+1) / q.period_seconds
            print(f"  Shared period pool ${q.pool:.2f}. At 100% of both sides for this window, "
                  f"at most about ${ceiling:.4f} before payout rules.")
            print("  Assume zero rewards. Filled contracts can stay open long after the incentive ends.")
    print("  Reserves include a 2¢ cushion per contract per side. Standard maker fee checked at zero.")
    print(f"\nTotal reserved ${sum(t.reserved for t in tickets):.2f}. "
          "No retries of submissions, no refills or automatic exit.")
    print("Post-only orders are separate. One side may fill and lose its full cost. No verified edge.")
    print("Use only on your own eligible direct Kalshi account. Do not trade these markets elsewhere during this run.")
    print("Quotes that change at recheck will be skipped. Other approved pairs can still be submitted.")


def run(api, db):
    if recover(api, db):
        return
    choices = {"1": (FAST,), "2": (POOL,), "3": (FAST, POOL)}
    choice = input("1  BTC 15-minute     2  BTC liquidity incentive     3  Both\nSelect > ").strip()
    require(choice in choices, "No selection.")
    cap = money(input("Total USD limit for this run, at most 50.00, no dollar sign > "))
    minutes = 1
    if POOL in choices[choice]:
        print("Incentive orders stay at fixed prices even if BTC moves. They can fill while your Mac is offline.")
        raw = input("Maximum whole minutes to leave incentive orders open (1–10080) > ").strip()
        require(re.fullmatch(r"[0-9]{1,5}", raw) and 1 <= int(raw) <= 10080, "Invalid duration.")
        minutes = int(raw)
    print("Checking Kalshi market rules, programs, exchange status and order books.", flush=True)
    # Discover slower-moving markets first. If one series has no suitable book,
    # never redirect its budget to an unrequested ticker.
    quotes = []
    for series in reversed(choices[choice]):
        try:
            quotes.append(markets.discover(api, series))
        except ValueError as err:
            print(f"Unavailable  {series}  {err}")
    require(quotes, "No eligible quotes.")
    if len(quotes) < len(choices[choice]):
        print("One series unavailable. Its half stays unused.")
        tickets = plan(quotes, (cap / 2).quantize(CENT, rounding="ROUND_DOWN"), minutes)
    else:
        tickets = plan(list(reversed(quotes)), cap, minutes)
    cash = check_account(api, tickets, cap)
    show(tickets, cap, cash)
    token = f"LIVE {cap:.2f}"
    started = time.monotonic()
    confirm = input(f"Type {token} to authorize these orders on Kalshi, or Enter to quit > ")
    require(confirm == token, "No authorization. No orders submitted.")
    require(time.monotonic() - started < 90, "Ticket expired. No orders submitted.")
    if time.monotonic() - started < 1.05:
        time.sleep(1.05)
    check_account(api, tickets, cap)
    execute(api, db, tickets, cap)


if __name__ == "__main__":
    raise SystemExit("Open Start.command to use the local trading dashboard.")
