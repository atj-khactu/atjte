"""BOLLINGER LADDER strategy — scales in and out of the spread's rolling
Bollinger bands in slices of the position cap.

The bands are the Bollinger strategy's (:mod:`atjte.strategy_types.arb.
bollinger_bot`): the mean and population σ of the spread over the last
``BB_PERIOD_MIN`` minutes, ``BB_MIN_STD`` as a floor under σ. What this type
quotes instead of the two single bands is two LADDERS, ``[(cumulative
fraction of the cap, σ multiplier), ...]`` with the fractions strictly
rising to 1.0, applied to both sides:

- ``BB_ENTRY_LADDER``: ``[(0.5, 1.5), (1.0, 3.0)]`` buys the first half of
  ``MAX_POSITION_UNITS`` at mean − 1.5σ and the rest at mean − 3σ (a short
  the mirror, above the mean, up to ``MAX_SHORT_UNITS``). Entries fill
  bottom-up: the next slice is quoted once the previous one is full.
- ``BB_EXIT_LADDER``: the same shape for the exits, which unwind TOP-DOWN.
  ``[(1.0, 0.0)]`` takes the whole position out at the mean.

Orders go one ``ORDER_SIZE_UNITS`` clip at a time. Both ladders and the caps
are REQUIRED: the slices are fractions of them, so the bot refuses to start
without them. There is no single band here: one band is the Bollinger type.

Entry point: a project's strategy folder runs it (``python -m atjte bot
<project>/strategies/<folder>``, ``STRATEGY_TYPE = 'bollinger_ladder_bot'``
in its settings).
"""

from __future__ import annotations

import strategy_settings as _S                                                    # noqa: E402

for _name in ("BB_ENTRY_LADDER", "BB_EXIT_LADDER"):
    if getattr(_S, _name, None) is None:
        raise RuntimeError(
            f"{_name} is required by the Bollinger ladder: [(cumulative fraction of the "
            f"cap, sigma), ...] with fractions rising to 1.0, e.g. "
            f"{'[(0.5, 1.5), (1.0, 3.0)]' if _name == 'BB_ENTRY_LADDER' else '[(1.0, 0.0)] (all out at the mean)'}"
            f" — for one entry band and one exit band, run the Bollinger type")

from atjte.strategy_types.arb.bollinger_bot.bollinger_bot import BollingerBot     # noqa: E402


class BollingerLadderBot(BollingerBot):
    STRATEGY_KEY = "bollinger_ladder"
    STRATEGY_LABEL = "Bollinger ladder MM bot"


def main() -> None:
    BollingerLadderBot().run()


if __name__ == "__main__":
    main()
