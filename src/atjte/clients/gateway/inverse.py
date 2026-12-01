"""The INVERSE hedge, shared: a hedge instrument quoted the other way round
from the venue, presented to the engine as a synthetic ``1 / price``
instrument (2026-11-30 for IBKR's yen futures; 2026-12-01 generalised for
MT5's EURUSD against OKX's EUR-quoted USDC/EUR).

- prices are ``1 / p``, bid and ask swapped (bid = 1 / the real ask); bars,
  deals, positions and fills likewise; a bar's high is 1 / its low;
- sides are flipped: a synthetic SELL (the hedge of a venue buy) BUYS the
  real instrument, and a real long is a SHORT synthetic position;
- a lot stays one real lot, but what it hedges moves with the price (see
  :class:`InverseHedgeMixin`): the engine asks :meth:`units_per_lot` at
  start and keeps asking.
"""
from __future__ import annotations

import dataclasses
import math
from typing import Any, Iterable, Optional

from atjte.clients.base import OrderSide, PositionSide


def _inv(x: Any) -> Any:
    """1 / x for a positive number; anything else as it is."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return x
    return 1.0 / v if v > 0 else x


_FLIP_SIDE = {OrderSide.BUY: OrderSide.SELL, OrderSide.SELL: OrderSide.BUY}
_FLIP_POS = {PositionSide.LONG: PositionSide.SHORT, PositionSide.SHORT: PositionSide.LONG}


def _inv_digits(point: Any, p: float) -> tuple[int, float]:
    """(digits, point) of the synthetic 1/p: one real point moves 1/p by
    ``point / p**2``, rounded down to a power of ten (MJY 1e-7 at 0.0065 ->
    3 digits; EURUSD 1e-5 at 1.16 -> 6). Unknown: 5 digits."""
    try:
        pt, p = float(point), float(p)
    except (TypeError, ValueError):
        return 5, 1e-5
    if pt <= 0 or p <= 0:
        return 5, 1e-5
    d = max(0, -math.floor(math.log10(pt / (p * p))))
    return d, 10.0 ** -d


class InverseHedgeMixin:
    """The synthetic 1/price instrument over any MT5-wire hedge client (put
    it BEFORE the client class in the bases). ``INVERSE_POWER`` is how the
    venue's PnL is counted:

    - 2: the venue settles in the hedge's PROFIT currency (a USD perp on a
      yen-per-dollar price): one contract of ``M`` base covers ``M x p**2``
      venue units (IBKR's MJY vs xyz:JPY);
    - 1: the venue settles in the hedge's BASE currency (a EUR-quoted spot
      USDC/EUR against EURUSD): one lot covers ``M x p`` venue units, and
      the synthetic's profit currency is that base (EUR), the venue's own,
      so no FX_CONVERSION_SYMBOL.
    """
    INVERSE_POWER = 2

    def __init__(self, *, inverse_symbols: Iterable[str] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.inverse = {str(s).strip().upper() for s in (inverse_symbols or ()) if s}

    def _is_inv(self, symbol: Optional[str]) -> bool:
        return bool(symbol) and str(symbol).upper() in self.inverse

    # ── prices ───────────────────────────────────────────────────────────────
    def get_ticker(self, symbol: str):
        t = super().get_ticker(symbol)
        if not self._is_inv(symbol) or t is None:
            return t
        return dataclasses.replace(t, bid=_inv(t.ask), ask=_inv(t.bid), last=_inv(t.last))

    def bar_open(self, symbol: str, timeframe: str = "H1"):
        v = super().bar_open(symbol, timeframe)
        return _inv(v) if self._is_inv(symbol) else v

    def rates(self, symbol: str, frm, to, timeframe: str = "M1") -> list[dict]:
        bars = super().rates(symbol, frm, to, timeframe)
        if not self._is_inv(symbol):
            return bars
        out = []
        for b in bars or []:
            b = dict(b)
            hi, lo = b.get("high"), b.get("low")
            for k in ("open", "close"):
                if k in b:
                    b[k] = _inv(b[k])
            if hi is not None:
                b["low"] = _inv(hi)
            if lo is not None:
                b["high"] = _inv(lo)
            out.append(b)
        return out

    # ── size ─────────────────────────────────────────────────────────────────
    def units_per_lot(self, symbol: str) -> Optional[float]:
        """Venue units ONE contract hedges now: ``M x p**2`` (M = the
        contract's multiplier, p = the future's mid). None for a symbol that
        is not inverse (the engine's own contract / (k x fx) stands) or with
        no price."""
        if not self._is_inv(symbol):
            return None
        specs = super().get_symbol_specs(symbol)
        mult = float(specs.get("contract_size") or 0.0)
        p = self._mid(symbol)
        if mult <= 0 or p <= 0:
            return None
        return mult * p ** int(self.INVERSE_POWER)

    def _mid(self, symbol: str) -> float:
        """The REAL instrument's mid (0.0 = unknown)."""
        t = super().get_ticker(symbol)
        return (float(t.bid) + float(t.ask)) / 2.0 if t is not None and t.bid and t.ask else 0.0

    def get_symbol_specs(self, symbol: str) -> dict:
        specs = super().get_symbol_specs(symbol)
        if not self._is_inv(symbol):
            return specs
        specs = dict(specs)
        raw = dict(specs.get("raw") or {})
        raw["inverse_of_contract_size"] = specs.get("contract_size")
        specs["raw"] = raw
        upl = self.units_per_lot(symbol)
        if upl:
            specs["contract_size"] = upl          # in synthetic units, at this price
        if int(self.INVERSE_POWER) == 1:
            # the synthetic's PnL is in the pair's BASE currency (EUR for EURUSD)
            base = raw.get("currency_base") or str(symbol)[:3].upper()
            raw["inverse_of_currency_profit"] = raw.get("currency_profit")
            raw["currency_profit"] = base
        specs["digits"], specs["point"] = _inv_digits(specs.get("point"), self._mid(symbol))
        return specs

    # ── book ─────────────────────────────────────────────────────────────────
    def _flip_position(self, p):
        if not self._is_inv(getattr(p, "symbol", None)):
            return p
        return dataclasses.replace(p, side=_FLIP_POS.get(p.side, p.side),
                                   entry_price=_inv(p.entry_price),
                                   current_price=_inv(p.current_price))

    def get_positions(self, symbol: Optional[str] = None):
        return [self._flip_position(p) for p in (super().get_positions(symbol) or [])]

    def history_deals(self, frm, to, symbol: Optional[str] = None):
        out = []
        for d in super().history_deals(frm, to, symbol) or []:
            if isinstance(d, dict) and self._is_inv(d.get("symbol")):
                d = dict(d)
                if d.get("type") in (0, 1):               # MT5 DEAL_TYPE_BUY / SELL
                    d["type"] = 1 - d["type"]
                if "price" in d:
                    d["price"] = _inv(d["price"])
            out.append(d)
        return out

    # ── orders ───────────────────────────────────────────────────────────────
    def place_order(self, symbol: str, side: OrderSide, amount: float, *a: Any, **kw: Any):
        if not self._is_inv(symbol):
            return super().place_order(symbol, side, amount, *a, **kw)
        o = super().place_order(symbol, _FLIP_SIDE.get(side, side), amount, *a, **kw)
        if o is None:
            return o
        raw = o.raw
        if isinstance(raw, dict) and raw.get("price") is not None:
            raw = {**raw, "price": _inv(raw["price"])}
        return dataclasses.replace(o, side=_FLIP_SIDE.get(o.side, o.side),
                                   price=_inv(o.price), raw=raw)

    def calc_profit(self, symbol: str, side: str, lots: float, price_open: float,
                    price_close: float) -> Optional[float]:
        if not self._is_inv(symbol):
            return super().calc_profit(symbol, side, lots, price_open, price_close)
        flipped = {"buy": "sell", "sell": "buy"}.get(str(side).lower(), side)
        return super().calc_profit(symbol, flipped, lots, _inv(price_open), _inv(price_close))

    def calc_margin(self, symbol: str, side: str, lots: float,
                    price: Optional[float] = None) -> Optional[float]:
        if not self._is_inv(symbol):
            return super().calc_margin(symbol, side, lots, price)
        flipped = {"buy": "sell", "sell": "buy"}.get(str(side).lower(), side)
        return super().calc_margin(symbol, flipped, lots, _inv(price) if price else price)
