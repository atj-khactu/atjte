"""The ATJ Feed gateway's upstream: the venues' public websockets, the
aggregate, and the quotes it publishes.

One asyncio loop on its own thread runs every venue connector
(:mod:`.venues`) into the :class:`~.aggregate.Aggregator`. A publisher on the
same loop, at most ``hz`` times a second, turns the aggregate into a QUOTE
for every symbol a client streams:

    BTC/USD    the volume-weighted mid, in USD
    BTC/USDC   the same, in USDC (divided by the live USDC/USD rate)
    BTC/USDT   the same, in USDT

A quote is a CCXT-shaped ticker whose ``bid``, ``ask``, ``last`` and ``mid``
are all the aggregate (a FAIR VALUE, not a book: the best bid and ask across
the venues are in ``info``, and can cross). It goes out when it changes, and
at least once a second while the aggregate has a price, so a client can tell
a quiet market from a dead feed by the quote's age.

The interface is the Databento upstream's, so the gateway is
:class:`atjte.gateways.databento.gateway.DatabentoGateway` as it is:
``set_quote_handler`` / ``subscribe_quotes`` / ``last_quote`` / ``status`` /
``read`` (``markets``, ``snapshot``, ``status``, ``history``).

It also keeps the last :data:`HISTORY_S` of the aggregate and of every
market's bid/ask (:data:`SAMPLE_S` apart) and each market's recent public
trades: ``read("history", venue=, symbol=, since_ms=)`` is one market
against the fair value in its own quote currency (the Strategy Panel's
charts of a bot priced off this feed).
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Callable, Optional

import ccxt

from .aggregate import STABLES, Aggregator
from .venues import ALL_VENUES, Trade

#: the quote currencies each coin is published in
QUOTES = ("USD",) + STABLES
#: a quote at least this often while the aggregate has a price
HEARTBEAT_S = 1.0
#: the feed counts as alive while a published quote is this fresh
ALIVE_S = 5.0
DATASET = "ATJ spot aggregate"
#: the history kept for read("history"): this long, a sample this often
HISTORY_S = 900.0
SAMPLE_S = 0.2
#: ... and a coarser history for the long ranges: the last sample of each
#: minute, kept this long (saved to the gateway's folder: a restart keeps it)
MINUTES_S = 86400.0
MINUTE_MS = 60_000
#: the public trades kept per market
TRADES_KEPT = 5000


def symbols_for(bases) -> list[str]:
    return [f"{b}/{q}" for b in bases for q in QUOTES]


class FeedUpstream:
    def __init__(self, bases, venues, *, hz: float = 20.0, stale_s: float = 30.0,
                 outlier_bps: float = 100.0, min_vol_usd: float = 500_000.0,
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time,
                 venue_factory: Optional[Callable] = None) -> None:
        self.bases = [str(b).upper() for b in bases]
        self.venue_names = list(venues)
        self.hz = max(0.5, float(hz))
        self._log = log or (lambda _m: None)
        self._clock = clock
        self._venue_factory = venue_factory or (lambda n: ALL_VENUES[n](self.bases, self._log))
        self.agg = Aggregator(self.bases, stale_s=stale_s, outlier_bps=outlier_bps,
                              min_vol_usd=min_vol_usd, clock=clock)
        self._lock = threading.Lock()
        self._handler: Optional[Callable[[str, dict], None]] = None
        self._subs: set[str] = set()
        self._last: dict[str, dict] = {}          # symbol -> its last quote
        self._sent_t: dict[str, float] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._task: Optional[asyncio.Future] = None
        self.last_error = ""
        self.counters = {"updates": 0, "quotes": 0, "trades": 0}
        #: base -> deque of (t_ms, price_usd, {quote: rate}, {"venue|symbol": (bid, ask)}, n_used)
        self._hist: dict[str, deque] = {b: deque(maxlen=int(HISTORY_S / SAMPLE_S))
                                        for b in self.bases}
        self._sample_t = 0.0
        #: the same rows, one per minute (its last sample), for MINUTES_S
        self._min: dict[str, deque] = {b: deque(maxlen=int(MINUTES_S * 1000 / MINUTE_MS) + 2)
                                       for b in self.bases}
        #: (venue, symbol) -> deque of [t_ms, price, size, side] (native price, taker's side)
        self._trades: dict[tuple, deque] = {}

    # ── the gateway's interface ──────────────────────────────────────────────
    def set_quote_handler(self, fn: Callable[[str, dict], None]) -> None:
        self._handler = fn

    def subscribe_quotes(self, symbol: str) -> None:
        if symbol not in symbols_for(self.bases):
            raise ccxt.BadSymbol(f"{symbol}: this feed serves "
                                 f"{', '.join(symbols_for(self.bases))}")
        with self._lock:
            self._subs.add(symbol)

    def last_quote(self, symbol: str) -> Optional[dict]:
        with self._lock:
            return self._last.get(symbol)

    def market_rows(self) -> list[dict]:
        return [{"symbol": s, "kind": "index", "base": s.split("/")[0],
                 "quote": s.split("/")[1]} for s in symbols_for(self.bases)]

    def read(self, what: str, args: dict):
        if what == "markets":
            return self.market_rows()
        if what == "status":
            return self.status()
        if what == "history":
            return self.history(str(args.get("venue") or ""), str(args.get("symbol") or ""),
                                int(args.get("since_ms") or 0),
                                minutes=bool(args.get("minutes")))
        if what == "snapshot":
            base = str(args.get("base") or "BTC").upper()
            if base not in self.bases:
                raise ccxt.BadSymbol(f"{base}: this feed aggregates {', '.join(self.bases)}")
            with self._lock:
                return self.agg.snapshot(base)
        raise ccxt.NotSupported(f"read {what!r}: this feed answers markets, snapshot, status, "
                                f"history")

    def history(self, venue: str, symbol: str, since_ms: int = 0, *,
                minutes: bool = False) -> dict:
        """One market against the fair value, since *since_ms*: ``{"t", "fair",
        "bid", "ask", "trades": [[t_ms, price, size, side]], "quote", "n_used"}``,
        every price in the market's own quote currency (the fair value is the
        USD aggregate over that currency's live rate).

        A market listed the other way round (USDC/EUR, the feed's base as its
        quote) is answered in its own terms: the feed keeps it as EUR/USDC,
        and every price is turned back over (a trade's size back in USDC, its
        side flipped). *minutes*: from the one-a-minute history (24 h)
        instead of the fine one (15 min)."""
        venue = venue.lower()
        try:
            base, quote = symbol.split("/")
        except ValueError:
            raise ccxt.BadSymbol(f"{symbol!r}: BASE/QUOTE") from None
        inv = base not in self.bases and quote in self.bases
        if inv:
            base, quote = quote, base
        if base not in self.bases:
            raise ccxt.BadSymbol(f"{base}: this feed aggregates {', '.join(self.bases)}")
        key = f"{venue}|{base}/{quote}"
        out = {"venue": venue, "symbol": symbol, "quote": base if inv else quote, "t": [],
               "fair": [], "bid": [], "ask": [], "trades": []}
        with self._lock:
            rows = [r for r in (self._min if minutes else self._hist)[base] if r[0] >= since_ms]
            trades = [list(x) for x in self._trades.get((venue, f"{base}/{quote}"), ())
                      if x[0] >= since_ms]
            last = self._hist[base][-1] if self._hist[base] else None
        for t, usd, rates, books, _n in rows:
            ba = books.get(key)
            fair = usd / rates.get(quote, 1.0)
            bid, ask = ba if ba else (None, None)
            if inv:
                fair = 1.0 / fair
                bid, ask = (1.0 / ask if ask else None), (1.0 / bid if bid else None)
            out["t"].append(t)
            out["fair"].append(fair)
            out["bid"].append(bid)
            out["ask"].append(ask)
        if inv:
            flip = {"buy": "sell", "sell": "buy"}
            trades = [[t, 1.0 / px, sz * px, flip.get(side, side)]
                      for t, px, sz, side in trades]
        out["trades"] = trades
        out["n_used"] = last[4] if last else None
        return out

    # ── the minute history on disk ───────────────────────────────────────────
    def dump_minutes(self) -> dict:
        with self._lock:
            return {"v": 1, "rows": {b: [list(r) for r in q] for b, q in self._min.items()}}

    def load_minutes(self, doc, now_ms: Optional[int] = None) -> int:
        """Rows of a :meth:`dump_minutes` within the last MINUTES_S (older
        ones, and coins this feed no longer serves, are dropped)."""
        if not isinstance(doc, dict):
            return 0
        now_ms = int(self._clock() * 1000) if now_ms is None else now_ms
        n = 0
        with self._lock:
            for b, rows in (doc.get("rows") or {}).items():
                if b not in self._min:
                    continue
                for r in rows or ():
                    try:
                        t, px, rates, books, used = r
                        row = (int(t), float(px), dict(rates),
                               {k: tuple(v) for k, v in dict(books).items()}, used)
                    except (TypeError, ValueError):
                        continue
                    if now_ms - MINUTES_S * 1000 <= row[0] <= now_ms and \
                            (not self._min[b] or row[0] > self._min[b][-1][0]):
                        self._min[b].append(row)
                        n += 1
        return n

    def status(self) -> dict:
        now = self._clock()
        with self._lock:
            up = dict(self.agg.venue_up)
            subs = sorted(self._subs)
            fresh = [s for s in subs if s in self._last
                     and now - self._last[s]["timestamp"] / 1000 <= ALIVE_S]
            used = {b: self._last[f"{b}/USD"]["info"]["n_used"] for b in self.bases
                    if f"{b}/USD" in self._last}
        connected = any(up.values())
        return {"connected": connected, "dataset": DATASET,
                "not_ready": "" if connected else "no venue connected yet",
                "last_error": self.last_error,
                # 'live' is the Databento word for a separate live session:
                # here everything is live, so the gateway reads quotes_ok alone
                "live": False, "live_ok": connected,
                "live_alive": bool(subs) and len(fresh) == len(subs),
                "quote_symbols": subs, "venues": up,
                "venues_up": sum(1 for v in up.values() if v), "venues_all": len(self.venue_names),
                "markets_used": used, "counters": dict(self.counters)}

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self) -> None:
        venues = [self._venue_factory(n) for n in self.venue_names]
        ready = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)

            async def main() -> None:
                await asyncio.gather(self._publisher(),
                                     *(v.run(self._on_update, self._on_state) for v in venues))

            self._task = loop.create_task(main())
            ready.set()
            try:
                loop.run_until_complete(self._task)
            except asyncio.CancelledError:
                pass
            except Exception as e:                          # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                self._log(f"atj feed: the feed loop stopped: {self.last_error}")
            finally:
                # the sockets' own tasks (keepalives) end with the loop, not left pending
                rest = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in rest:
                    t.cancel()
                if rest:
                    loop.run_until_complete(asyncio.gather(*rest, return_exceptions=True))
                loop.close()

        self._thread = threading.Thread(target=run, name="atjfeed-loop", daemon=True)
        self._thread.start()
        ready.wait(5.0)
        self._log(f"atj feed: {', '.join(self.bases)} from {', '.join(self.venue_names)}")

    def stop(self) -> None:
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(5.0)

    # ── the loop ─────────────────────────────────────────────────────────────
    def _on_update(self, u) -> None:
        if isinstance(u, Trade):
            with self._lock:
                q = self._trades.get((u.venue, u.symbol))
                if q is None:
                    q = self._trades[(u.venue, u.symbol)] = deque(maxlen=TRADES_KEPT)
                q.append((round(self._clock() * 1000), u.price, u.size, u.side))
                self.counters["trades"] += 1
            return
        with self._lock:
            self.agg.on_update(u)
            self.counters["updates"] += 1

    def _on_state(self, venue: str, up: bool) -> None:
        with self._lock:
            self.agg.on_state(venue, up)
        if not up:                  # a connect is logged by the venue, with its market count
            self._log(f"atj feed: {venue} disconnected: its markets are left out")

    async def _publisher(self) -> None:
        while True:
            await asyncio.sleep(1.0 / self.hz)
            try:
                self.publish_once()
            except Exception as e:                          # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"

    def publish_once(self) -> list[dict]:
        """One round: a quote for every streamed symbol whose aggregate
        changed or is due its heartbeat. Returns what went out (tests)."""
        now = self._clock()
        out = []
        with self._lock:
            subs = set(self._subs)
            bases = {s.split("/")[0] for s in subs}
            sample = now - self._sample_t >= SAMPLE_S
            if sample:
                self._sample_t = now
                bases = set(self.bases)
            snaps = {b: self.agg.snapshot(b) for b in bases}
            if sample:
                for b, snap in snaps.items():
                    if snap.get("price"):
                        rates = {q: float(v.get("rate") or 1.0)
                                 for q, v in (snap.get("rates") or {}).items()}
                        books = {f"{r['venue']}|{r['symbol']}": (r["bid"], r["ask"])
                                 for r in snap["markets"]
                                 if r["bid"] and r["ask"] and r["status"] not in
                                 ("disconnected", "stale", "no quote")}
                        row = (snap["ts"], snap["price"], rates, books, snap["n_used"])
                        self._hist[b].append(row)
                        mq = self._min[b]
                        if mq and mq[-1][0] // MINUTE_MS == row[0] // MINUTE_MS:
                            mq[-1] = row
                        else:
                            mq.append(row)
            for sym in sorted(subs):
                base, quote = sym.split("/")
                t = quote_of(snaps[base], sym, quote)
                if t is None:
                    continue
                prev = self._last.get(sym)
                if prev is not None and prev["last"] == t["last"] \
                        and now - self._sent_t.get(sym, 0.0) < HEARTBEAT_S:
                    continue
                self._last[sym] = t
                self._sent_t[sym] = now
                out.append(t)
        fn = self._handler
        for t in out:
            self.counters["quotes"] += 1
            if fn is not None:
                fn(t["symbol"], t)
        return out


def quote_of(snap: dict, symbol: str, quote: str) -> Optional[dict]:
    """The aggregate of *snap* as a ticker in *quote* (None = no price)."""
    usd = snap.get("price")
    if not usd:
        return None
    rate = float((snap.get("rates") or {}).get(quote, {}).get("rate") or 1.0)
    px = usd / rate
    bb, ba = snap.get("best_bid"), snap.get("best_ask")
    return {"symbol": symbol, "timestamp": snap["ts"], "bid": px, "ask": px, "last": px,
            "mid": px,
            "info": {"price_usd": usd, "rate": rate, "median_usd": snap.get("median"),
                     "best_bid": bb / rate if bb else None,
                     "best_ask": ba / rate if ba else None,
                     "n_used": snap.get("n_used"), "n_markets": snap.get("n_markets"),
                     "total_vol24h": snap.get("total_vol24h")}}
