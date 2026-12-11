"""CROSS-EXCHANGE strategies: the base an imported strategy type with
``"base": "cross_exchange"`` subclasses.

A cross-exchange strategy quotes the VENUE leg (``legs.venue`` of its
strategy.json) at levels of the SPREAD to the HEDGE leg (``legs.hedge``)::

    spread = venue price - HEDGE_RATIO x hedge price

and every venue fill is hedged on the hedge leg at once. Everything except
the quoting decision is the arb engine's — the same as the library's grid,
Bollinger and fixed types: the fills stream, the immediate hedge, amend /
re-quote, margin and funding gates, the reconciler, the session gate and
breaks, the daily loss / volume limits, state, reporting and teardown.

A strategy supplies ONE method, :meth:`CrossExchangeBot.orders`::

    from atjte.sdk.cross_exchange import CrossExchangeBot, setting

    BAND = setting("BAND_WIDTH")             # an input of strategy.json
    SIZE = setting("ORDER_SIZE_UNITS")

    class SpreadBand(CrossExchangeBot):
        CLIP_SETTING = "ORDER_SIZE_UNITS"
        def orders(self):
            pos = self.position()
            out = []
            if pos < SIZE:
                out.append(self.order("buy", -BAND, SIZE - max(pos, 0)))
            if pos > -SIZE:
                out.append(self.order("sell", +BAND, SIZE + min(pos, 0)))
            return out

``orders()`` is called on every quote cycle and returns the orders that
SHOULD rest now; the engine diffs them against what rests (keyed by
``key``), amends or replaces what moved and cancels what is gone. A
``level`` is a spread level in the pair's price points: a buy rests at the
hedge's bid + level, a sell at its ask + level. ``purpose='exit'`` marks an
order that reduces the position, so it survives close-only, the daily
limits and the margin gates while entries are pulled.

Sizes are in BASE UNITS of the venue market (an input with ``"size": true``
is multiplied by the contract size under ``SIZE_UNIT = 'contracts'``). The
engine clamps nothing for you beyond its own risk limits: cap the position
in ``orders()``.
"""
from __future__ import annotations

from typing import Any, Optional

from atjte import custom_types as _ct
from atjte.engines.arb.arb_bot import POS_EPS, UNIT_LABEL, CrossExchangeEngine, _log
from atjte.engines.common.grid_model import DesiredOrder

import strategy_settings as _S    # the strategy's own file (bound by the runtime)

__all__ = ["CrossExchangeBot", "DesiredOrder", "setting", "log", "UNIT_LABEL"]

log = _log


def setting(name: str, default: Any = None) -> Any:
    """The strategy's value of setting *name* (an input of strategy.json, or
    any engine setting it overrides): its own file's, else the input's
    default from the manifest, else *default*."""
    if hasattr(_S, name):
        return getattr(_S, name)
    m = _ct.CURRENT
    inp = m.input(name) if m else None
    if inp is not None and inp.has_default:
        return inp.default
    return default


class CrossExchangeBot(CrossExchangeEngine):
    """Subclass this, implement :meth:`orders`; optionally :meth:`state`
    (shown in the heartbeat / panel) and :meth:`banner_lines`."""

    STRATEGY_KEY = "custom"
    #: the input that sizes ONE order (base units): the engine's amend
    #: tolerance and minimum-size check read it; None = the venue minimum
    CLIP_SETTING: Optional[str] = None

    def __init_subclass__(cls, **kw) -> None:
        super().__init_subclass__(**kw)
        m = _ct.CURRENT
        if m is not None:
            if "STRATEGY_LABEL" not in cls.__dict__:
                cls.STRATEGY_LABEL = m.label
            if "SIZE_SETTINGS" not in cls.__dict__:
                cls.SIZE_SETTINGS = m.size_settings

    # ── what a strategy writes ───────────────────────────────────────────────
    def orders(self) -> list[DesiredOrder]:
        """The orders that should rest NOW (see the module docstring)."""
        raise NotImplementedError("a CrossExchangeBot implements orders()")

    def state(self) -> dict:
        """Strategy figures for the heartbeat (``bot_state.json`` -> the
        panel). JSON-serialisable values; ``levels`` (a list of spread
        levels) is drawn on the panel's spread chart."""
        return {}

    def banner_lines(self) -> list[str]:
        """Extra lines logged once at start."""
        return []

    # ── helpers ──────────────────────────────────────────────────────────────
    @staticmethod
    def order(side: str, level: float, size: float, *, key: Optional[str] = None,
              purpose: str = "entry", level_index: int = 1) -> DesiredOrder:
        """One desired order. *key* defaults to ``<purpose>-<side>-<index>``:
        give each order that should be tracked separately its own key."""
        if side not in ("buy", "sell"):
            raise ValueError(f"side {side!r}: 'buy' or 'sell'")
        if purpose not in ("entry", "exit"):
            raise ValueError(f"purpose {purpose!r}: 'entry' or 'exit'")
        return DesiredOrder(key=key or f"{purpose}-{side}-{level_index}", side=side,
                            purpose=purpose, level_index=int(level_index),
                            level=float(level), size=float(size))

    def position(self) -> float:
        """The signed venue position in base units (long > 0)."""
        return self._position_units()

    def min_order_size(self) -> float:
        """The venue's minimum order size in base units."""
        return max(float(self.amount_min or 0.0), POS_EPS)

    def spread_samples(self) -> list[tuple[float, float]]:
        """The 1-second spread history ``[(unix ts, spread), ...]``, oldest
        first (the engine keeps ``SAMPLES_KEEP_S``, 3 h by default; raise it
        on the subclass for a longer window)."""
        return list(self._samples)

    def spread_bars(self) -> list[tuple[float, float]]:
        """One-minute spread closes ``[(minute start, close), ...]``, built
        from :meth:`spread_samples` (the last sample of each minute)."""
        out: list[tuple[float, float]] = []
        for ts, v in self._samples:
            m = float(int(ts // 60) * 60)
            if out and out[-1][0] == m:
                out[-1] = (m, v)
            else:
                out.append((m, v))
        return out

    def log_once(self, key: str, msg: str) -> None:
        """Log *msg* once until a different message is logged under *key*."""
        self._log_once(key, msg)

    # ── the engine's hooks (do not override) ─────────────────────────────────
    def _clip_units(self) -> float:
        v = setting(self.CLIP_SETTING) if self.CLIP_SETTING else None
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = 0.0
        return v if v > 0 else self.min_order_size()

    def _target_orders(self) -> list[DesiredOrder]:
        out = []
        floor = self.min_order_size()
        for o in self.orders() or ():
            if not isinstance(o, DesiredOrder):
                raise TypeError(f"orders() returned {type(o).__name__}, not a DesiredOrder "
                                f"(build them with self.order(...))")
            if o.size >= floor:
                out.append(o)
        return out

    def _extra_state(self) -> dict:
        m = _ct.CURRENT
        st = dict(self.state() or {})
        st.setdefault("type", m.name if m else "custom")
        return {"custom": st}

    def _banner(self) -> None:
        super()._banner()
        m = _ct.CURRENT
        if m is not None:
            _log(f"imported strategy type {m.name!r} ({m.label}, Cross-Exchange)")
        for line in self.banner_lines() or ():
            _log(str(line))
