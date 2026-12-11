"""BOLLINGER LADDER SPOT strategy (2026-12-01) — the Bollinger ladder for a
SPOT pair. Spot trading and futures trading are separate types: this one
runs ONLY on a spot pair (OKX's USDC/EUR), and ``bollinger`` ONLY on a
perpetual or a dated future; each refuses the other's market at start
(``CrossExchangeEngine._check_market_kind``).

The quoting is ``bollinger``'s (:mod:`atjte.strategy_types.arb.
bollinger_bot`), unchanged: entries on the ``BB_ENTRY_LADDER`` rungs below
(and, with ``BB_SHORT``, above) the rolling mean of the spread, exits on
``BB_EXIT_LADDER``. What is spot about it:

- **Inventory.** Spot holds what it trades: every entry is sized to the
  FREE balance it spends (a buy to the free quote currency / (price x
  ``SPOT_FUNDS_SAFETY``), a sell to the base held) by the engine's spot
  pre-place check, and the position is the base balance less
  ``BASE_INVENTORY_UNITS``. The template sets ``SPOT_FUNDS_SAFETY`` to 1.05.
- **Long only by default.** A spot account cannot sell what it does not
  hold: the template has ``BB_SHORT = False`` and ``MAX_SHORT_UNITS = 0``.

    python -m atjte bot <project>/strategies/bollinger_ladder_spot_bot
"""

from __future__ import annotations

from atjte.strategy_types.arb.bollinger_bot.bollinger_bot import BollingerBot     # noqa: E402


class BollingerLadderSpotBot(BollingerBot):
    STRATEGY_KEY = "bollinger_ladder_spot"
    STRATEGY_LABEL = "Bollinger ladder spot bot"
    MARKET_ONLY = "spot"
    MARKET_ALT_TYPE = "bollinger"


def main() -> None:
    BollingerLadderSpotBot().run()


if __name__ == "__main__":
    raise SystemExit("this is the atjte library's strategy type, not a runnable copy — a "
                     "project runs its folder: python -m atjte bot "
                     "<project>/strategies/bollinger_ladder_spot_bot")
