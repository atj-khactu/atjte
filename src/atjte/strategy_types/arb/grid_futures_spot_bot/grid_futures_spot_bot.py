"""GRID-FUTURES SPOT strategy (2026-12-01) — the grid-futures bot for a SPOT
market. Spot trading and futures trading are separate types: this one runs
ONLY on a spot pair (OKX's USDC/EUR, Kraken's PAXG/USD), and
``grid_futures`` ONLY on a perpetual or a dated future. Each refuses to
start on the other kind.

The grid and the carry center are ``grid_futures``' (:mod:`atjte.
strategy_types.arb.grid_futures_bot`), unchanged. What is spot about it:

- **No expiry of its own.** A spot pair never expires. A carry
  (``CARRY_ANNUAL_PCT`` other than 0, a futures HEDGE or reference) counts to
  ``CONVERGENCE_DATE`` / ``CARRY_EXPIRY``, which must then be set; with no
  carry (0, the default here) the center is ``GRID_CENTER`` and no date is
  needed: a reference that already carries the future's basis (the median
  offset of ``PRICE_REFERENCE = 'databento'``) needs none on top.
- **Inventory.** Spot holds what it trades: every entry is sized to the FREE
  balance it spends (a buy to the free quote currency / (price x
  ``SPOT_FUNDS_SAFETY``), a sell to the base held) by the engine's spot
  pre-place check, and the position is the base balance less
  ``BASE_INVENTORY_UNITS``. The template sets ``SPOT_FUNDS_SAFETY`` to 1.05
  (the engine's 2.0 leaves half the balance unused).

    python -m atjte bot <project>/strategies/grid_futures_spot_bot
"""

from __future__ import annotations

from datetime import datetime, timezone

from atjte.engines.arb.arb_bot import _log                                          # noqa: E402
from atjte.strategy_types.arb.grid_bot import grid_bot as _grid                     # noqa: E402
from atjte.strategy_types.arb.grid_bot.grid_bot import GridBot                      # noqa: E402
from atjte.strategy_types.arb.grid_futures_bot import grid_futures_bot as _gf       # noqa: E402
from atjte.strategy_types.arb.grid_futures_bot.grid_futures_bot import (            # noqa: E402
    GridFuturesBot,
)

#: a spot pair with no carry never expires: the "expiry" the carry machinery
#: counts to is this far away (no entry cut-off, no close-before-delivery)
NO_EXPIRY = datetime(2100, 1, 1, tzinfo=timezone.utc)


def carry_on() -> bool:
    return bool(_gf.CARRY_ANNUAL_PCT)


class GridFuturesSpotBot(GridFuturesBot):
    STRATEGY_KEY = "grid_futures_spot"
    STRATEGY_LABEL = "grid futures spot bot"
    MARKET_ONLY = "spot"
    MARKET_ALT_TYPE = "grid_futures"

    def _expiry(self) -> datetime:
        if self._expiry_cached is not None:
            return self._expiry_cached
        if _gf.CARRY_EXPIRY is not None or carry_on():
            if _gf.CARRY_EXPIRY is None and _gf.CONVERGENCE_DATE is not None:
                # the carry counts to the convergence date; trading never ends
                self._expiry_cached = NO_EXPIRY
                return self._expiry_cached
            if _gf.CARRY_EXPIRY is None:
                raise RuntimeError(
                    f"CARRY_ANNUAL_PCT = {_gf.CARRY_ANNUAL_PCT:g} on the spot pair "
                    f"{self.venue.symbol}: a spot pair has no expiry to count the carry to "
                    f"- set CONVERGENCE_DATE (the futures leg's delivery day) or "
                    f"CARRY_ANNUAL_PCT = 0")
            return super()._expiry()
        self._expiry_cached = NO_EXPIRY
        return self._expiry_cached

    def _venue_ready(self) -> None:
        if carry_on() or _gf.CARRY_EXPIRY is not None:
            super()._venue_ready()          # the grid-futures carry, as it is
            return
        GridBot._venue_ready(self)
        _log(f"grid futures spot: no carry (CARRY_ANNUAL_PCT 0): the grid center is "
             f"GRID_CENTER {_grid.GRID_CENTER:+g}; entries sized to the free balance "
             f"(SPOT_FUNDS_SAFETY)")


def main() -> None:
    GridFuturesSpotBot().run()


if __name__ == "__main__":
    raise SystemExit("this is the atjte library's strategy type, not a runnable copy — a "
                     "project runs its folder: python -m atjte bot "
                     "<project>/strategies/grid_futures_spot_bot")
