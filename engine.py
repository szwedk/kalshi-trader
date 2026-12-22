"""One approved session. The caller owns the journal lock, UI, and optional Pulse."""
import time
from dataclasses import replace
from decimal import Decimal

import fills
import kalshi_api
import markets
import trade


class _Halt(Exception):
    """Messages here are local constants, never exception text from a service."""


class _EndQuote(_Halt):
    """An ordinary change in market conditions, not an operational failure."""


class CycleHalt(Exception):
    """Do not authorize another cycle. Check all outstanding orders and fills."""


def _guard(ok, message):
    if not ok:
        raise _Halt(message)


def _validate(db, tickets, cap):
    _guard(isinstance(cap, Decimal) and cap.is_finite() and 0 < cap <= trade.MAX_CAP
           and cap == cap.quantize(trade.CENT) and 1 <= len(tickets) <= 2,
           "Invalid session limit or number of markets.")
    # Reuse the launcher's series, cent-grid, spread and per-market budget checks.
    # A smaller approved size stays smaller, including when one series was skipped.
    limits = trade.plan([t.quote for t in tickets], cap)
    for t, limit in zip(tickets, limits):
        _guard(isinstance(t, trade.Ticket) and type(t.count) is int and 0 < t.count <= limit.count
               and type(t.duration) is int and 20 <= t.duration <= (
                   30 if t.quote.series == trade.FAST else 604800),
               "Invalid approved quantity or duration.")
    _guard(not db.execute("SELECT 1 FROM orders WHERE status NOT IN "
                          "('canceled','executed','rejected','reviewed') LIMIT 1").fetchone(),
           "UNRESOLVED prior order. Check orders and positions in Kalshi before trading.")


class _Session:
    def __init__(self, api, db, stop, notify, event, review, authorized_until=None):
        self.deadline = authorized_until
        self.api, self.db, self.stop = api, db, stop
        self.notify, self.event, self.review = notify, event, review
        self.orders = []
        self.seen = {}
        self.started = time.monotonic()
        self.checked = self.started
        self.last_refresh = self.started

    def _running(self):
        _guard(not self.stop.is_set(), "Stop requested.")

    def _tell(self, message):
        # Losing the dashboard must never prevent cancellation or leave a
        # subsequent order running without a way to follow it.
        try:
            self.event(message)
        except Exception:
            self.stop.set()
            trade.log(message)

    def _changed(self, order):
        state = order.status, order.filled, order.fees
        if self.seen.get(order.cid) != state:
            self.seen[order.cid] = state
            self._tell(f"{order.ticker} {order.side} {order.status}. "
                       f"Filled {order.filled}/{order.payload['count']}, fees ${order.fees:.6f}.")

    def _poll(self):
        for order in self.orders:
            if order.terminal:
                continue
            self._running()
            if order.status == "unknown":
                trade.poll(self.api, self.db, order)  # allow initial read-model lag
            else:
                order.update(self.api, self.db)
            self._changed(order)
            _guard(order.fees == 0, "Unexpected fee on a maker order.")
            _guard(order.status != "canceled" or time.time() >= order.payload["expiration_time"] - 2,
                   "An order was canceled early.")
            _guard(order.terminal or time.time() < order.payload["expiration_time"] + 3,
                   "Expiry could not be confirmed.")

    def _books(self, quotes):
        self._running()
        self.checked = time.monotonic()
        if self.review is not None:
            # Pulse samples, compares against the approved pair and publishes.
            # Its output may veto a session. It cannot choose orders or prices.
            self.review.tick(self.api, quotes, active=True)
        else:
            for q in quotes:
                self._running()
                b = markets.sample(self.api, q)
                self.notify(dict(ticker=q.ticker, yes=f"{b.yes:.4f}", no=f"{b.no:.4f}",
                                 yes_size=str(b.yes_size), no_size=str(b.no_size),
                                 ts=int(time.time())))
                _guard(0 <= time.monotonic() - b.observed < 3, "Stale price sample.")
                if (b.yes, b.no) != (q.yes, q.no):
                    raise _EndQuote("Best prices moved.")
                if min(b.yes_depth, b.no_depth) < max(1, q.target):
                    raise _EndQuote("Insufficient order book depth.")
        self._running()
        _guard(0 <= time.monotonic() - self.checked < 3, "Book check took too long.")

    def create(self, payload):
        # Order.submit records its intent first. Check stop once more *after*
        # the durable write, directly before the only outbound create call.
        now = time.monotonic()
        if (self.stop.is_set() or (self.deadline is not None and time.time() >= self.deadline)
                or not 0 <= now - self.started < 45
                or not 0 <= now - self.checked < 3
                or payload["expiration_time"] - time.time() < 10):
            raise kalshi_api.Rejected("Stopped before sending the order.")
        return self.api.create(payload)

    def _recheck(self, q):
        return markets.refresh(self.api, q)

    def _post(self, approved):
        # Complete all potentially slow venue/fee checks before opening risk.
        quotes = []
        for t in approved:
            self._running()
            q = t.quote
            try:
                if self._recheck(q) == q:
                    quotes.append(q)
                    continue
            except ValueError:
                pass
            self._tell(f"Skipped {q.ticker}. Price, liquidity or market terms failed recheck.")
        if not quotes:
            return
        self._running()
        if self.review is not None:
            self.review.start_watch()
        active = []
        for t in approved:
            if t.quote not in quotes:
                continue
            active.append(t.quote)
            for payload in t.requests(int(time.time())):
                self._poll()
                if any(o.filled or o.status != "resting" for o in self.orders):
                    self._tell("Fill or order change detected. No more orders will be sent.")
                    return
                self._books(active)
                _guard(time.monotonic() - self.started < 45, "Order review window expired.")
                self._running()
                _guard(self.deadline is None or time.time() < self.deadline, "Authorization expired.")
                order = trade.Order(payload)
                self.orders.append(order)
                order.submit(self, self.db)
                self._tell(f"{order.ticker} {order.side} accepted. "
                           f"Expires {trade.local_time(payload['expiration_time'])}.")

    def run(self, tickets, cap):
        self._running()
        _validate(self.db, tickets, cap)
        trade.check_account(self.api, tickets, cap)
        self._post(tickets)
        while any(not o.terminal for o in self.orders):
            started = time.monotonic()
            self._poll()
            active = {o.ticker for o in self.orders if not o.terminal}
            if not active:
                return
            quotes = [t.quote for t in tickets if t.quote.ticker in active]
            if started - self.last_refresh >= 60:
                for q in quotes:
                    self._running()
                    _guard(self._recheck(q) == q, "Market terms or prices changed.")
                self.last_refresh = started
            self._books(quotes)
            self.stop.wait(max(0, started + 1 - time.monotonic()))

    def finish(self):
        if any(not o.terminal for o in self.orders):
            self._tell("Checking and canceling this session's outstanding orders.")
            for attempt in range(2):
                try:
                    trade.cleanup(self.api, self.db, self.orders, recovery=bool(attempt))
                    break
                except (KeyboardInterrupt, Exception):
                    # Re-read ownership and status before attempting a second
                    # pass. Even a second interruption must show pending risk.
                    self._tell("Cleanup interrupted. Verify your orders in Kalshi.")
        if not self.orders:
            self._tell("No orders submitted.")
            return
        for order in self.orders:
            self._changed(order)
        pending = [o for o in self.orders if not o.terminal]
        if pending:
            for order in pending:
                self._tell(f"UNRESOLVED {order.ticker} {order.side}. Check and cancel any open "
                           "order in Kalshi immediately. Verify fills and positions.")
        for k in dict.fromkeys(o.ticker for o in self.orders):
            net = sum(o.filled if o.side == "YES" else -o.filled for o in self.orders if o.ticker == k)
            if net:
                self._tell(f"OPEN EXPOSURE {k} {abs(net)} {'YES' if net > 0 else 'NO'} reported. "
                           "Canceling orders does not close a filled position.")
        if not pending and any(o.filled for o in self.orders):
            try:
                fills.report(self.api, [o for o in self.orders if o.status != "rejected"],
                             emit=self._tell)
            except Exception:
                self._tell("UNVERIFIED fills or fees. Review your Kalshi statement.")
            else:
                self._tell("Order fills and fees reconciled. Incentive payments excluded.")


def execute(api, db, tickets, cap, stop, notify, event, review=None, authorized_until=None) -> list[trade.Order]:
    """Submit only these pre-authorized tickets, returning all attempted orders.

    A nonterminal result requires operator review. The caller must hold trade.journal
    until this function has returned, including while the dashboard is closing.
    """
    session = _Session(api, db, stop, notify, event, review, authorized_until)
    try:
        session.run(tuple(tickets), cap)
    except _Halt as exc:
        session._tell(str(exc))
    except kalshi_api.Rejected:
        session._tell("Order rejected or stopped before transmission. No resubmission.")
    except (kalshi_api.InvalidResponse, OSError):
        session._tell("Connection or Kalshi response failed. Checking outstanding orders.")
    except (markets.NoQuote, ValueError):
        session._tell("Price, liquidity, fee or contract check failed.")
    except trade.Halt:
        session._tell("Account, budget or order safety check failed.")
    except KeyboardInterrupt:
        session._tell("Stop requested.")
    except Exception:
        session._tell("Monitoring or safety check failed. Stopping.")
    finally:
        session.finish()
    return session.orders


class _Cycle(_Session):
    """Strict, one-contract path for a controller that may request more cycles."""

    def __init__(self, api, db, stop, notify, event):
        super().__init__(api, db, stop, notify, event, None)
        self.wall = time.time()
        self.last = self.started
        self.blocked = None
        self.lost_events = False

    def _tell(self, message):
        try:
            self.event(message)
        except Exception:
            self.lost_events = True
            self.stop.set()
            trade.log(message)

    def _clock(self):
        # On some platforms monotonic time can pause during system sleep.
        now = time.monotonic()
        wall = time.time()
        _guard(0 <= now - self.last < 5 and wall >= self.wall
               and abs((wall - self.wall) - (now - self.last)) < 2,
               "Clock jump or monitoring interruption.")
        self.last, self.wall = now, wall

    def _running(self):
        self._clock()
        if self.stop.is_set():
            raise _EndQuote("Stop requested.")

    def _recheck(self, q):
        try:
            fresh = markets.revalidate(self.api, q)
        except markets.NoQuote:
            raise _EndQuote("No eligible book or time window.") from None
        except ValueError:
            # _Session._post skips ValueError. Never silently skip corrupt
            # market data, changed fees, a paused exchange, or missing terms.
            raise _Halt("Market terms, fees or venue could not be confirmed.") from None
        finally:
            self._clock()
        _guard(replace(fresh, yes=q.yes, no=q.no) == q, "Market terms changed.")
        if fresh != q or q.until - time.time() < 140:
            raise _EndQuote("Best prices or order window changed.")
        return fresh

    def _books(self, quotes):
        started = time.time()
        try:
            super()._books(quotes)
        except markets.NoQuote:
            raise _EndQuote("No qualifying spread or depth.") from None
        finally:
            self._clock()
            _guard(0 <= time.time() - started < 3 and 0 <= self.last - self.checked < 3,
                   "Book check took too long.")

    def _poll(self):
        for order in self.orders:
            if order.terminal:
                continue
            # The read model may briefly lag a successful create. Only retry
            # this exact initial GET by acknowledged ID, never the submission.
            for delay in (0.25, 0.5, None):
                self._running()
                try:
                    order.update(self.api, self.db)
                    break
                except kalshi_api.InvalidResponse as exc:
                    if (delay is None or order.status != "unknown" or not order.oid
                            or type(exc) is not kalshi_api.InvalidResponse
                            or str(exc) != "Kalshi returned HTTP 404."):
                        raise
                    self._running()
                    self.stop.wait(delay)
            self._clock()
            self._changed(order)
            _guard(order.fees == 0, "Unexpected maker fee.")
            if order.status == "canceled":
                raise _EndQuote("Order canceled or expired.")
            if not order.terminal and time.time() >= order.payload["expiration_time"]:
                raise _EndQuote("Order reached expiry.")

    def create(self, payload):
        try:
            self._clock()
        except _Halt:
            # Record a definitive local rejection instead of an ambiguous POST.
            raise kalshi_api.Rejected("Clock check failed before transmission.") from None
        if self.stop.is_set():
            self.blocked = payload["client_order_id"]
            raise kalshi_api.Rejected("Stopped before transmission.")
        ack = super().create(payload)
        oid = ack["order_id"]
        _guard(isinstance(oid, str) and oid and all(o.oid != oid for o in self.orders)
               and ack.get("client_order_id", payload["client_order_id"]) == payload["client_order_id"],
               "Missing or inconsistent order acknowledgment.")
        return ack

    def _close(self, o):
        """One cancel attempt per owned live order, then authoritative readback."""
        if o.terminal:
            return
        failed = False
        if not o.oid:
            o.update(self.api, self.db)  # resolve unknown intent by exact client ID
            if o.terminal:
                return
        else:
            try:
                row = self.api.get("/portfolio/orders/" + o.oid)["order"]
            except (kalshi_api.InvalidResponse, OSError):
                # A read outage must not suppress the single cancel attempt
                # for an ID already acknowledged by the exchange.
                failed = True
            else:
                _guard(row["order_id"] == o.oid and row["client_order_id"] == o.cid
                       and row["ticker"] == o.ticker and row["book_side"] == o.payload["side"]
                       and row.get("subaccount_number") in (None, 0), "Unverified order identity.")
                if row["status"] in trade.FINAL:
                    o.update(self.api, self.db)
                    return
                failed = row["status"] != "resting"
        _guard(isinstance(o.oid, str) and o.oid, "Unverified order identity.")
        try:
            self.api.cancel(o.oid, market_ticker=o.ticker)
        finally:
            o.update(self.api, self.db)
        _guard(not failed, "Status read failed during cancellation.")

    def finish(self):
        failure = None
        for order in self.orders:
            try:
                self._close(order)
            except (Exception, KeyboardInterrupt):
                failure = "Cancellation or final order check failed."
            self._changed(order)
        if any(not o.terminal for o in self.orders):
            raise CycleHalt("UNRESOLVED order. Check Kalshi orders and positions immediately.")
        filled = [o for o in self.orders if o.filled]
        if filled:
            try:
                fills.report(self.api, [o for o in self.orders if o.status != "rejected"],
                             emit=self._tell)
            except (Exception, KeyboardInterrupt):
                raise CycleHalt("Fill or fee reconciliation failed. Check Kalshi directly.") from None
        if any(o.fees != 0 or o.status == "rejected" for o in self.orders):
            failure = "Unexpected fees or rejected order. Check Kalshi directly."
        if self.lost_events:
            failure = "Dashboard activity reporting failed."
        if failure:
            raise CycleHalt(failure)
        self._clock()


def run_cycle(api, db, tickets, cap, stop, notify, event) -> list[trade.Order]:
    """Run one already-authorized, one-contract-per-side cycle without write retries.

    The controller holds trade.journal for the entire session, supplies fresh
    tickets, and owns the session deadline, aggregate budget and exposure rules.
    A normal return contains every submitted, confirmed terminal order, including
    partial fills. It may be empty on a changed book or stop. A normal return
    does not imply paired fills. Inspect the returned orders before proceeding.

    CycleHalt means do not launch another cycle. An attempted order can exist
    even on failure. The intent journal and Kalshi are authoritative for recovery.
    """
    session = _Cycle(api, db, stop, notify, event)
    failure = None
    try:
        tickets = tuple(tickets)
        _guard(all(type(t) is trade.Ticket and t.count == 1 for t in tickets),
               "A cycle requires one contract per side.")
        if tickets:
            session.run(tickets, cap)
    except _EndQuote as exc:
        session._tell(str(exc))
    except kalshi_api.Rejected:
        if session.blocked and session.orders and session.orders[-1].cid == session.blocked:
            session.orders.pop()  # journaled local stop, never submitted
        else:
            failure = "Order rejected. No resubmission."
    except (kalshi_api.InvalidResponse, OSError):
        failure = "Kalshi connection or response failed. Check orders before restarting."
    except trade.Halt:
        failure = "Account, order or execution check failed. Verify your orders and positions."
    except _Halt as exc:
        failure = str(exc)
    except (Exception, KeyboardInterrupt):
        failure = "Order cycle interrupted or invalid data received."
    finally:
        try:
            session.finish()
        except CycleHalt as exc:
            failure = str(exc)
        except _Halt as exc:
            failure = failure or str(exc)
        except (Exception, KeyboardInterrupt):
            failure = "Cleanup interrupted. Verify Kalshi orders and positions immediately."
    if failure:
        session._tell(failure)
        raise CycleHalt(failure)
    return session.orders
