"""Mac-local Kalshi dashboard. The single execution worker owns all journal writes."""
import json
import os
import queue
import secrets
import sys
import threading
import time
from collections import deque
from decimal import Decimal as D
from pathlib import Path

if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parent))

import account_feed
import budget
import continuous
import engine
import gpt_api
import kalshi_api
import local_http
import local_keys
import pulse
import scan_feed
import trade


def valid(value, message="Invalid request."):
    if not value:
        raise trade.Halt(message)


def seconds():
    return int(time.time())


def pending(db):
    rows = db.execute("SELECT ticket,oid,status,filled,fees FROM orders "
                      "WHERE status NOT IN ('canceled','executed','rejected','reviewed')").fetchall()
    return [trade.Order(json.loads(p), oid or "", s, D(n), D(f or "0")) for p,oid,s,n,f in rows]


def ticket_data(tickets, cap, cash, uses_ai):
    lines = []
    for t in tickets:
        q = t.quote
        duration = min(t.duration, q.until - 120 - seconds())
        valid(duration >= 20, "No time left to review this contract.")
        lines.append(dict(ticker=q.ticker,label=q.label,count=t.count,yes=str(q.yes),no=str(q.no),
                          reserve=str(t.reserved),duration=duration,
                          risk=str(max(q.yes,q.no)*t.count),pool=str(q.pool),
                          ceiling=str(q.pool*(duration+1)/q.period_seconds) if q.period_seconds else None))
    return dict(id=secrets.token_urlsafe(18), expires=seconds()+45, items=lines, gpt=uses_ai,
                cash=str(cash),cap=f"{cap:.2f}",reserved=str(sum(t.reserved for t in tickets)))


class Desk:
    def __init__(self, db, directory=None, *, autostart=True):
        self.db = db
        self.directory = directory or trade.ROOT
        self.budget = budget.Budget(db)
        self.campaign = self.budget.state()
        self.auto = False
        self.detail = ""
        self.nonce = secrets.token_urlsafe(24)
        self.campaign_key = self.campaign.pop("account") if self.campaign else None
        self.current_key = None
        self.connection_id = secrets.token_urlsafe(16)
        self.had_orders = bool(db.execute("SELECT 1 FROM orders LIMIT 1").fetchone())
        self.lock = threading.RLock()
        self.commands = queue.Queue()
        self.stop = threading.Event()
        self.quit = threading.Event()
        self.phase = "offline"
        self.deadline = 0
        self.manual = False
        self.api = self.judge = self.scanner = None
        self.review = self.job = self.pulse = None
        self.books, self.issues = [], {}
        self.account = None
        self.account_time = 0
        self.account_error = ""
        self.error = ""
        self.logs = deque(maxlen=120)
        self.seq = 0
        self.last_seen = time.monotonic()
        if self.campaign and self.campaign["active"]:
            if (self.campaign["resume"] and not pending(db)
                    and not continuous.stopped(self.directory)):
                self.auto = True
                self.phase = "resuming"
                self.commands.put(("resume", {}))
            else:
                self.detail = ("Stopped. Check previous orders in Kalshi." if
                               pending(db) or D(self.campaign["reserved"]) else
                               "Continuous trading stopped. No automatic restart.")
                self.budget.stop(self.detail)
                self.campaign = self.budget.state()
                self.campaign.pop("account")
                self.error = self.detail
        self.worker = threading.Thread(target=self.loop, name="order-worker", daemon=True)
        if autostart:
            self.activate()

    def activate(self):
        # Login restoration can only run once the local control server is bound.
        threading.Thread(target=self.portfolio, name="portfolio", daemon=True).start()
        threading.Thread(target=self.watchdog, name="heartbeat", daemon=True).start()
        self.worker.start()

    def event(self, message):
        with self.lock:
            self.seq += 1
            self.logs.appendleft(dict(id=self.seq,ts=seconds(),text=str(message)[:480]))

    def notify(self, row):
        with self.lock:
            for b in self.books:
                if b["ticker"] == row["ticker"]:
                    b.update(row)

    def state(self):
        with self.lock:
            self.last_seen = time.monotonic()
            same = self.api is not None and self.current_key is not None and self.current_key == self.campaign_key
            return dict(ok=True,phase=self.phase,nonce=self.nonce,continuous=self.auto,
                        connection=self.connection_id,prior=self.had_orders or self.campaign is not None,
                        campaign=self.campaign if same else None,detail=self.detail if same or self.auto else "",
                        connected=self.api is not None,ai=self.judge is not None,
                        manual=self.manual,model=gpt_api.MODEL,account=self.account,account_time=self.account_time,
                        account_error=self.account_error,error=self.error,books=[dict(x) for x in self.books],
                        issues=dict(self.issues),logs=list(self.logs),review=self.review,now=seconds())

    def dispatch(self, action, body):
        if action == "state":
            return self.state()
        try:
            with self.lock:
                return self.command(action, body)
        except trade.Halt as err:
            return dict(ok=False,error=str(err))
        except Exception:
            return dict(ok=False,error="Invalid input. Check your settings.")

    def command(self, action, d):
        valid(not self.quit.is_set() and type(d) is dict)
        if action == "stop":
            self.stop.set()
            self.nonce = secrets.token_urlsafe(24)
            if self.auto:
                try:
                    continuous.persist_stop(self.directory)
                except OSError:
                    self.error = "Stop requested. Could not save stop switch. Check Kalshi directly."
            if self.phase not in ("preparing","running","review","stopping","continuous","starting","resuming"):
                return dict(ok=True)
            self.event("Stop requested. Checking any outstanding quotes.")
            if self.phase == "review":
                self.discard()
                self.phase = "idle"
            else:
                self.phase = "stopping"
            return dict(ok=True)
        if action == "connect":
            valid(self.phase == "offline" and set(d) == {"key_id","gpt_key"})
            valid(isinstance(d["key_id"],str) and 8 <= len(d["key_id"]) <= 128 and
                  isinstance(d["gpt_key"],str) and len(d["gpt_key"]) <= 520,
                  "Check your Kalshi key ID. Never enter a private key in this form.")
            self.phase = "connecting"
        elif action == "disconnect":
            valid(self.phase in ("idle","recovery"), "Stop the running session first.")
            self.phase = "disconnecting"
        elif action == "start":
            valid(self.phase == "idle" and self.api is not None and set(d) ==
                  {"mode","cap","resume","recycle","nonce"} and d["nonce"] == self.nonce,
                  "Invalid or stale Start request. Refresh the dashboard.")
            valid(d["mode"] in continuous.MODES and type(d["cap"]) is str
                  and type(d["resume"]) is bool and type(d["recycle"]) is bool)
            valid(trade.money(d["cap"]) >= continuous.MIN_START, "Enter at least $1.03 for a quote pair.")
            valid(self.account and not self.account_error and 0 <= time.time()-self.account_time < 15,
                  "Wait for a fresh account update.")
            self.nonce = secrets.token_urlsafe(24)
            continuous.marker(self.directory).unlink(missing_ok=True)
            self.stop.clear()
            self.auto = True
            self.detail = "Checking the account and the continuous limit."
            self.phase = "starting"
        elif action == "prepare":
            valid(self.phase == "idle" and set(d) == {"mode","cap","minutes","gpt","calls"},
                  "Wait for the current session to finish.")
            valid(d["mode"] in ("both","fast","pool") and isinstance(d["cap"],str))
            trade.money(d["cap"])
            valid(type(d["minutes"]) is int and 1 <= d["minutes"] <= 10080, "Invalid duration.")
            valid(type(d["gpt"]) is bool and (not d["gpt"] or self.judge is not None),
                  "Connect an OpenAI API key to enable GPT.")
            valid(type(d["calls"]) is int and 4 <= d["calls"] <= 600, "Invalid API request limit.")
            continuous.marker(self.directory).unlink(missing_ok=True)
            self.stop.clear()
            self.phase = "preparing"
        elif action == "confirm":
            valid(self.phase == "review" and self.review and self.job and not continuous.Gate(self).is_set(),
                  "This ticket is no longer active.")
            valid(d.get("id") == self.review["id"] and seconds()<self.review["expires"],
                  "Expired ticket. Request a new review.")
            valid(d.get("confirm") == "LIVE "+self.review["cap"],"Type the exact confirmation shown.")
            self.deadline = self.review["expires"]
            self.review = None
            self.phase = "running"
            self.event("You authorized this ticket. Rechecking cash, account orders and prices.")
        elif action == "recover":
            valid(self.phase == "recovery" and d == {"confirm":"CANCEL"})
            self.phase = "recovering"
        elif action == "reviewed":
            valid(self.phase == "recovery" and self.manual and d == {"confirm":"CHECKED"})
            self.phase = "recovering"
        else:
            raise trade.Halt("Unknown action.")
        self.error = ""
        self.commands.put((action, d))
        return dict(ok=True)

    def watchdog(self):
        while not self.quit.wait(1):
            with self.lock:
                if (self.phase in ("preparing","running","review","continuous","starting","resuming")
                        and continuous.stopped(self.directory)):
                    self.command("stop", {})
                    self.event("Mac stop switch detected.")
                if (not self.auto and self.phase in ("preparing","running","review")
                        and time.monotonic()-self.last_seen > 12):
                    self.command("stop", {})
                    self.event("Dashboard heartbeat lost. Stopping the active session.")
                if self.phase in ("idle", "recovery") and time.monotonic()-self.last_seen > 45:
                    self.command("disconnect", {})

    def portfolio(self):
        while not self.quit.wait(.5):
            with self.lock:
                api = self.api
                if api is None or self.phase in ("connecting","disconnecting","preparing"):
                    continue
            try:
                data = account_feed.AccountFeed(api).fetch()
                with self.lock:
                    if self.api is api:
                        self.account = data
                        self.account_time = seconds()
                        self.account_error = ""
            except Exception:
                with self.lock:
                    if self.api is api:
                        self.account_error = "Account update failed. Verify balances and orders in Kalshi."
                        self.account = None
                        if self.phase == "running" or (self.phase == "continuous" and
                                self.campaign and D(self.campaign["reserved"])):
                            self.error = "Account updates failed while quoting. Check orders and fills in Kalshi."
                            self.event(self.error)
                            self.command("stop", {})
            api = None
            self.quit.wait(3.5)

    def refresh(self):
        quotes = self.scanner.tick()
        with self.lock:
            self.books = [dict(b) for b in self.scanner.books]
            self.issues = dict(self.scanner.issues)
        return quotes

    def discard(self):
        self.job = self.review = None
        if self.pulse:
            self.pulse.close()
            self.pulse = None

    def prepare(self, data):
        cap = trade.money(data["cap"])
        series = {"fast":[trade.FAST], "pool":[trade.POOL], "both":[trade.FAST,trade.POOL]}[data["mode"]]
        self.event("Checking live books, contract terms, fees and primary cash.")
        found = {q.series:q for q in self.refresh()}
        quotes = [found[k] for k in series if k in found]
        valid(quotes, "No qualifying live quote. Check eligibility and market timing.")
        if data["gpt"]:
            self.pulse = pulse.Pulse(self.judge,data["calls"],self.notify,self.event,self.stop)
            quotes = self.pulse.screen(self.api,quotes)
        budget = cap
        if len(quotes) < len(series):
            budget = (cap/2).quantize(trade.CENT,rounding="ROUND_DOWN")
            self.event("One market unavailable. Its half of your limit remains unused.")
        tickets = trade.plan(quotes,budget,data["minutes"])
        cash = trade.check_account(self.api,tickets,cap)
        with self.lock:
            valid(not continuous.Gate(self).is_set(), "Stopped before approval.")
            self.review = ticket_data(tickets,cap,cash,data["gpt"])
            if self.pulse:
                fresh = min(self.pulse.reviews[q.ticker][0].observed for q in quotes)
                remaining = int(30 - (time.monotonic()-fresh))
                valid(remaining >= 10, "Market review expired. Check fresh quotes.")
                self.review["expires"] = min(self.review["expires"], seconds()+remaining)
            self.job = (tickets,cap)
            self.event("Ticket ready for review. No orders submitted yet.")
            self.phase = "review"

    def handle(self, action, data):
        if action in ("start","resume"):
            continuous.Runner(self).run(data if action == "start" else None)
        elif action == "connect":
            judge = gpt_api.Judge(data["gpt_key"]) if data["gpt_key"] else None
            api = local_keys.connect(data["key_id"])
            scanner = scan_feed.Scanner(api)
            unresolved = pending(self.db)
            key = continuous.bind_owner(self.db, api)
            with self.lock:
                self.nonce = secrets.token_urlsafe(24)
                self.current_key = key
                self.connection_id = secrets.token_urlsafe(16)
                self.manual = False
                self.api, self.judge, self.scanner = api, judge, scanner
                self.event("Kalshi authenticated. Primary account permissions verified.")
                self.phase = "recovery" if unresolved else "idle"
                for o in unresolved:
                    self.event(f"Unresolved prior order · {o.ticker} {o.side} · {o.cid}")
        elif action == "disconnect":
            self.discard()
            had_orders = bool(self.db.execute("SELECT 1 FROM orders LIMIT 1").fetchone())
            with self.lock:
                self.api = self.judge = self.scanner = self.account = None
                self.current_key = None
                self.connection_id = secrets.token_urlsafe(16)
                self.nonce = secrets.token_urlsafe(24)
                self.manual = False
                self.had_orders = had_orders
                self.detail = ""
                self.books, self.issues = [], {}
                self.account_time, self.account_error = 0, ""
                self.logs.clear()
                self.phase = "offline"
        elif action == "prepare":
            self.prepare(data)
        elif action == "confirm":
            try:
                gate = continuous.Gate(self)
                valid(not gate.is_set() and seconds() < self.deadline,
                      "Canceled or expired before execution. No orders submitted.")
                orders = engine.execute(self.api,self.db,*self.job,gate,self.notify,self.event,
                                        self.pulse, authorized_until=self.deadline)
                for o in orders:
                    self.event(f"{o.ticker} {o.side} · {o.status} · {o.filled} filled · fees ${o.fees:.6f}")
                self.event("Session ended. Check orders and any unmatched positions.")
            finally:
                self.discard()
                with self.lock:
                    self.phase = "recovery" if pending(self.db) else "idle"
                    if self.phase == "recovery":
                        self.error = "Unconfirmed order state. Check Kalshi immediately."
        elif action == "reviewed":
            # A pre-POST crash can leave an intent with no exchange order. Only
            # after expiry and direct human review, require a clean account read.
            items = pending(self.db)
            for o in items:
                valid(not o.oid and seconds() > o.payload["expiration_time"] + 60)
                r = self.api.get("/portfolio/orders",ticker=o.ticker,subaccount=0,limit=1000)
                valid(isinstance(r["orders"],list) and not r.get("cursor") and all(
                    row["status"] in ("executed","canceled") and row["client_order_id"] != o.cid
                    for row in r["orders"]), "Recheck the prior orders in Kalshi.")
                r = self.api.get("/portfolio/positions",ticker=o.ticker,subaccount=0,count_filter="position")
                valid(r["market_positions"] == [] and not r.get("cursor"),
                      "An open position needs review in Kalshi.")
            for o in items:
                self.db.execute("UPDATE orders SET status='reviewed' WHERE cid=?",(o.cid,))
            with self.lock:
                self.manual = False
                self.phase = "idle"
                self.event("Expired unmatched submissions marked reviewed. No trades submitted.")
        elif action == "recover":
            items = pending(self.db)
            trade.cleanup(self.api,self.db,items,recovery=True)
            with self.lock:
                self.phase = "recovery" if pending(self.db) else "idle"
                self.event("Recovery checked. Verify all outstanding orders and fills in Kalshi.")
                if self.phase == "recovery":
                    self.manual = all(not o.oid and seconds() > o.payload["expiration_time"] + 60
                                      for o in pending(self.db))
                    self.error = "Unresolved order. Check Kalshi directly. See the recovery steps in README."

    def loop(self):
        next_scan = 0
        while not self.quit.is_set():
            try:
                action, data = self.commands.get(timeout=.15)
            except queue.Empty:
                with self.lock:
                    if self.phase == "review" and self.review and seconds() >= self.review["expires"]:
                        self.discard()
                        self.phase = "idle"
                        self.event("Ticket expired without authorization.")
                if self.phase in ("idle","review","recovery") and time.monotonic() >= next_scan:
                    next_scan = time.monotonic()+1
                    try:
                        self.refresh()
                    except Exception:
                        with self.lock:
                            self.books, self.issues = [], {"feed":"Kalshi market data unavailable."}
                continue
            try:
                self.handle(action, data)
            except Exception as err:
                safe = (trade.Halt,kalshi_api.InvalidResponse,gpt_api.JudgeError,pulse.StopWatch)
                message = str(err) if isinstance(err,safe) else "Session stopped. Check Kalshi orders and positions."
                self.discard()
                with self.lock:
                    if self.auto:
                        self.stop.set()
                        try:
                            continuous.persist_stop(self.directory)
                        except OSError:
                            pass
                        self.auto = False
                    self.error = message
                    self.event(message)
                    self.phase = ("offline" if not self.api else "recovery" if pending(self.db) else "idle")
            finally:
                data = None
                next_scan = 0

    def shutdown(self):
        self.stop.set()
        self.quit.set()
        if self.worker.ident is not None:
            self.worker.join()
        self.discard()


def main():
    if sys.platform != "darwin" or sys.argv[1:] not in ([], ["--background"]):
        raise SystemExit("Use Start.command on your Mac.")
    os.umask(0o077)
    with trade.journal(trade.ROOT) as db:
        desk = Desk(db,autostart=False)
        local_http.serve(desk.dispatch,desk.shutdown,background="--background" in sys.argv,
                         directory=trade.ROOT,ready=desk.activate)


if __name__ == "__main__":
    main()
