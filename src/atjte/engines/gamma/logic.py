"""The gamma engine's decisions, pure (no clients, no clock of its own):

- :class:`Leg` / :func:`book_fill`: the option book, one leg per option
  symbol, average cost, realized PnL in USD;
- :class:`HedgeBook`: the XAUUSD hedge's average cost (oz), for the PnL split;
- :func:`option_delta_oz` / :func:`hedge_lots`: the options' delta in oz of
  the future, and the hedge trade that brings the net back to zero once it
  leaves the band;
- :func:`work_price`: where a working option order sits — mid first, stepped
  toward the far touch every ``reprice_s``, AT the far touch from
  ``max_wait_s`` (it then crosses);
- :class:`SpreadSamples`: the 1 s spread samples, the Bollinger window the
  futures bot uses (the newest ``period_min`` × 60 samples no older than the
  window + 90 min), and the short average that arms a level.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Iterable, Optional

from atjte.engines.common import options as O

EPS = 1e-9
#: samples older than the band window plus this no longer count — the
#: Bollinger bot's BAR_GRACE_MIN, so both engines see the same window
GRACE_MIN = 90.0


# ── the option book ──────────────────────────────────────────────────────────

@dataclass
class Leg:
    """One option contract the strategy holds (long only: the strategy BUYS
    calls and puts and sells them back)."""
    symbol: str
    right: str                  # 'call' | 'put'
    strike: float
    expiry_ts: float            # epoch seconds the option stops trading
    contract_size: float        # oz of the future per contract (OG: 100)
    contracts: float = 0.0
    avg_price: float = 0.0      # premium per oz
    realized_usd: float = 0.0
    fees_usd: float = 0.0
    opened_ts: float = 0.0
    iv: Optional[float] = None  # the last implied volatility read off its mid

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Leg":
        keys = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in d.items() if k in keys})

    @property
    def sign(self) -> int:
        """+1 for a call (long the basis), -1 for a put (short it)."""
        return 1 if self.right == "call" else -1


def book_fill(leg: Leg, side: str, qty: float, price: float, fee_usd: float = 0.0,
              ts: float = 0.0) -> float:
    """Book one option fill on ``leg``; returns the PnL it realized (USD,
    before fees). A sell beyond the holding is booked down to zero and the
    rest ignored (the reconcile against the gateway's position follows)."""
    qty, price = float(qty), float(price)
    leg.fees_usd += float(fee_usd or 0.0)
    if qty <= 0:
        return 0.0
    if side == "buy":
        total = leg.contracts + qty
        leg.avg_price = (leg.avg_price * leg.contracts + price * qty) / total
        leg.contracts = total
        if not leg.opened_ts:
            leg.opened_ts = ts
        return 0.0
    q = min(qty, leg.contracts)
    pnl = (price - leg.avg_price) * q * leg.contract_size
    leg.realized_usd += pnl
    leg.contracts = round(leg.contracts - q, 8)
    if leg.contracts <= EPS:
        leg.contracts, leg.avg_price = 0.0, 0.0
    return pnl


def basis_position(legs: Iterable[Leg]) -> float:
    """The signal's signed position in contracts: calls long the basis,
    puts short it."""
    return sum(leg.sign * leg.contracts for leg in legs)


@dataclass
class HedgeBook:
    """The hedge's own fills at average cost (oz, signed; USD)."""
    oz: float = 0.0
    avg: float = 0.0
    realized_usd: float = 0.0

    def fill(self, signed_oz: float, price: float) -> float:
        q, price = float(signed_oz), float(price)
        if abs(q) < EPS:
            return 0.0
        if self.oz == 0 or (self.oz > 0) == (q > 0):
            tot = self.oz + q
            self.avg = (self.avg * abs(self.oz) + price * abs(q)) / abs(tot)
            self.oz = tot
            return 0.0
        close = min(abs(q), abs(self.oz))
        pnl = (price - self.avg) * close * (1.0 if self.oz > 0 else -1.0)
        self.realized_usd += pnl
        rest = abs(q) - close
        self.oz = round(self.oz + math.copysign(close, q), 8)
        if abs(self.oz) < EPS:
            self.oz, self.avg = 0.0, 0.0
        if rest > EPS:                      # flipped through zero
            self.oz, self.avg = math.copysign(rest, q), price
        return pnl

    def unrealized(self, mid: Optional[float]) -> float:
        return 0.0 if mid is None or not self.oz else (float(mid) - self.avg) * self.oz


# ── Greeks of the book ───────────────────────────────────────────────────────

def leg_greeks(leg: Leg, F: float, now: float, r: float,
               iv: Optional[float]) -> Optional[O.Greeks]:
    """Black-76 at ``iv`` (the leg's own when None is given); None without
    a volatility to price it."""
    vol = iv if iv is not None else leg.iv
    if vol is None or F is None or F <= 0:
        return None
    return O.black76(F, leg.strike, O.years_to(leg.expiry_ts, now), vol, r, leg.right)


def option_delta_oz(legs: Iterable[Leg], F: float, now: float, r: float,
                    iv_default: Optional[float] = None) -> Optional[float]:
    """The options' delta in oz of the future: Σ contracts × contract size ×
    delta. None when a held leg has no volatility (it cannot be hedged
    right, so nothing is)."""
    total = 0.0
    for leg in legs:
        if leg.contracts <= EPS:
            continue
        g = leg_greeks(leg, F, now, r, leg.iv if leg.iv is not None else iv_default)
        if g is None:
            return None
        total += g.delta * leg.contracts * leg.contract_size
    return total


def hedge_lots(net_oz: float, band_oz: float, contract_size: float,
               volume_step: float, volume_min: float = 0.0) -> float:
    """The signed lots to trade on the hedge so ``net_oz`` (options delta ×
    ratio + hedge, oz) returns to zero — 0 while it is within ``band_oz``.
    Rounded to the nearest ``volume_step``; under ``volume_min``, 0."""
    if abs(net_oz) <= band_oz + EPS or contract_size <= 0:
        return 0.0
    lots = -net_oz / contract_size
    step = float(volume_step or 0.0)
    if step > 0:
        lots = round(round(lots / step) * step, 8)
    if abs(lots) < max(float(volume_min or 0.0), EPS) - EPS:
        return 0.0
    return lots


# ── working an option order ──────────────────────────────────────────────────

def _to_tick(price: float, tick: float, up: bool) -> float:
    if not tick or tick <= 0:
        return price
    n = price / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 10)


def work_price(side: str, bid: float, ask: float, tick: float, elapsed_s: float,
               reprice_s: float, max_wait_s: float) -> float:
    """The limit price of an option order ``elapsed_s`` after it started:
    the mid (rounded to the passive side's tick), then each ``reprice_s`` a
    step toward the far touch (the ask for a buy, the bid for a sell), AT
    the far touch from ``max_wait_s`` on. Never through the far touch."""
    mid = (bid + ask) / 2.0
    if max_wait_s <= 0 or elapsed_s >= max_wait_s:
        return ask if side == "buy" else bid
    steps_total = max(math.ceil(max_wait_s / max(reprice_s, 1e-9)), 1)
    steps = min(int(elapsed_s // max(reprice_s, 1e-9)), steps_total)
    frac = steps / steps_total
    if side == "buy":
        return min(_to_tick(mid + frac * (ask - mid), tick, up=False), ask)
    return max(_to_tick(mid - frac * (mid - bid), tick, up=True), bid)


# ── the spread samples ───────────────────────────────────────────────────────

class SpreadSamples:
    """1 s spread samples ``(ts, spread)``, oldest first."""

    def __init__(self, period_min: float, avg_window_s: float) -> None:
        self.period_min = float(period_min)
        self.avg_window_s = float(avg_window_s)
        self.per_window = int(round(self.period_min * 60))
        self._s: deque = deque()

    def __len__(self) -> int:
        return len(self._s)

    def add(self, ts: float, spread: float) -> None:
        if self._s and ts <= self._s[-1][0]:
            return
        self._s.append((float(ts), float(spread)))
        keep = ts - (self.period_min + GRACE_MIN) * 60.0
        while self._s and self._s[0][0] < keep:
            self._s.popleft()

    def seed(self, rows: Iterable, now: float) -> int:
        """Older samples (``[[ts, spread], ...]``) taken in order, before
        anything this run sampled; returns how many were kept."""
        keep = now - (self.period_min + GRACE_MIN) * 60.0
        first = self._s[0][0] if self._s else float("inf")
        old = sorted((float(r[0]), float(r[1])) for r in rows
                     if isinstance(r, (list, tuple)) and len(r) >= 2
                     and keep <= float(r[0]) < first)
        self._s.extendleft(reversed(old))
        return len(old)

    def window(self, now: float) -> Optional[list]:
        """The band window's values: the newest ``period_min`` × 60 samples
        no older than the window + grace; None until a full window exists."""
        cutoff = now - (self.period_min + GRACE_MIN) * 60.0
        vals = [v for ts, v in self._s if ts >= cutoff][-self.per_window:]
        return vals if len(vals) >= self.per_window else None

    def fresh_count(self, now: float) -> int:
        cutoff = now - (self.period_min + GRACE_MIN) * 60.0
        return sum(1 for ts, _ in self._s if ts >= cutoff)

    def average(self, now: float) -> Optional[float]:
        """The mean of the last ``avg_window_s`` of samples (None if none)."""
        vals = [v for ts, v in self._s if ts >= now - self.avg_window_s]
        return sum(vals) / len(vals) if vals else None

    def rows(self) -> list:
        return [[round(ts, 2), round(v, 4)] for ts, v in self._s]


@dataclass
class Minutes:
    """Minute closes of a price ``[(minute_ts, price)]``, for realized vol."""
    keep_s: float = 3 * 86400.0
    rows: list = field(default_factory=list)

    def add(self, ts: float, price: float) -> None:
        m = float(int(ts // 60) * 60)
        if self.rows and self.rows[-1][0] == m:
            self.rows[-1] = (m, float(price))
        else:
            self.rows.append((m, float(price)))
        cut = ts - self.keep_s
        while self.rows and self.rows[0][0] < cut:
            self.rows.pop(0)

    def since(self, ts: float) -> list:
        return [r for r in self.rows if r[0] >= ts]
