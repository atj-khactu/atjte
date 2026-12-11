"""Mid maker — the sample imported strategy type (Single-Exchange).

A bid and an ask HALF_SPREAD_BPS either side of the mid, both shifted
SKEW_BPS_PER_UNIT per unit held against the position (long: both lower, so
the ask fills sooner). The engine caps the position (MAX_POSITION_UNITS,
the same short) and stops entries past the day's loss limit.
"""
from __future__ import annotations

from atjte.sdk.single_exchange import SingleExchangeBot, setting

HALF = float(setting("HALF_SPREAD_BPS")) / 1e4
SKEW = float(setting("SKEW_BPS_PER_UNIT")) / 1e4
SIZE = float(setting("ORDER_SIZE_UNITS"))


class MidMakerBot(SingleExchangeBot):

    def fair(self):
        mid = self.mid()
        if mid is None:
            return None
        return mid * (1.0 - SKEW * self.position())

    def quotes(self):
        fair = self.fair()
        if fair is None:
            return []
        pos = self.position()
        return [self.quote("buy", fair * (1.0 - HALF), SIZE,
                           purpose="exit" if pos < 0 else "entry"),
                self.quote("sell", fair * (1.0 + HALF), SIZE,
                           purpose="exit" if pos > 0 else "entry")]

    def state(self):
        fair = self.fair()
        return {"fair": fair, "half_spread_bps": HALF * 1e4, "position": self.position()}
