"""Spread band — the sample imported strategy type (Cross-Exchange).

One buy at mean - k x std of the spread, one sell at mean + k x std, sized
so the position never passes MAX_POSITION_UNITS either way; a position is
unwound by the opposite side's order (marked 'exit' so it survives
close-only). Every input comes from strategy.json through ``setting()``.
"""
from __future__ import annotations

import statistics

from atjte.sdk.cross_exchange import CrossExchangeBot, setting

WINDOW_MIN = int(setting("WINDOW_MIN"))
BAND_STD_MULT = float(setting("BAND_STD_MULT"))
MIN_BAND = float(setting("MIN_BAND"))
ORDER_SIZE = float(setting("ORDER_SIZE_UNITS"))
MAX_POS = float(setting("MAX_POSITION_UNITS"))
SIDES = setting("SIDES")
WARMUP_LOG = bool(setting("WARMUP_LOG"))


class SpreadBandBot(CrossExchangeBot):
    CLIP_SETTING = "ORDER_SIZE_UNITS"
    # keep enough 1 s samples for the window (+ 10 min of slack)
    SAMPLES_KEEP_S = (WINDOW_MIN + 10) * 60.0

    def band(self):
        closes = [v for _ts, v in self.spread_bars()][-WINDOW_MIN:]
        if len(closes) < WINDOW_MIN:
            if WARMUP_LOG:
                self.log_once("warmup", f"spread band warm-up: {len(closes)}/{WINDOW_MIN} "
                                        f"minutes — not quoting")
            return None
        mean = statistics.fmean(closes)
        half = max(BAND_STD_MULT * statistics.pstdev(closes), MIN_BAND)
        return mean, half

    def orders(self):
        b = self.band()
        if b is None:
            return []
        mean, half = b
        pos = self.position()
        out = []
        buy_room = MAX_POS - pos
        if SIDES in ("both", "long") or pos < 0:
            size = min(ORDER_SIZE, buy_room) if pos >= 0 else min(ORDER_SIZE, -pos)
            out.append(self.order("buy", mean - half, size,
                                  purpose="exit" if pos < 0 else "entry"))
        sell_room = MAX_POS + pos
        if SIDES in ("both", "short") or pos > 0:
            size = min(ORDER_SIZE, sell_room) if pos <= 0 else min(ORDER_SIZE, pos)
            out.append(self.order("sell", mean + half, size,
                                  purpose="exit" if pos > 0 else "entry"))
        return out

    def state(self):
        b = self.band()
        if b is None:
            return {"warming_up": True}
        mean, half = b
        return {"mean": round(mean, 6), "half_band": round(half, 6),
                "levels": [mean - half, mean + half]}
