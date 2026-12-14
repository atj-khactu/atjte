"""Grid ladder — a Single-Exchange template made by the atjte backtester.

Levels sit at center × (1 + k·STEP_BPS/1e4), k = ±1 … ±LEVELS. Holding i
units of ORDER_SIZE_UNITS (long > 0), the next buy rests at level −(i+1)
and the next sell at level −(i−1): the deeper the price goes, the more is
held, and every unit sells one step above where it was bought (shorts the
mirror). The center is CENTER_PRICE / the first mid (``fixed``) or an
exponential average of the mid sampled every SAMPLE_MIN minutes (``ema``,
on ``self.now()``, so a backtest replays it). A level the market has
passed rests at the touch (post-only never crosses).
"""
from __future__ import annotations

from atjte.sdk.single_exchange import SingleExchangeBot, setting

MODE = str(setting("CENTER_MODE") or "ema")
FIXED = setting("CENTER_PRICE")
SAMPLE_S = int(setting("SAMPLE_MIN")) * 60
ALPHA = 2.0 / (int(setting("EMA_SAMPLES")) + 1.0)
STEP = float(setting("STEP_BPS")) / 1e4
LEVELS = int(setting("LEVELS"))
SIZE = float(setting("ORDER_SIZE_UNITS"))


class GridLadderBot(SingleExchangeBot):

    def __init__(self) -> None:
        super().__init__()
        self.center = float(FIXED) if MODE == "fixed" and FIXED else None
        self.slot = None

    def update_center(self, mid: float) -> None:
        if MODE == "fixed":
            if self.center is None:
                self.center = mid
            return
        slot = int(self.now() // SAMPLE_S)
        if slot != self.slot:
            self.slot = slot
            self.center = mid if self.center is None else (
                self.center + ALPHA * (mid - self.center))

    def level(self, k: int) -> float:
        return self.center * (1.0 + k * STEP)

    def quotes(self):
        mid = self.mid()
        if mid is None or SIZE <= 0:
            return []
        self.update_center(mid)
        bid, ask = self.best_bid(), self.best_ask()
        i = round(self.position() / SIZE)
        out = []
        if i < LEVELS:
            out.append(self.quote("buy", min(self.level(-(i + 1)), bid), SIZE, key="buy",
                                  purpose="exit" if i < 0 else "entry"))
        if i > -LEVELS:
            out.append(self.quote("sell", max(self.level(-(i - 1)), ask), SIZE, key="sell",
                                  purpose="exit" if i > 0 else "entry"))
        return out

    def state(self):
        return {"center": self.center, "levels_held": round(self.position() / SIZE)
                if SIZE else 0}
