"""Black-76, implied volatility and realized volatility
(``atjte.engines.common.options``), and the shared Bollinger signal
(``atjte.engines.common.bollinger_signal``)."""
from __future__ import annotations

import math
import unittest

from atjte.engines.common import bollinger_signal as BS
from atjte.engines.common import options as O
from atjte.engines.common.grid_model import DesiredOrder


class Black76Test(unittest.TestCase):

    def test_the_textbook_value(self):
        g = O.black76(100.0, 100.0, 1.0, 0.2, 0.0, "call")
        self.assertAlmostEqual(g.price, 7.9656, places=4)
        self.assertAlmostEqual(g.delta, 0.5398, places=4)

    def test_put_call_parity(self):
        F, K, t, s, r = 3700.0, 3650.0, 0.17, 0.21, 0.04
        c = O.black76(F, K, t, s, r, "C").price
        p = O.black76(F, K, t, s, r, "P").price
        self.assertAlmostEqual(c - p, math.exp(-r * t) * (F - K), places=8)

    def test_greeks_match_finite_differences(self):
        F, K, t, s, r = 3700.0, 3700.0, 0.17, 0.2, 0.04
        for right in ("call", "put"):
            g = O.black76(F, K, t, s, r, right)
            h = 0.01
            up, dn = (O.black76(F + h, K, t, s, r, right),
                      O.black76(F - h, K, t, s, r, right))
            self.assertAlmostEqual(g.delta, (up.price - dn.price) / (2 * h), places=5)
            self.assertAlmostEqual(g.gamma, (up.delta - dn.delta) / (2 * h), places=6)
            dv = (O.black76(F, K, t, s + 1e-5, r, right).price
                  - O.black76(F, K, t, s - 1e-5, r, right).price) / 2e-5
            self.assertAlmostEqual(g.vega, dv, places=3)
            dt = 1e-6
            dth = -(O.black76(F, K, t + dt, s, r, right).price
                    - O.black76(F, K, t - dt, s, r, right).price) / (2 * dt)
            self.assertAlmostEqual(g.theta, dth, places=2)
        self.assertLess(O.black76(F, K, t, s, r, "put").delta, 0)

    def test_at_expiry_it_is_intrinsic(self):
        g = O.black76(3720.0, 3700.0, 0.0, 0.2, 0.04, "call")
        self.assertEqual((g.price, g.delta, g.gamma), (20.0, 1.0, 0.0))
        g = O.black76(3720.0, 3700.0, 0.0, 0.2, 0.04, "put")
        self.assertEqual((g.price, g.delta), (0.0, 0.0))
        with self.assertRaises(ValueError):
            O.black76(3720.0, 3700.0, 0.1, 0.2, 0.0, "straddle")

    def test_implied_vol_round_trips(self):
        for right in ("call", "put"):
            for K in (3400.0, 3700.0, 4000.0):
                px = O.black76(3700.0, K, 0.17, 0.234, 0.04, right).price
                self.assertAlmostEqual(O.implied_vol(px, 3700.0, K, 0.17, 0.04, right),
                                       0.234, places=5)
        # under the intrinsic value: no volatility prices it
        self.assertIsNone(O.implied_vol(10.0, 3800.0, 3700.0, 0.17, 0.0, "call"))
        self.assertIsNone(O.implied_vol(0.0, 3700.0, 3700.0, 0.17, 0.0, "call"))

    def test_nearest_strike_and_years(self):
        self.assertEqual(O.nearest_strike([3650, 3700, 3750], 3712.0), 3700.0)
        self.assertEqual(O.nearest_strike([3650, 3700], 3675.0), 3650.0)     # tie: lower
        self.assertIsNone(O.nearest_strike([], 3700.0))
        self.assertAlmostEqual(O.years_to(86400 * 365, 0), 1.0)
        self.assertEqual(O.years_to(0, 10), 0.0)

    def test_realized_vol_is_scaled_by_each_interval(self):
        # +/-1% every minute: sigma = 0.01 per sqrt(minute)
        pts = [(i * 60.0, 100.0 * (1.01 if i % 2 else 1.0)) for i in range(50)]
        rv = O.realized_vol(pts)
        expect = math.log(1.01) * math.sqrt(O.SECONDS_PER_YEAR / 60.0)
        self.assertAlmostEqual(rv, expect, places=6)
        # a gap (a closed market) adds time but no extra return
        gap = pts[:25] + [(ts + 3600.0, p) for ts, p in pts[25:]]
        self.assertLess(O.realized_vol(gap), rv)
        self.assertIsNone(O.realized_vol(pts[:5]))


class BollingerSignalTest(unittest.TestCase):

    def test_bands_floor_sigma(self):
        mean, std, raw = BS.bands([1.0, 2.0, 3.0])
        self.assertAlmostEqual(mean, 2.0)
        self.assertAlmostEqual(std, math.sqrt(2.0 / 3.0))
        self.assertEqual(BS.bands([5.0, 5.0], min_std=0.25), (5.0, 0.25, 0.0))
        self.assertIsNone(BS.bands([]))

    def test_the_ladder_is_the_bollinger_bots(self):
        ladder = dict(long_cap=2, short_cap=2, clip=1, entry_ladder=[(0.5, 1.0), (1.0, 1.5)],
                      exit_ladder=[(0.5, 1.0), (1.0, 0.5)])
        flat = BS.ladder_orders(0.0, 30.0, 1.0, **ladder)
        keys = {d.key: (d.side, d.purpose, d.level, d.size) for d in flat}
        self.assertEqual(keys["boll-entry-L1"], ("buy", "entry", 29.0, 1))
        self.assertEqual(keys["boll-entry-S1"], ("sell", "entry", 31.0, 1))
        self.assertFalse(any(d.purpose == "exit" for d in flat))
        long1 = BS.ladder_orders(1.0, 30.0, 1.0, **ladder)
        exits = [d for d in long1 if d.purpose == "exit"]
        self.assertEqual([(d.side, d.level) for d in exits], [("sell", 31.0)])
        no_short = BS.ladder_orders(0.0, 30.0, 1.0, **{**ladder, "short_cap": 0})
        self.assertFalse(any(d.key.endswith("S1") for d in no_short))

    def test_crossed(self):
        buy = DesiredOrder("k", "buy", "entry", 1, 29.0, 1)
        sell = DesiredOrder("k", "sell", "entry", 1, 31.0, 1)
        self.assertTrue(BS.crossed(buy, 28.9) and BS.crossed(buy, 29.0))
        self.assertFalse(BS.crossed(buy, 29.1) or BS.crossed(buy, None))
        self.assertTrue(BS.crossed(sell, 31.0) and not BS.crossed(sell, 30.9))


if __name__ == "__main__":
    unittest.main(verbosity=2)
