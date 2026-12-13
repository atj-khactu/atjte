"""The Overview's ORDER BOOK (atjte panel --web): the venue's book for the
strategy's market, with the strategy's own resting orders marked in it.

The panel server (``/api/book``) reads the book through the strategy's
gateway (read-only, the gateway caches it: ``fetch_order_book``) on ONE
lease kept open per gateway and market, so a page polling every second does
not open a gateway client each time. The strategy's orders are its bot's
heartbeat's (``bot_state.json`` "orders").
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from . import data

DEPTH = 25                  # levels a side (the page shows as many as fit)
TRADES = 60                 # the latest public trades shown
CACHE_S = 0.8               # one read serves every tab asking within this
IDLE_CLOSE_S = 90.0         # a lease nobody asked through for this long is closed
HB_FRESH_S = 15.0           # a heartbeat older than this: no orders shown


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def our_orders(s: data.Strategy) -> list:
    """The bot's resting orders, from its heartbeat (none when it is stale)."""
    age, hb = data.heartbeat(s)
    if age is None or age > HB_FRESH_S or not isinstance(hb, dict):
        return []
    out = []
    for o in hb.get("orders") or []:
        price, size = _num(o.get("price")), _num(o.get("size"))
        side = str(o.get("side") or "")
        if price is None or side not in ("buy", "sell"):
            continue
        out.append({"side": side, "price": price, "size": size,
                    "key": str(o.get("key") or ""), "purpose": str(o.get("purpose") or "")})
    return out


def trades_rows(raw, limit: int = TRADES) -> list:
    """``[[t_ms, price, amount, side], ...]`` newest first (side: the
    taker's, "buy" lifting the ask, "sell" hitting the bid; "" unknown)."""
    out = []
    for t in raw or []:
        ts, px, amt = _num(t.get("timestamp")), _num(t.get("price")), _num(t.get("amount"))
        if ts is None or px is None or amt is None:
            continue
        side = str(t.get("side") or "").lower()
        out.append([int(ts), px, amt, side if side in ("buy", "sell") else ""])
    out.sort(key=lambda r: r[0], reverse=True)
    return out[:limit]


def our_fills(s: data.Strategy, since_ts: float) -> list:
    """The strategy's own fills since *since_ts*: ``[{"t", "side", "price",
    "amount", "role"}]`` (role: maker / taker)."""
    from . import feed
    return [{"t": f[0], "side": f[1], "price": f[2], "amount": f[3], "role": f[5]}
            for f in feed.fills_since(s, since_ts)]


def shape(raw: dict, depth: int = DEPTH) -> dict:
    """``{"bids": [[price, size], ...] best first, "asks": ...}``."""
    def side(levels) -> list:
        out = []
        for lv in levels or []:
            p, q = _num(lv[0] if len(lv) > 0 else None), _num(lv[1] if len(lv) > 1 else None)
            if p is not None and q is not None and q > 0:
                out.append([p, q])
        return out[:depth]
    return {"bids": side((raw or {}).get("bids")), "asks": side((raw or {}).get("asks"))}


class BookReader:
    """One read-only gateway lease per (gateway port, account, market)."""

    def __init__(self, connect=None, clock=time.monotonic):
        self._lock = threading.Lock()
        self._leases: dict = {}          # key -> [venue, last_used, lock]
        self._cache: dict = {}           # key -> (t, doc)
        self._connect = connect or self._venue
        self._clock = clock

    @staticmethod
    def _venue(s: data.Strategy, gw: dict):
        from .. import spread_history as sh
        return sh.venue_client(s.exchange, s.symbol, **gw)

    def _lease(self, key, s, gw) -> list:
        with self._lock:
            now = self._clock()
            for k in [k for k, v in self._leases.items()
                      if k != key and now - v[1] > IDLE_CLOSE_S]:
                self._close(self._leases.pop(k)[0])
            lease = self._leases.get(key)
            if lease is None:
                lease = self._leases[key] = [None, now, threading.Lock()]
            lease[1] = now
            return lease

    @staticmethod
    def _close(venue) -> None:
        try:
            if venue is not None and hasattr(venue, "disconnect"):
                venue.disconnect()
        except Exception:                                    # noqa: BLE001
            pass

    def _read(self, s: data.Strategy, what: str, read, empty: dict) -> dict:
        """*read(venue)* through the market's lease, cached CACHE_S per
        *what*; on an error the lease is dropped (a fresh one next time)."""
        from . import bars
        gw = bars._gateway_of(s)
        key = (gw["gateway_port"], gw["account"], s.exchange, s.symbol)
        ck = (key, what)
        hit = self._cache.get(ck)
        if hit is not None and self._clock() - hit[0] < CACHE_S:
            return dict(hit[1])
        lease = self._lease(key, s, gw)
        with lease[2]:                       # one read at a time on this lease
            hit = self._cache.get(ck)
            if hit is not None and self._clock() - hit[0] < CACHE_S:
                return dict(hit[1])
            try:
                if lease[0] is None:
                    lease[0] = self._connect(s, gw)
                doc = {**read(lease[0]), "t": time.time(), "error": None}
            except Exception as e:                           # noqa: BLE001
                self._close(lease[0])
                lease[0] = None
                doc = {**empty, "t": time.time(), "error": f"{type(e).__name__}: {e}"[:200]}
            self._cache[ck] = (self._clock(), doc)
            return dict(doc)

    def _meta(self, s: data.Strategy, doc: dict) -> dict:
        doc["symbol"] = s.symbol
        doc["exchange"] = s.exchange
        doc["unit"] = s.unit_label or ""
        return doc

    def book(self, s: data.Strategy, depth: int = DEPTH) -> dict:
        doc = self._read(s, "book", lambda v: shape(v.exchange.fetch_order_book(s.symbol, depth),
                                                     depth),
                         {"bids": [], "asks": []})
        doc["ours"] = our_orders(s)
        return self._meta(s, doc)

    def trades(self, s: data.Strategy, limit: int = TRADES) -> dict:
        """The venue's latest public trades (time & sales), newest first,
        with the strategy's own fills of the same span."""
        doc = self._read(s, "trades",
                         lambda v: {"trades": trades_rows(v.exchange.fetch_trades(
                             s.symbol, None, limit), limit)},
                         {"trades": []})
        tr = doc.get("trades") or []
        since = (tr[-1][0] / 1000.0 - 5) if tr else time.time() - 300
        doc["ours"] = our_fills(s, since)
        return self._meta(s, doc)


_reader: Optional[BookReader] = None
_reader_lock = threading.Lock()


def reader() -> BookReader:
    global _reader
    with _reader_lock:
        if _reader is None:
            _reader = BookReader()
        return _reader
