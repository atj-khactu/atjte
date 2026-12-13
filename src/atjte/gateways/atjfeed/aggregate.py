"""The aggregate: one volume-weighted USD mid per coin across the venues.

Per coin:

- every market quoted in USD, USDT or USDC is put in USD with the live
  USDT/USD and USDC/USD rates (the median of the rate sources; 1.0 while
  none is live);
- its weight is its own rolling 24 h volume in the coin, as the venue
  reports it;
- it is left out while its quote is older than ``stale_s``, crossed,
  without volume, under ``min_vol_usd`` of 24 h notional, or (with three or
  more in) more than ``outlier_bps`` from the median of the others.

Pure: no I/O, the clock injectable (unit-tested).
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .venues import Update

#: the stable coins a market may be quoted in, besides USD
STABLES = ("USDT", "USDC")


@dataclass
class Market:
    venue: str
    base: str
    symbol: str
    quote: str
    bid: Optional[float] = None
    ask: Optional[float] = None
    vol: Optional[float] = None
    t_quote: float = 0.0          # local receive time of the last bid/ask
    updates: list = field(default_factory=list)


class Aggregator:
    def __init__(self, bases, *, stale_s: float = 30.0, outlier_bps: float = 100.0,
                 min_vol_usd: float = 500_000.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.bases = list(bases)
        self.stale_s = float(stale_s)
        self.outlier_bps = float(outlier_bps)
        self.min_vol_usd = float(min_vol_usd)
        self._clock = clock
        self.markets: dict[tuple[str, str], Market] = {}
        self.venue_up: dict[str, bool] = {}

    # ── inputs ───────────────────────────────────────────────────────────────
    def on_update(self, u: Update) -> None:
        m = self.markets.get((u.venue, u.symbol))
        if m is None:
            m = self.markets[(u.venue, u.symbol)] = Market(u.venue, u.base, u.symbol, u.quote)
        now = self._clock()
        if u.bid is not None or u.ask is not None:
            m.bid = u.bid if u.bid is not None else m.bid
            m.ask = u.ask if u.ask is not None else m.ask
            m.t_quote = now
            m.updates.append(now)
            if len(m.updates) > 400:
                del m.updates[:200]
        if u.vol is not None:
            m.vol = u.vol

    def on_state(self, venue: str, up: bool) -> None:
        self.venue_up[venue] = up
        if not up:                  # quotes from a dropped socket are no longer live
            for m in self.markets.values():
                if m.venue == venue:
                    m.t_quote = 0.0

    # ── the aggregate ────────────────────────────────────────────────────────
    def _live(self, m: Market, now: float) -> bool:
        return bool(m.bid and m.ask and m.bid < m.ask and now - m.t_quote <= self.stale_s)

    def rates(self, now: Optional[float] = None) -> dict[str, dict]:
        """USD per unit of each quote currency, and where it came from."""
        now = self._clock() if now is None else now
        out = {"USD": {"rate": 1.0, "sources": ["par"]}}
        for coin in STABLES:
            srcs = [(m.venue, (m.bid + m.ask) / 2) for m in self.markets.values()
                    if m.quote == "RATE" and m.symbol == f"{coin}/USD" and self._live(m, now)]
            out[coin] = ({"rate": statistics.median(v for _, v in srcs),
                          "sources": [s for s, _ in srcs]}
                         if srcs else {"rate": 1.0, "sources": ["fallback 1.0"]})
        return out

    def snapshot(self, base: str = "BTC") -> dict:
        now = self._clock()
        rates = self.rates(now)
        rows = []
        for m in self.markets.values():
            if m.quote == "RATE" or m.base != base:
                continue
            r = rates[m.quote]["rate"]
            row = {
                "venue": m.venue, "symbol": m.symbol, "quote": m.quote,
                "bid": m.bid, "ask": m.ask, "vol24h": m.vol,
                "mid_usd": (m.bid + m.ask) / 2 * r if m.bid and m.ask else None,
                "spread_bps": (m.ask / m.bid - 1) * 1e4 if m.bid and m.ask else None,
                "age_ms": round((now - m.t_quote) * 1000) if m.t_quote else None,
                "upd_per_s": sum(1 for t in m.updates if t > now - 10) / 10,
                "weight": 0.0, "dev_bps": None, "status": "ok",
            }
            if not self.venue_up.get(m.venue):
                row["status"] = "disconnected"
            elif not (m.bid and m.ask):
                row["status"] = "no quote"
            elif m.bid >= m.ask:
                row["status"] = "crossed"
            elif now - m.t_quote > self.stale_s:
                row["status"] = "stale"
            elif not m.vol:
                row["status"] = "no volume"
            elif m.vol * row["mid_usd"] < self.min_vol_usd:
                row["status"] = "low volume"
            rows.append(row)

        ok = [r for r in rows if r["status"] == "ok"]
        if len(ok) >= 3:
            for r in ok:
                others = [o["mid_usd"] for o in ok if o is not r]
                if abs(r["mid_usd"] / statistics.median(others) - 1) * 1e4 > self.outlier_bps:
                    r["status"] = "outlier"
            ok = [r for r in ok if r["status"] == "ok"]

        price = median = None
        total_vol = sum(r["vol24h"] for r in ok)
        if ok and total_vol > 0:
            for r in ok:
                r["weight"] = r["vol24h"] / total_vol
            price = sum(r["weight"] * r["mid_usd"] for r in ok)
            median = statistics.median(r["mid_usd"] for r in ok)
        for r in rows:
            if price and r["mid_usd"]:
                r["dev_bps"] = (r["mid_usd"] / price - 1) * 1e4

        rows.sort(key=lambda r: -(r["vol24h"] or 0))
        return {
            "type": "snapshot", "base": base, "bases": list(self.bases),
            "ts": round(now * 1000), "price": price, "median": median,
            "best_bid": max((r["bid"] * rates[r["quote"]]["rate"] for r in ok), default=None),
            "best_ask": min((r["ask"] * rates[r["quote"]]["rate"] for r in ok), default=None),
            "n_used": len(ok), "n_markets": len(rows), "total_vol24h": total_vol,
            "rates": rates, "venues": dict(self.venue_up), "markets": rows,
        }
