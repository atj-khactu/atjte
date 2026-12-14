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

``quotes()`` is called every loop turn (``QUOTE_INTERVAL_S``, sooner on a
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
"""
from __future__ import annotations

from typing import Any, Optional

from atjte import custom_types as _ct
from atjte.engines.single.logic import Quote
from atjte.engines.single.single_engine import (UNIT_LABEL, SingleExchangeEngine,
                                                _log)

import strategy_settings as _S

__all__ = ["SingleExchangeBot", "Quote", "setting", "log", "UNIT_LABEL"]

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
              purpose: str = "entry", post_only: bool = True) -> Quote:
        """One wanted order (absolute price, base units). Give each order
        tracked separately its own *key*; the default numbers them per side
        in the order :meth:`quotes` returns them."""
        if key is None:
            key = f"{side}-{purpose}"
        return Quote(key=key, side=side, price=float(price), size=float(size),
                     purpose=purpose, post_only=bool(post_only))

    def position(self) -> float:
        """The signed position in base units (long > 0)."""
        return float(self.pos_units)

    def best_bid(self) -> Optional[float]:
        t = self.ticker()
        return float(t.bid) if t is not None and t.bid else None

    def best_ask(self) -> Optional[float]:
        t = self.ticker()
        return float(t.ask) if t is not None and t.ask else None

    def _banner(self) -> None:
        super()._banner()
        m = _ct.CURRENT
        if m is not None:
            _log(f"imported strategy type {m.name!r} ({m.label}, Single-Exchange)")
