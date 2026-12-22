"""One locally authorized continuous run. No model or web hooks in the order loop."""
from contextlib import contextmanager
from decimal import Decimal as D
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time

import engine
import kalshi_api
import markets
import scan_feed
import trade
import vault

MIN_START = D("1.03")
MIN_PAIR = D(".99")
MODES = {"fast": (trade.FAST,), "pool": (trade.POOL,), "both": (trade.FAST, trade.POOL)}


def fingerprint(api):
    # A public key can be registered under more than one API key ID.
    trade.require(api._verified, "Verify the Kalshi key before starting.")
    return hashlib.sha256(api._key_id.encode("ascii") + b"\0" +
                          api._key.public_key().public_bytes_raw()).hexdigest()


def marker(directory):
    return directory / "STOP"


def stopped(directory):
    try:
        marker(directory).lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def persist_stop(directory):
    fd = os.open(marker(directory), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Gate:
    def __init__(self, desk):
        self.desk = desk

    def set(self):
        self.desk.stop.set()

    def is_set(self):
        return (self.desk.stop.is_set() or self.desk.quit.is_set() or stopped(self.desk.directory))

    def wait(self, interval):
        end = time.monotonic() + interval
        while not self.is_set():
            delay = end-time.monotonic()
            if delay <= 0:
                return False
            self.desk.stop.wait(min(.25, delay))
        return True


@contextmanager
def keep_awake():
    """Prevent idle system sleep only while an authorized run is active."""
    process = None
    try:
        if sys.platform == "darwin":
            process = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                                       stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        yield process
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def unresolved(db):
    return bool(db.execute("SELECT 1 FROM orders WHERE status NOT IN "
                           "('canceled','executed','rejected','reviewed') LIMIT 1").fetchone())


def bind_owner(db, api):
    """The single order worker binds pending recovery to the login that created it."""
    identity = fingerprint(api)
    db.execute("""CREATE TABLE IF NOT EXISTS execution_owner(
                  id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL)""")
    if unresolved(db):
        prior = db.execute("SELECT identity FROM execution_owner WHERE id=1").fetchone()
        trade.require(prior and prior[0] == identity,
                      "Unresolved order. Reconnect the original Kalshi key. For an older installation, "
                      "check orders and complete recovery in the original version first.")
    db.execute("INSERT OR REPLACE INTO execution_owner(id,identity) VALUES(1,?)", (identity,))
    return identity


def exposed_since(db, since):
    # Do not enter a ticker again after a one-sided fill, even during read-model lag.
    balances = {}
    for payload, qty in db.execute("SELECT ticket,filled FROM orders WHERE created>=? AND "
                                   "status IN ('executed','canceled') AND CAST(filled AS REAL)>0", (since,)):
        p = json.loads(payload)
        k = p["ticker"]
        balances[k] = balances.get(k, D(0)) + (1 if p["side"] == "bid" else -1)*trade.fixed(qty)
    return {k for k,v in balances.items() if v}


def _eligible(q, mode, blocked):
    return (q.series in MODES[mode] and q.ticker not in blocked
            and q.until >= time.time() + 150 and markets.qualifying_prices(q.yes, q.no)
            and 1 - q.yes - q.no <= D(".05")
            and (q.series != trade.POOL or markets.incentive_reachable(q.pool, q.target)))


def pick(quotes, mode, last, blocked, remaining):
    """Select one pair at a time. Alternate eligible series when both are selected."""
    for q in sorted(quotes,key=lambda x:x.series == last):
        if not _eligible(q, mode, blocked):
            continue
        t = trade.Ticket(q, 1, 30 if q.series == trade.FAST else 60)
        if t.reserved <= remaining:
            return t
    return None


def fresh_cash(api):
    return trade.fixed(api.get("/portfolio/balance",subaccount=0)["balance_dollars"])


class Runner:
    """Created on the sole journal worker, once per start or safe login restoration."""
    def __init__(self, desk):
        self.d = desk
        self.budget = desk.budget
        self.gate = Gate(desk)
        self.saved = False
        self.last = None
        self.blocked = set()
        self.delay = 1

    def publish(self, text):
        state = self.budget.state()
        key = state.pop("account") if state else None
        with self.d.lock:
            self.d.campaign_key = key
            self.d.campaign = state
            self.d.detail = text

    def restore(self):
        state = self.budget.state()
        trade.require(state and state["active"] and state["resume"] and
                      D(state["reserved"]) == 0 and not unresolved(self.d.db),
                      "Automatic restart blocked. Review your previous run and any open orders.")
        trade.require(not self.gate.is_set(), "Stop switch is active.")
        # Login may precede network connectivity. Retry only read-only setup
        # for a short time. Auth failures always require review.
        for delay in (2, 5, 10, 20, 0):
            try:
                api = vault.load()
                break
            except kalshi_api.InvalidResponse as err:
                transient = str(err).startswith(("No valid response from Kalshi.",
                    "Kalshi returned HTTP 5", "Kalshi returned HTTP 429."))
                if not delay or not transient:
                    raise
                self.d.event("Waiting for Kalshi connectivity at login. No orders submitted.")
                trade.require(not self.gate.wait(delay), "Restart canceled.")
        trade.require(fingerprint(api) == state["account"], "Saved Kalshi key does not match this run.")
        key = bind_owner(self.d.db, api)
        self.saved = True
        with self.d.lock:
            self.d.current_key = key
            self.d.connection_id = secrets.token_urlsafe(16)
            self.d.api = api
            self.d.scanner = scan_feed.Scanner(api)
            self.d.event("Restored the existing limit after verifying the saved Kalshi key.")
        self.last = trade.FAST if state["cycles"] % 2 else None

    def start(self, config):
        d = self.d
        trade.require(not unresolved(d.db), "Previous order unresolved. Review Kalshi.")
        cap = trade.money(config["cap"])
        trade.require(cap >= MIN_START and cap <= fresh_cash(d.api),
                      "The limit must be at least $1.03 and within your primary cash balance.")
        identity = fingerprint(d.api)
        trade.require(not self.gate.is_set(), "Stopped before starting.")
        if config["resume"]:
            vault.save(d.api)
            self.saved = True
        trade.require(not self.gate.is_set(), "Stopped before starting.")
        self.budget.start(cap,config["mode"],config["resume"],identity,config["recycle"])
        d.event(f"Continuous trading authorized. Shared limit ${cap:.2f}. One contract per side.")

    def step(self):
        d = self.d
        self.delay = 1
        state = self.budget.state()
        trade.require(state["active"] and not D(state["reserved"]) and
                      fingerprint(d.api) == state["account"],"Authorization or reserve check failed.")
        remaining = D(state["remaining"])
        if remaining < MIN_PAIR:
            return "Limit reached. Too little remains for a new pair."
        quotes = d.refresh()
        if self.gate.is_set():
            return None
        with d.lock:
            account = d.account
            healthy = account and not d.account_error and 0 <= time.time()-d.account_time < 15
        if not healthy:
            self.publish("Waiting for a fresh account update. No new quotes.")
            return None
        blocked = self.blocked | {r["ticker"] for r in account["positions"]+account["orders"]}
        ticket = pick(quotes,state["mode"],self.last,blocked,remaining)
        if ticket is None:
            if remaining < MIN_START and any(_eligible(q, state["mode"], blocked) for q in quotes):
                return "Remaining budget is below the cost of an eligible pair."
            if trade.POOL in MODES[state["mode"]] and any(
                    q.series == trade.POOL and not markets.incentive_reachable(q.pool, q.target)
                    for q in quotes):
                self.publish("Skipping this incentive. One contract per side cannot reach the $1 payout. "
                             "Waiting for another eligible quote.")
                return None
            self.publish("Watching for the next eligible market. No orders working.")
            return None
        if self.gate.is_set():
            return None
        self.last = ticket.quote.series
        self.delay = 3
        self.budget.reserve((ticket,))
        self.publish(f"Checking and quoting {ticket.quote.ticker}")
        d.event(f"{ticket.quote.ticker} · 1 YES at ${ticket.quote.yes:.2f} and 1 NO at "
                f"${ticket.quote.no:.2f} · ${ticket.reserved:.2f} reserved.")
        # No next cycle is possible until the prior orders and charges reconcile.
        orders = engine.run_cycle(d.api,d.db,(ticket,),ticket.reserved,self.gate,d.notify,d.event)
        self.budget.finish(orders)
        net = sum(o.filled if o.side=="YES" else -o.filled for o in orders)
        if net:
            self.blocked.add(ticket.quote.ticker)
            d.event(f"OPEN EXPOSURE · {abs(net)} {'YES' if net>0 else 'NO'} on {ticket.quote.ticker}. "
                    "Skipping this contract for the rest of the run.")
        self.publish("Orders checked. Waiting before the next pair.")
        return None

    def run(self, config=None):
        d = self.d
        reason = "Stopped by user."
        suspend = False
        try:
            if config is None:
                self.restore()
            else:
                self.start(config)
            self.blocked = exposed_since(d.db, self.budget.state()["started"])
            with d.lock:
                if not self.gate.is_set():
                    d.phase = "continuous"
            self.publish("Watching eligible markets.")
            with keep_awake() as awake:
                while not self.gate.is_set():
                    trade.require(awake is None or awake.poll() is None, "Mac sleep prevention ended.")
                    prior = time.monotonic()
                    outcome = self.step()
                    if outcome:
                        reason = outcome
                        break
                    # Bound quote churn. Price changes can otherwise cause rapid resubmissions.
                    delay = self.delay if self.delay>1 else max(.1,prior+1-time.monotonic())
                    if self.gate.wait(delay):
                        break
            state = self.budget.state()
            if d.error:
                reason = d.error
            suspend = bool(d.quit.is_set() and not d.error and self.saved and state["resume"] and
                           not stopped(d.directory) and not unresolved(d.db))
        except Exception as exc:
            safe = (engine.CycleHalt, trade.Halt, kalshi_api.InvalidResponse)
            reason = str(exc) if isinstance(exc, safe) else "Continuous trading halted. Check Kalshi directly."
            with d.lock:
                d.error = reason
        finally:
            if not suspend:
                state = self.budget.state()
                if state and state["active"]:
                    self.budget.stop(reason)
                if self.saved:
                    try:
                        vault.forget()
                    except Exception:
                        d.event("Could not remove the saved Keychain item. Remove it in Keychain Access.")
                self.publish(reason)
                d.event(reason)
            with d.lock:
                d.auto = False
                d.phase = "recovery" if unresolved(d.db) and d.api else ("idle" if d.api else "offline")
