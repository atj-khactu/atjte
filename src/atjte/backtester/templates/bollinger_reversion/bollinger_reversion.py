"""Bollinger reversion — a Single-Exchange template made by the atjte
backtester (it runs in the Strategy Panel as it is backtested).

The mid is sampled once per SAMPLE_MIN minutes on a fixed UTC grid
(``self.now()``, so a backtest replays it); the last WINDOW samples give
the average and the population standard deviation. Flat: a post-only buy
rests at average − k·σ and a sell at average + k·σ (k = ENTRY_STD_MULT, the
distance at least MIN_BAND_BPS). Long: one post-only sell at
average − EXIT_STD_MULT·σ; short: one buy at average + EXIT_STD_MULT·σ. A
level the market has passed rests at the touch instead (post-only never
crosses). The engine caps the position (MAX_POSITION_UNITS) and stops
entries past the day's loss limit.
"""
from __future__ import annotations

import math
from collections import deque

from atjte.sdk.single_exchange import SingleExchangeBot, setting

SAMPLE_S = int(setting("SAMPLE_MIN")) * 60
WINDOW = int(setting("WINDOW"))
K = float(setting("ENTRY_STD_MULT"))
EXIT_K = float(setting("EXIT_STD_MULT"))
MIN_BAND = float(setting("MIN_BAND_BPS")) / 1e4
SIDES = str(setting("SIDES") or "both")
SIZE = float(setting("ORDER_SIZE_UNITS"))


class BollingerReversionBot(SingleExchangeBot):

    def __init__(self) -> None:
        super().__init__()
        self.samples: deque = deque(maxlen=WINDOW)
        self.slot = None

    def sample(self, mid: float) -> None:
        slot = int(self.now() // SAMPLE_S)
        if slot != self.slot:
            self.slot = slot
            self.samples.append(mid)

    def bands(self):
        if len(self.samples) < WINDOW:
            return None
        n = len(self.samples)
        mean = sum(self.samples) / n
        sd = math.sqrt(sum((x - mean) ** 2 for x in self.samples) / n)
        half = max(K * sd, MIN_BAND * mean)
        return mean, sd, mean - half, mean + half

    def quotes(self):
        mid = self.mid()
        if mid is None:
            return []
        self.sample(mid)
        b = self.bands()
        if b is None:
            return []
        mean, sd, lower, upper = b
        bid, ask = self.best_bid(), self.best_ask()
        pos = self.position()
        eps = 1e-12
        if pos > eps:
            return [self.quote("sell", max(mean - EXIT_K * sd, ask), pos, key="exit",
                               purpose="exit")]
        if pos < -eps:
            return [self.quote("buy", min(mean + EXIT_K * sd, bid), -pos, key="exit",
                               purpose="exit")]
        out = []
        if SIDES in ("both", "long"):
            out.append(self.quote("buy", min(lower, bid), SIZE, key="entry-long"))
        if SIDES in ("both", "short"):
            out.append(self.quote("sell", max(upper, ask), SIZE, key="entry-short"))
        return out

    def state(self):
        b = self.bands()
        if b is None:
            return {"warming_up": f"{len(self.samples)}/{WINDOW} samples"}
        mean, sd, lower, upper = b
        return {"mean": mean, "sd": sd, "lower": lower, "upper": upper,
                "position": self.position()}
