"""Public quote feed for one dashboard worker. No account or order calls."""
import time
from dataclasses import dataclass, replace
from typing import Optional

import markets


_SERIES = ("KXBTC15M", "KXBTCPRICE")
_CHECK_SECONDS = 45
_FRESH_SECONDS = 3
_CUTOFF = 150  # same minimum time as markets.discover / refresh


@dataclass
class _Slot:
    quote: Optional[markets.Quote] = None
    checked: float = 0
    checked_wall: float = 0
    retry: float = 0
    delay: int = 2
    misses: int = 0
    message: str = "Waiting for a fresh quote."

    def fail(self, message):
        self.quote = None
        self.misses = 0
        self.message = message
        self.retry = time.monotonic() + self.delay
        self.delay = min(20, self.delay * 2)

    def current(self):
        # Check wall time too: on a Mac the monotonic clock may pause during sleep.
        return (0 <= time.monotonic() - self.checked < _CHECK_SECONDS
                and 0 <= time.time() - self.checked_wall < _CHECK_SECONDS)


def _open(q):
    return min(q.close, q.until) >= time.time() + _CUTOFF


def _view(q, book, stamp):
    return dict(series=q.series, ticker=q.ticker, label=q.label,
                yes=format(book.yes, ".2f"), no=format(book.no, ".2f"),
                yes_size=format(book.yes_size, ".2f"), no_size=format(book.no_size, ".2f"),
                until=q.until, close=q.close, pool=format(q.pool, "f"),
                incentive_reachable=markets.incentive_reachable(q.pool, q.target),
                period_seconds=q.period_seconds, ts=int(stamp))


class Scanner:
    """Return fresh immutable quotes and replace the JSON views on each tick."""

    def __init__(self, api):
        self.api = api
        self._slots = {series: _Slot() for series in _SERIES}
        self.books = []
        self.issues = {}

    def _prepare(self, series, slot):
        if time.monotonic() < slot.retry:
            return
        try:
            old = slot.quote
            if old is None or not _open(old):
                quote = markets.discover(self.api, series)
            elif not slot.current():
                quote = markets.revalidate(self.api, old)
            else:
                return
            if not isinstance(quote, markets.Quote) or quote.series != series or not _open(quote):
                raise ValueError
            slot.quote = quote
            slot.checked = time.monotonic()
            slot.checked_wall = time.time()
        except ValueError:
            slot.fail("No eligible market or book. Checking again shortly.")
        except Exception:
            slot.fail("Market checks unavailable. Retrying shortly.")

    def tick(self):
        self.books, self.issues = [], {}
        # Discovery can involve several requests. Sample only after it finishes.
        for series, slot in self._slots.items():
            self._prepare(series, slot)

        sampled = {}
        for series, slot in self._slots.items():
            q = slot.quote
            if q is None:
                continue
            try:
                book = markets.sample(self.api, q)
                stamp = time.time()
                if not isinstance(book, markets.Book):
                    raise ValueError
                latest = replace(q, yes=book.yes, no=book.no)
                sampled[series] = latest, book, stamp, _view(latest, book, stamp)
            except markets.NoQuote:
                # Keep validated terms briefly to avoid rediscovery on every thin tick.
                slot.misses += 1
                slot.message = "Waiting for qualifying prices and depth."
                if slot.misses >= 5:
                    slot.fail(slot.message)
            except Exception:
                slot.fail("Book unavailable or invalid. Retrying shortly.")

        quotes, views, issues = [], [], {}
        # Recheck the first book after waiting for the second one.
        for series, slot in self._slots.items():
            if series in sampled:
                q, book, stamp, view = sampled[series]
                if not _open(q):
                    slot.fail("Market or incentive ending. Looking for the next one.")
                elif (not slot.current() or not 0 <= time.monotonic() - book.observed < _FRESH_SECONDS
                      or not 0 <= time.time() - stamp < _FRESH_SECONDS):
                    slot.message = "Waiting for fresh market data."
                else:
                    slot.quote = q
                    slot.misses, slot.delay = 0, 2
                    quotes.append(q)
                    views.append(view)
                    continue
            issues[series] = slot.message
        self.books, self.issues = views, issues
        return quotes
