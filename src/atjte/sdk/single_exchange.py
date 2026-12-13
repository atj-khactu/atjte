"""SINGLE-EXCHANGE strategies: the base an imported strategy type with
``"base": "single_exchange"`` subclasses — one venue market, no hedge leg
(the engine: :mod:`atjte.engines.single.single_engine`).

A strategy supplies ONE method, :meth:`SingleExchangeBot.quotes`::

    from atjte.sdk.single_exchange import SingleExchangeBot, setting

    SPREAD = setting("HALF_SPREAD_BPS")
    SIZE = setting("ORDER_SIZE_UNITS")

    class MidMaker(SingleExchangeBot):
        def quotes(self):
            mid = self.mid()
            if mid is None:
                return []
            off = mid * SPREAD / 1e4
            return [self.quote("buy", mid - off, SIZE),
                    self.quote("sell", mid + off, SIZE)]

``quotes()`` is called every loop turn (``POLL_INTERVAL_S``, sooner on a
ticker push) and returns the orders that SHOULD rest now: an ABSOLUTE limit
price and a size in BASE UNITS each, keyed (``key``, default
``<side>-<n>``). The engine rounds them to the market, applies its limits
(``MAX_POSITION_UNITS`` / ``MAX_SHORT_UNITS`` counting every resting order
of a side as filled, ``CLOSE_ONLY``, the daily loss / volume limits), and
places, amends and cancels to match. It quotes only while the venue's
streams are live (websocket or sleep), and pulls everything when they are
not. ``purpose='exit'`` orders go out reduce-only where the venue has the
flag. ``LIVE_TRADING = False`` sends nothing (DRY RUN: the heartbeat shows
the intended orders).

EXTRA MARKETS on the same gateway (a spot leg and a perpetual hedging it,
say): return them from :meth:`SingleExchangeBot.extra_legs` and name one
with ``leg=`` wherever a market is meant::

    def extra_legs(self):
        return {"perp": LegSpec(PERP_SYMBOL, market_kind="swap", max_long=0,
                                max_short=CAP)}

    def quotes(self):
        return [self.quote("buy", self.best_bid(), 0.1),                  # own market
                self.quote("sell", self.best_ask("perp"), 0.1, leg="perp")]

Each leg has its own caps, position (``self.position("perp")``), orders
and report folder; the daily loss and volume limits count every market
together, and one market's stream down pulls the orders of all of them.
"""
from __future__ import annotations

from typing import Any, Optional

from atjte import custom_types as _ct
from atjte.engines.single.logic import Quote
from atjte.engines.single.single_engine import (UNIT_LABEL, LegSpec, SingleExchangeEngine,
                                                _log)

import strategy_settings as _S

__all__ = ["SingleExchangeBot", "Quote", "LegSpec", "setting", "log", "UNIT_LABEL"]

log = _log


def setting(name: str, default: Any = None) -> Any:
    """The strategy's value of *name*: its own file's, else the input's
    default from strategy.json, else *default*."""
    if hasattr(_S, name):
        return getattr(_S, name)
    m = _ct.CURRENT
    inp = m.input(name) if m else None
    if inp is not None and inp.has_default:
        return inp.default
    return default


class SingleExchangeBot(SingleExchangeEngine):
    """Subclass this and implement :meth:`quotes`; optionally :meth:`state`,
    :meth:`banner_lines` and :meth:`on_fill`."""

    STRATEGY_KEY = "custom"

    def __init_subclass__(cls, **kw) -> None:
        super().__init_subclass__(**kw)
        m = _ct.CURRENT
        if m is not None and "STRATEGY_LABEL" not in cls.__dict__:
            cls.STRATEGY_LABEL = m.label

    def quote(self, side: str, price: float, size: float, *, key: Optional[str] = None,
              purpose: str = "entry", post_only: bool = True,
              leg: Optional[str] = None, ioc: bool = False) -> Quote:
        """One wanted order (absolute price, base units). Give each order
        tracked separately its own *key*; the default numbers them per side
        in the order :meth:`quotes` returns them. *leg*: one of
        :meth:`extra_legs` (default the strategy's own market). *ioc*: sent
        once as an immediate-or-cancel limit at *price* (a taker order, a
        market order with a price limit) — while its fill is awaited
        (:meth:`orders_in_flight`) no other IOC goes to that market."""
        if key is None:
            key = f"{side}-{purpose}"
        return Quote(key=key, side=side, price=float(price), size=float(size),
                     purpose=purpose, post_only=bool(post_only) and not ioc,
                     leg=str(leg or ""), ioc=bool(ioc))

    def position(self, leg: Optional[str] = None) -> float:
        """The signed position in base units (long > 0)."""
        if leg:
            return float(self.legs[leg].pos_units)
        return float(self.pos_units)

    def _ticker_of(self, leg: Optional[str]):
        return self.legs[leg].ticker() if leg else self.ticker()

    def best_bid(self, leg: Optional[str] = None) -> Optional[float]:
        t = self._ticker_of(leg)
        return float(t.bid) if t is not None and t.bid else None

    def best_ask(self, leg: Optional[str] = None) -> Optional[float]:
        t = self._ticker_of(leg)
        return float(t.ask) if t is not None and t.ask else None

    def _banner(self) -> None:
        super()._banner()
        m = _ct.CURRENT
        if m is not None:
            _log(f"imported strategy type {m.name!r} ({m.label}, Single-Exchange)")
