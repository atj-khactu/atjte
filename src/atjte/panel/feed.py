"""The Overview's FAIR VALUE charts for a strategy priced off the ATJ Feed
(its type has a FEED_GATEWAY_PORT input, :func:`atjte.panel.bars.feed_of`):
the strategy's market against the feed's fair value, and its premium in bps,
with the market's public trades.

The panel server (``/api/feed``) reads them from the ATJ Feed gateway over
a read-only lease per port, held for the server's life (one connection
however many pages poll). The gateway keeps the last 15 minutes
(:data:`atjte.gateways.atjfeed.upstream.HISTORY_S`); nothing is written.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Optional

from .. import credentials
from ..gateways.atjfeed.config import TOKEN_NAME
from . import bars, data

#: the windows the page offers (seconds)
WINDOWS = (60, 300, 900)
#: at most this many samples go to the page (every n-th beyond it)
MAX_POINTS = 1500
#: the bot's wanted orders, read from its heartbeat at each page poll: kept
#: this long per strategy (only while a page polls: a gap otherwise)
LEVELS_KEPT_S = 900.0
#: a heartbeat older than this: the bot is not running, no levels
LEVELS_FRESH_S = 30.0


class FeedReader:
    def __init__(self, lease_factory=None) -> None:
        self._lock = threading.Lock()
        self._leases: dict[tuple[int, str], object] = {}
        self._factory = lease_factory or _lease
        #: strategy key -> deque of (t_ms, buy (price, purpose) | None, sell ... | None)
        self._levels: dict[str, deque] = {}
        self._levels_seen: dict[str, float] = {}

    def _lease(self, port: int, token: str):
        with self._lock:
            lease = self._leases.get((port, token))
            if lease is None:
                lease = self._leases[(port, token)] = self._factory(port, token)
                lease.start(wait_s=2.0)
            return lease

    def close(self) -> None:
        with self._lock:
            leases, self._leases = list(self._leases.values()), {}
        for lease in leases:
            try:
                lease.stop()
            except Exception:                                # noqa: BLE001
                pass

    def levels(self, s: data.Strategy, since_ms: int, now: Optional[float] = None) -> dict:
        """The bot's entry and exit levels: its wanted orders (heartbeat
        ``intended``), sampled at each call while the bot runs, since
        *since_ms*; with its quoting state now."""
        now = time.time() if now is None else now
        age, hb = data.heartbeat(s)
        hb = hb if isinstance(hb, dict) else {}
        fresh = age is not None and age <= LEVELS_FRESH_S
        with self._lock:
            q = self._levels.setdefault(s.key, deque(maxlen=int(LEVELS_KEPT_S * 4)))
            try:                                     # the heartbeat's own time: once each
                stamp = (s.dir / data.STATE_NAME).stat().st_mtime
            except OSError:
                stamp = None
            if fresh and stamp is not None and stamp != self._levels_seen.get(s.key):
                self._levels_seen[s.key] = stamp
                side = {}
                for o in hb.get("intended") or []:
                    if isinstance(o, dict) and o.get("side") in ("buy", "sell") \
                            and o["side"] not in side and bars._num(o.get("price")):
                        side[o["side"]] = (float(o["price"]), str(o.get("purpose") or "entry"))
                q.append((int(stamp * 1000), side.get("buy"), side.get("sell")))
            while q and q[0][0] < (now - LEVELS_KEPT_S) * 1000:
                q.popleft()
            rows = [r for r in q if r[0] >= since_ms]
        quoting, message = data.quoting_state(hb)       # close-only counted
        return {"t": [r[0] for r in rows],
                "buy": [r[1][0] if r[1] else None for r in rows],
                "buy_purpose": [r[1][1] if r[1] else None for r in rows],
                "sell": [r[2][0] if r[2] else None for r in rows],
                "sell_purpose": [r[2][1] if r[2] else None for r in rows],
                "running": fresh, "quoting": bool(quoting) if fresh else False,
                "message": message if fresh else "",
                "live_trading": bool(hb.get("live_trading")),
                # the strategy's bands (bps from the fair value), where it says
                "bands": _bands(hb) if fresh else None}

    def history(self, ws, s: data.Strategy, window_s: int) -> dict:
        """What the page draws: ``{"feed": False}`` for a strategy not priced
        off the feed, else the gateway's history of the strategy's market
        (or ``error`` naming why there is none)."""
        f = bars.feed_of(s)
        if f is None:
            return {"feed": False}
        out = {"feed": True, "port": f["port"], "fair_symbol": f["symbol"],
               "venue": s.exchange, "symbol": s.symbol, "window": window_s}
        out["levels"] = self.levels(s, int((time.time() - window_s) * 1000))
        out["fills"] = fills_since(s, time.time() - window_s)
        token = _token(ws)
        lease = self._lease(f["port"], token)
        if not lease.connected:
            out["error"] = (f"the ATJ Feed gateway on port {f['port']} is not reachable "
                            f"({lease.reason or 'connecting'}): start it on the Gateways tab")
            return out
        since = int((time.time() - window_s) * 1000)
        try:
            doc = lease.read("history", venue=s.exchange, symbol=s.symbol, since_ms=since)
        except Exception as e:                               # noqa: BLE001
            out["error"] = f"the feed refused: {e}"
            return out
        # each fill's fair value 1 s later, from the FULL history (the page's
        # thinned samples shift as the window moves: an arrow would jump)
        out["fills"] = [f + [fair_at(doc, f[0] + 1000)] for f in out["fills"]]
        n = len(doc.get("t") or [])
        step = max(1, -(-n // MAX_POINTS))
        for k in ("t", "fair", "bid", "ask"):
            col = doc.get(k) or []
            out[k] = col[::step] if step > 1 else col
            if step > 1 and n and (n - 1) % step:          # the latest sample always
                out[k].append(col[-1])
        out["trades"] = doc.get("trades") or []
        out["quote"] = doc.get("quote")
        out["n_used"] = doc.get("n_used")
        return out


    def usd_price(self, ws, s: data.Strategy) -> Optional[float]:
        """The feed's USD fair value of the strategy's coin, or None (not a
        feed strategy, the gateway down)."""
        f = bars.feed_of(s)
        if f is None:
            return None
        lease = self._lease(f["port"], _token(ws))
        if not lease.connected:
            return None
        base = str(f.get("symbol") or s.symbol or "").split("/")[0]
        try:
            snap = lease.read("snapshot", base=base)
        except Exception:                                    # noqa: BLE001
            return None
        px = snap.get("price") if isinstance(snap, dict) else None
        return float(px) if px else None


def _bands(hb: dict) -> Optional[dict]:
    """``{"entry": bps, "exit": bps}`` from the bot's own state, or None."""
    c = hb.get("custom") if isinstance(hb.get("custom"), dict) else {}
    entry, exit_ = bars._num(c.get("entry_bps")), bars._num(c.get("exit_bps"))
    if entry is None and exit_ is None:
        half = bars._num(c.get("half_spread_bps"))          # an older feed maker
        entry = exit_ = half
    return None if entry is None else {"entry": entry, "exit": exit_ if exit_ is not None else entry}


def fair_at(doc: dict, t_ms: int) -> Optional[float]:
    """The fair value of the last sample at or before *t_ms* (None before the
    first, or past the last: not yet known)."""
    import bisect
    ts, fair = doc.get("t") or [], doc.get("fair") or []
    if not ts or t_ms > ts[-1]:
        return None
    i = bisect.bisect_right(ts, t_ms) - 1
    return fair[i] if i >= 0 else None


def fills_since(s: data.Strategy, since_ts: float) -> list:
    """The strategy's own fills on its market since *since_ts*:
    ``[t_ms, side, price, amount, fee_usd, maker|taker]`` each."""
    from .. import reporting
    try:
        rows = reporting.Report(s.dir).fills(since_ts)
    except Exception:                                        # noqa: BLE001
        return []
    out = []
    for f in rows:
        px, amt, ts = bars._num(f.get("price")), bars._num(f.get("amount")), bars._num(f.get("ts"))
        side = str(f.get("side") or "").lower()
        if px is None or amt is None or ts is None or side not in ("buy", "sell"):
            continue
        if f.get("symbol") and f.get("symbol") != s.symbol:
            continue
        out.append([int(ts * 1000), side, px, abs(amt), bars._num(f.get("fee_usd")),
                    str(f.get("taker_or_maker") or "")])
    return out


def _token(ws) -> str:
    """The feed gateway's loopback token, by NAME from the workspace's env
    file (never logged, never sent to the page)."""
    try:
        env = credentials.parse_env_text(ws.env_file.read_text(encoding="utf-8"))
    except OSError:
        env = {}
    return env.get(TOKEN_NAME, "") or os.environ.get(TOKEN_NAME, "")


def _lease(port: int, token: str):
    from ..gateways.hyperliquid.client import HlGatewayClient
    return HlGatewayClient(f"panel_feed_{os.getpid()}", "", "", port=port, token=token,
                           dms_s=60.0, readonly=True, request_timeout_s=5.0)


READER: Optional[FeedReader] = None


def reader() -> FeedReader:
    global READER
    if READER is None:
        READER = FeedReader()
    return READER
