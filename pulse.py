"""Live BTC market observations and asynchronous public-book classification.

No order or account methods here. Only the foreground process talks to Kalshi.
The OpenAI worker receives a new dictionary of public numeric observations.
"""
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import markets
import gpt_api


class StopWatch(RuntimeError):
    pass


def snapshot(q, samples):
    """Build the entire allowlisted model input. No prompts or private fields."""
    last = samples[-1]
    cents = [int(b.yes * 100) for b in samples]
    return dict(ticker=q.ticker, mode="15m" if q.series == "KXBTC15M" else "incentive",
                yes_cents=cents[-1], no_cents=int(last.no * 100),
                yes_top=int(last.yes_size), no_top=int(last.no_size),
                yes_depth=int(last.yes_depth), no_depth=int(last.no_depth),
                seconds_left=int(q.until - time.time()), samples=len(samples),
                change_5s_cents=cents[-1]-cents[0], range_5s_cents=max(cents)-min(cents))


def pair(b):
    return b.yes, b.no


class Pulse:
    """Sample once per second, review each market at most once per five seconds."""
    def __init__(self, judge, limit, notify=None, event=print, stop=None):
        self.notify, self.event, self.stop = notify, event, stop
        if not isinstance(limit, int) or not 4 <= limit <= 600:
            raise StopWatch("Choose a model request limit from 4 to 600.")
        self.judge, self.limit = judge, limit
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="public-data")
        self.history = {}
        self.last_call = {}
        self.reviews = {}
        self.submitted = 0
        self.pending = None
        self.started = None

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.event(f"OpenAI requests attempted {self.submitted}/{self.limit}. "
              f"Reported input tokens {self.judge.input_tokens}, output tokens {self.judge.output_tokens}. "
              "Check your API usage page for billing.")

    def _result(self, active, books):
        if self.pending is None:
            return
        k, old, future = self.pending
        age = time.monotonic() - old.observed
        if age > 6:
            raise StopWatch("GPT review timed out.")
        if not future.done():
            return
        self.pending = None
        label = future.result()
        if label not in ("STABLE", "UNSTABLE", "UNCLEAR"):
            raise StopWatch("Unrecognized market classification.")
        if k not in books or pair(old) != pair(books[k]):
            self.reviews.pop(k, None)
            return
        if age < 0:
            raise StopWatch("Clock anomaly.")
        self.reviews[k] = (old, label)
        self.event(f"GPT · {k} · {label} ({age:.1f}s since sample)")
        if active and label != "STABLE":
            raise StopWatch("The approved stability condition no longer holds.")

    def tick(self, api, quotes, active):
        if self.stop and self.stop.is_set():
            raise StopWatch("Stopped.")
        books = {}
        for q in quotes:
            k = q.ticker
            try:
                book = markets.sample(api, q)
            except markets.NoQuote as err:
                self.reviews.pop(k, None)
                self.history.pop(k, None)
                if active:
                    raise StopWatch("Liquidity or spread condition changed.") from err
                print(f"  {k}  Waiting for qualifying prices and depth.", flush=True)
                continue
            hist = self.history.setdefault(k, deque(maxlen=6))
            while hist and book.observed - hist[0].observed > 5.1:
                hist.popleft()
            old = self.reviews.get(k)
            if old and pair(old[0]) != pair(book):
                self.reviews.pop(k, None)
            hist.append(book)
            books[k] = book
            if self.notify:
                self.notify(dict(ticker=k,yes=str(book.yes),no=str(book.no),yes_size=str(book.yes_size),
                                 no_size=str(book.no_size),ts=int(time.time())))
            print(f"{time.strftime('%H:%M:%S')}  {k}   YES {100*book.yes:.0f}¢ × {book.yes_size}"
                  f"   NO {100*book.no:.0f}¢ × {book.no_size}   "
                  f"gap {100*(1-book.yes-book.no):.0f}¢", flush=True)
            if active and pair(book) != pair(q):
                raise StopWatch("Best prices moved. No automatic repricing.")
        self._result(active, books)
        now = time.monotonic()
        if any(not 0 <= now-book.observed < 3 for book in books.values()):
            raise StopWatch("Market data arrived too slowly.")
        ready = []
        due = []
        for q in quotes:
            k = q.ticker
            b = books.get(k)
            if b is None:
                continue
            prior, label = self.reviews.get(k, (None, None))
            if prior and label == "STABLE" and now-prior.observed <= 10 and pair(prior) == pair(b):
                ready.append(replace(q, yes=b.yes, no=b.no))
            if active and now-self.started > 16 and (not prior or now-prior.observed > 16):
                raise StopWatch("Missing a recent review. Stopping.")
            if len(self.history[k]) >= 3 and now-self.last_call.get(k,float("-inf")) >= 5:
                due.append(q)
        if self.pending is None and due and (active or len(ready) < len(quotes)):
            q = min(due,key=lambda x:self.last_call.get(x.ticker,float("-inf")))
            k = q.ticker
            if self.submitted >= self.limit:
                raise StopWatch("OpenAI request limit reached.")
            self.submitted += 1
            self.event(f"GPT · Public book review {self.submitted}/{self.limit}")
            self.last_call[k] = now
            data = snapshot(q,self.history[k])
            self.pending = (k, books[k], self.pool.submit(self.judge.decide, data))
        return ready

    def screen(self, api, quotes):
        print("Sampling live books. No orders during review. Ctrl+C stops.", flush=True)
        start = time.monotonic()
        while True:
            then = time.monotonic()
            ready = self.tick(api, quotes, False)
            elapsed = time.monotonic()-start
            if self.pending is None and ready and (len(ready) == len(quotes) or elapsed >= 15):
                if self.limit-self.submitted < len(ready):
                    raise StopWatch("Too few model calls left for live monitoring.")
                print("STABLE describes recent public quotes only. It cannot predict a fill, settlement or profit.")
                return ready
            if elapsed >= 45:
                raise StopWatch("No current reviewable pair within 45 seconds.")
            time.sleep(max(0, then+1-time.monotonic()))

    def start_watch(self):
        if self.pending:
            raise StopWatch("Review still in progress.")
        self.history.clear()
        self.reviews.clear()
        # Keep the request throttle across the approval boundary.
        self.started = time.monotonic()


def configure():
    print("Select G for live GPT market monitoring or P for Python alone. Both can place real orders.")
    mode = input("G / P > ").strip().upper()
    if mode == "P":
        return None
    if mode != "G":
        raise StopWatch("No mode selected.")
    print("GPT receives public BTC tickers, prices, depth and recent changes only.")
    print("Python samples near once per second. GPT reviews at most every five seconds per market.")
    print("The first API requests are billed during scanning, before you approve any trade.")
    print("If the call limit runs out while monitoring, Python requests cancellation.")
    raw = input("Maximum paid OpenAI requests this session (4–600) > ").strip()
    if not raw.isascii() or not raw.isdigit() or len(raw)>3 or not 4 <= int(raw) <= 600:
        raise StopWatch("Invalid request limit.")
    return Pulse(gpt_api.from_terminal(), int(raw))
