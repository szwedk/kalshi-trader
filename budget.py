"""Durable campaign spending limits for the local, single-writer order journal.

All stored amounts are integer millionths of a dollar. The controller must verify
the account before resuming and reconcile fills with the exchange before finish.
A pending batch disables resume, even if no submission appears in the journal.
"""
import json
import re
import threading
import time
from contextlib import contextmanager
from decimal import Decimal, localcontext
from sqlite3 import Row

import markets
import trade


_UNIT = 1_000_000
_CENT = _UNIT // 100
_MAX = int(trade.MAX_CAP * _UNIT)
_TOTALS = ("gross", "fees", "spread", "unmatched")
_MODES = {"fast": (trade.FAST,), "pool": (trade.POOL,), "both": (trade.FAST, trade.POOL)}
_LOCK = threading.RLock()


def _check(ok, message="Campaign records are inconsistent. Check Kalshi before continuing."):
    if not ok:
        raise trade.Halt(message)


def _units(value, scale=_UNIT):
    _check(type(value) is Decimal and value.is_finite() and 0 <= value <= 10_000,
           "Invalid campaign amount.")
    n = int(value * scale)
    _check(Decimal(n) / scale == value, "Campaign amount has excess precision.")
    return n


def _money(n):
    if n < 0:
        return "-" + _money(-n)
    digits = f"{n % _UNIT:06d}".rstrip("0").ljust(2, "0")
    return f"{n // _UNIT}.{digits}"


def _details(tickets):
    _check(type(tickets) is tuple and 1 <= len(tickets) <= 2, "Expected one or two tickets.")
    result = []
    for t in tickets:
        _check(type(t) is trade.Ticket, "Invalid campaign ticket.")
        q = t.quote
        _check(markets.qualifying_prices(q.yes, q.no), "New reservation fails the price or spread rules.")
        _check(q.series != trade.POOL or markets.incentive_reachable(q.pool, q.target),
               "One contract per side cannot reach the incentive minimum.")
        result.append(dict(ticker=q.ticker, series=q.series, count=t.count,
                           yes_cents=_units(q.yes, 100), no_cents=_units(q.no, 100),
                           seconds=t.duration))
    return result


def _validate_plan(items, mode):
    # Validate the durable format, including older reservations made at a 1¢
    # spread. Only new reservations pass through _details and its entry rules.
    _check(type(items) is list and 1 <= len(items) <= 2)
    total, seen = 0, set()
    for item in items:
        ticker, series = item["ticker"], item["series"]
        yes, no, count, duration = (item[k] for k in ("yes_cents","no_cents","count","seconds"))
        _check(series in _MODES[mode] and series not in seen and type(ticker) is str
               and ticker.startswith(series+"-") and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", ticker),
               "Unauthorized or duplicate campaign market.")
        _check(all(type(v) is int for v in (yes, no, count, duration))
               and 5 <= yes <= 95 and 5 <= no <= 95 and yes + no <= 99
               and 0 < count <= 500 and 20 <= duration <= (30 if series == trade.FAST else 604800),
               "Invalid quantity, price or lifetime.")
        seen.add(series)
        total += count * ((yes + no) * _CENT + _units(trade.PAIR_BUFFER))
    return total


def _debit(db, row, orders):
    """Verify exactly the attempted subset, including interrupted pairs and rejections."""
    items = json.loads(row["batch"])
    expected = {item["ticker"]: item for item in items}
    _check(type(orders) is list and len(orders) <= 2 * len(items), "Invalid campaign order list.")
    records = db.execute("""SELECT cid,ticket,oid,status,filled,fees FROM orders
                            WHERE rowid > ? LIMIT 5""", (row["watermark"],)).fetchall()
    # A stop after journaling but before submission can leave one definitive
    # local rejection out of run_cycle's submitted-order list.
    attempted = list(orders)
    reported = {o.cid for o in orders}
    for cid, ticket, oid, status, filled, paid in records:
        if cid not in reported and status == "rejected" and not oid:
            attempted.append(trade.Order(json.loads(ticket), status=status))
    _check(len(records) == len(attempted) <= 2 * len(items), "Campaign order history is incomplete.")
    journal = {record[0]: record[1:] for record in records}
    seen, quantities = set(), {}
    fees = 0
    for o in attempted:
        _check(type(o) is trade.Order and o.terminal and o.cid in journal,
               "Unknown or unconfirmed order. Reservation retained.")
        payload, oid, status, filled, paid = journal.pop(o.cid)
        p = o.payload
        _check(p == json.loads(payload) and o.status == status and o.oid == (oid or "")
               and o.filled == trade.fixed(filled) and o.fees == trade.fixed(paid),
               "Order differs from the durable journal.")
        _check(o.ticker in expected and p["side"] in ("bid","ask") and p["post_only"] is True
               and type(p["subaccount"]) is int and p["subaccount"] == 0,
               "Unreserved order or side.")
        item = expected[o.ticker]
        key = (o.ticker, p["side"])
        price = item["yes_cents"] if p["side"] == "bid" else 100 - item["no_cents"]
        _check(key not in quantities and trade.fixed(p["price"]) == Decimal(price) / 100
               and trade.fixed(p["count"]) == item["count"], "Order terms differ from reservation.")
        qty, fee = _units(o.filled, 100), _units(o.fees)
        full = item["count"] * 100
        _check(qty <= full and (qty > 0 or fee == 0) and
               ((status == "rejected" and qty == 0) or
                (status in ("executed", "canceled") and oid and oid not in seen
                 and (status == "canceled" or qty == full))), "Invalid terminal fill or fee.")
        seen.add(oid)
        quantities[key] = qty
        fees += fee
    gross = paired_cost = payout = 0
    for ticker, item in expected.items():
        # Hundredths of a contract times cents give ten-thousandths of a dollar.
        yes = quantities.get((ticker,"bid"), 0)
        no = quantities.get((ticker,"ask"), 0)
        gross += (yes * item["yes_cents"] + no * item["no_cents"]) * 100
        # Match only opposite fills on this ticker in this batch. Later
        # settlements, outside trades and incentive awards are not observed.
        pairs = min(yes, no)
        paired_cost += pairs * (item["yes_cents"] + item["no_cents"]) * 100
        payout += pairs * (_UNIT // 100)
    _check(0 <= paired_cost <= gross and paired_cost <= payout and gross + fees <= row["reserved"],
           "Fills or fees exceed the reservation. Check Kalshi.")
    debit = gross + fees - (paired_cost if row["recycle"] else 0)
    return debit, gross, fees, payout - paired_cost, gross - paired_cost


def _check_totals(row):
    if all(row[k] is None for k in _TOTALS):
        return  # A run started before totals were recorded.
    _check(all(type(row[k]) is int and row[k] >= 0 for k in _TOTALS))
    gross, fees, spread, unmatched = (row[k] for k in _TOTALS)
    paired_cost = gross - unmatched
    payout = paired_cost + spread
    _check(0 <= paired_cost <= gross and (gross or not fees)
           and gross + fees <= row["cycles"] * row["cap"]
           and gross % 100 == unmatched % 100 == 0
           and payout % (_UNIT // 100) == 0
           and payout <= 100 * spread <= 90 * payout
           and row["used"] == fees + (unmatched if row["recycle"] else gross))


class Budget:
    def __init__(self, db):
        self.db = db
        with self._transaction():
            db.execute("""CREATE TABLE IF NOT EXISTS campaigns (
                id INTEGER PRIMARY KEY, active INTEGER NOT NULL, mode TEXT NOT NULL,
                cap INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
                reserved INTEGER NOT NULL DEFAULT 0, recycle INTEGER NOT NULL,
                resume INTEGER NOT NULL, account TEXT NOT NULL, cycles INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '', started INTEGER NOT NULL, batch TEXT, watermark INTEGER
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active_campaign
                          ON campaigns(active) WHERE active=1""")
            # Nullable for pre-upgrade runs. Adding to NULL keeps their totals
            # unavailable even after a restart, avoiding a partial-run summary.
            columns = {r[1] for r in db.execute("PRAGMA table_info(campaigns)")}
            if not columns.intersection(_TOTALS):
                for name in _TOTALS:
                    db.execute(f"ALTER TABLE campaigns ADD COLUMN {name} INTEGER")
            else:
                _check(columns.issuperset(_TOTALS))
            # Local connection proof disappears on crash. A later process must
            # never interpret absent submissions as a verified, empty cycle.
            db.execute("""CREATE TEMP TABLE IF NOT EXISTS live_reservation(
                          campaign INTEGER NOT NULL, cycle INTEGER NOT NULL)""")

    @contextmanager
    def _transaction(self, write=True):
        # The journal's connection is shared with the dashboard reader.
        with _LOCK, localcontext() as ctx:
            ctx.prec = 40
            started = False
            try:
                if write:
                    _check(not self.db.in_transaction, "Journal transaction already open.")
                    self.db.execute("BEGIN IMMEDIATE")
                    started = True
                yield
                if started:
                    self.db.execute("COMMIT")
            except BaseException as exc:
                if started:
                    try:
                        if self.db.in_transaction:
                            self.db.execute("ROLLBACK")
                    except Exception:
                        raise trade.Halt("Campaign rollback failed. Check Kalshi.") from None
                if isinstance(exc, trade.Halt) or not isinstance(exc, Exception):
                    raise
                raise trade.Halt("Campaign accounting failed. Check Kalshi before continuing.") from None

    def _latest(self):
        cursor = self.db.cursor()
        cursor.row_factory = Row
        r = cursor.execute("SELECT * FROM campaigns ORDER BY id DESC LIMIT 1").fetchone()
        if r is None:
            return None
        _check(r["mode"] in _MODES and re.fullmatch(r"[0-9a-fA-F]{64}", r["account"])
               and all(r[k] in (0,1) for k in ("active","resume","recycle"))
               and all(type(r[k]) is int and r[k] >= 0
                       for k in ("cap","reserved","used","cycles","started"))
               and 0 < r["cap"] <= _MAX and r["cap"] % _CENT == 0
               and r["used"] + r["reserved"] <= r["cap"] and type(r["reason"]) is str)
        if r["reserved"]:
            _check(type(r["watermark"]) is int and r["watermark"] >= 0
                   and _validate_plan(json.loads(r["batch"]),r["mode"]) == r["reserved"])
        else:
            _check(r["watermark"] is None and r["batch"] is None)
        _check_totals(r)
        return r

    def state(self):
        with self._transaction(write=False):
            r = self._latest()
            if r is None:
                return None
            return dict(active=bool(r["active"]), mode=r["mode"], cap=_money(r["cap"]),
                        used=_money(r["used"]), reserved=_money(r["reserved"]),
                        remaining=_money(r["cap"]-r["used"]-r["reserved"]),
                        recycle=bool(r["recycle"]),
                        totals=None if r["gross"] is None else {k:_money(r[k]) for k in _TOTALS},
                        downside=None if r["gross"] is None or r["reserved"] else
                            _money(r["spread"] - r["fees"] - r["unmatched"]),
                        resume=bool(r["active"] and r["resume"] and not r["reserved"]),
                        account=r["account"], cycles=r["cycles"], reason=r["reason"], started=r["started"])

    def start(self, cap, mode, resume, account, recycle=False):
        """Called only for a new manual authorization. Never resets an active campaign."""
        with self._transaction():
            amount = _units(cap, 100) * _CENT
            _check(0 < amount <= _MAX and mode in _MODES and type(resume) is bool
                   and type(recycle) is bool and type(account) is str
                   and re.fullmatch(r"[0-9a-fA-F]{64}", account), "Invalid campaign authorization.")
            previous = self._latest()
            _check(previous is None or not previous["active"], "A campaign is already active.")
            self.db.execute("""INSERT INTO campaigns(active,mode,cap,resume,account,recycle,started,
                                                      gross,fees,spread,unmatched)
                               VALUES(1,?,?,?,?,?,?,0,0,0,0)""", (mode,amount,resume,account,recycle,int(time.time())))

    def reserve(self, tickets):
        with self._transaction():
            r = self._latest()
            _check(r is not None and r["active"] and not r["reserved"],
                   "Campaign inactive or a prior reservation is unresolved.")
            details = _details(tickets)
            amount = _validate_plan(details, r["mode"])
            _check(amount == sum(_units(t.reserved) for t in tickets)
                   and amount <= r["cap"]-r["used"], "Insufficient remaining campaign budget.")
            high = self.db.execute("SELECT COALESCE(MAX(rowid),0) FROM orders").fetchone()[0]
            self.db.execute("UPDATE campaigns SET reserved=?,batch=?,watermark=? WHERE id=?",
                            (amount,json.dumps(details),high,r["id"]))
            self.db.execute("DELETE FROM temp.live_reservation")
            self.db.execute("INSERT INTO temp.live_reservation VALUES(?,?)", (r["id"], r["cycles"]))

    def finish(self, orders):
        """Called after the engine has independently verified the fills and fees."""
        with self._transaction():
            r = self._latest()
            _check(r is not None and r["active"] and r["reserved"], "No active reservation.")
            _check(self.db.execute("SELECT 1 FROM temp.live_reservation WHERE campaign=? AND cycle=?",
                                   (r["id"], r["cycles"])).fetchone(),
                   "Interrupted cycle. Verify Kalshi orders and fills directly.")
            amounts = _debit(self.db, r, orders)
            updated = self.db.execute("""UPDATE campaigns SET used=used+?,cycles=cycles+1,
                                      gross=gross+?,fees=fees+?,spread=spread+?,unmatched=unmatched+?,
                                      reserved=0,batch=NULL,watermark=NULL WHERE id=?""", (*amounts,r["id"]))
            _check(updated.rowcount == 1)
            self._latest()  # Validate totals and budget together before commit.
            self.db.execute("DELETE FROM temp.live_reservation")

    def stop(self, reason):
        with self._transaction():
            r = self._latest()
            _check(r is not None and type(reason) is str, "Missing campaign or stop reason.")
            self.db.execute("UPDATE campaigns SET active=0,resume=0,reason=? WHERE id=?", (reason,r["id"]))
