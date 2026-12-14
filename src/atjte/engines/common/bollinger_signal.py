"""The Bollinger fair-basis signal, pure: what the Bollinger strategies
(``atjte.strategy_types.arb.bollinger_bot`` / ``bollinger_fair_basis_bot``)
quote, as functions another engine can run on the same spread — the gamma
engine (``atjte.engines.gamma``) trades options on exactly the levels the
GCG7 futures bot rests its orders at.

- :func:`bands`: mean and population sigma of a window of spread values,
  sigma floored at ``min_std``;
- :func:`ladder_orders`: the σ-ladder's entries and exits for a signed
  position (the Bollinger bot's ladder branch, both sides);
- :func:`fair_basis` / :func:`filter_orders`: the fair-basis direction
  filter and exit hold (``bollinger_fair_basis_bot`` imports them from here);
- :func:`crossed`: whether a level is reached by a spread — a buy level at
  or above it, a sell level at or below it (where a resting post-only order
  at that level would have filled).
"""
from __future__ import annotations

import math
from typing import Optional, Sequence

from .grid_model import (
    DesiredOrder, bollinger_ladder_orders, bollinger_short_ladder_orders,
)


def bands(values: Sequence[float], min_std: Optional[float] = None
          ) -> Optional[tuple[float, float, float]]:
    """``(mean, sigma, raw sigma)`` of ``values`` (population sigma; the
    floor ``min_std`` applied to sigma, not to the raw one). None when
    empty."""
    vals = [float(v) for v in values]
    if not vals:
        return None
    mean = sum(vals) / len(vals)
    raw = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
    std = max(raw, float(min_std)) if min_std else raw
    return mean, std, raw


def ladder_orders(pos: float, mean: float, std: float, *, long_cap: float,
                  short_cap: float, clip: float, entry_ladder: list,
                  exit_ladder: list, min_size: float = 0.0,
                  zero_rule: bool = False, short: bool = True,
                  zero_band: float = 0.0) -> list[DesiredOrder]:
    """The Bollinger ladder for the signed position ``pos`` (+ long):
    the long side's entries and exits, and the short side's when ``short``
    and ``short_cap`` > 0."""
    out = bollinger_ladder_orders(max(pos, 0.0), mean, std, cap=long_cap, clip=clip,
                                  entry_ladder=entry_ladder, exit_ladder=exit_ladder,
                                  min_size=min_size, zero_rule=zero_rule,
                                  zero_band=zero_band)
    if short and (short_cap or 0) > 0:
        out += bollinger_short_ladder_orders(max(-pos, 0.0), mean, std, cap=short_cap,
                                             clip=clip, entry_ladder=entry_ladder,
                                             exit_ladder=exit_ladder, min_size=min_size,
                                             zero_rule=zero_rule, zero_band=zero_band)
    return out


def fair_basis(ref: float, annual_pct: float, days: float, offset: float = 0.0) -> float:
    """``offset + ref × annual_pct/100 × days / 365`` (spread points)."""
    return offset + float(ref) * float(annual_pct) / 100.0 * max(float(days), 0.0) / 365.0


def filter_orders(orders: list[DesiredOrder], center: float, spread: Optional[float],
                  gate: bool, hold_distance,
                  tolerance: float = 0.0) -> tuple[list[DesiredOrder], bool]:
    """``(orders kept, exits held)`` — pure. ``gate``: a buy entry only at a
    level below ``center + tolerance``, a sell entry only above ``center -
    tolerance`` (spread points; 0 = strictly either side of it).
    ``hold_distance``: every exit dropped while ``|spread − center|``
    exceeds it."""
    tol = max(float(tolerance or 0.0), 0.0)
    out = []
    for d in orders:
        if gate and d.purpose == "entry":
            if d.side == "buy" and not d.level < center + tol:
                continue
            if d.side == "sell" and not d.level > center - tol:
                continue
        out.append(d)
    held = bool(hold_distance and spread is not None
                and abs(float(spread) - center) > float(hold_distance))
    if held:
        out = [d for d in out if d.purpose != "exit"]
    return out, held


def crossed(order: DesiredOrder, spread: Optional[float]) -> bool:
    """Whether ``spread`` has reached the order's level: a BUY of the spread
    at or below its level, a SELL at or above it."""
    if spread is None:
        return False
    s = float(spread)
    return s <= order.level + 1e-12 if order.side == "buy" else s >= order.level - 1e-12
