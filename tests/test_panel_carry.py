"""The POSITIONS table's two rates (2026-12-18): the Hyperliquid perp's
current funding rate and the reference future's annual implied rate over
the index, its cost of carry."""
from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timezone

from atjte.panel import bars, data, hl_ctx

from tests.test_panel import PanelBase


class ExpiryTests(unittest.TestCase):
    def test_equity_index_futures_settle_the_third_friday_at_the_open(self):
        today = date(2026, 12, 18)
        want = datetime(2027, 3, 19, 13, 30, tzinfo=timezone.utc)   # 09:30 New York, EDT
        for sym in ("ESH7", "MESH7", "MESH27", "MES202703", "mesh7"):
            self.assertEqual(bars.future_expiry(sym, today), want, sym)
        self.assertEqual(bars.future_expiry("ESZ6", today),
                         datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc))   # EST
        for sym in ("6EH7", "XYZ-SP500/USDC:USDC", "", None):
            self.assertIsNone(bars.future_expiry(sym, today), sym)

    def test_gold_ends_the_third_last_business_day(self):
        today = date(2026, 12, 18)
        # 1OZ: of the month BEFORE the contract month (Jan 27 2027, a Wednesday)
        want = datetime(2027, 1, 27, 18, 30, tzinfo=timezone.utc)    # 13:30 New York, EST
        for sym in ("1OZG7", "1OZ202702", "1ozg7"):
            self.assertEqual(bars.future_expiry(sym, today), want, sym)
        # April: the third-last business day of March (Mar 29 2027, EDT)
        self.assertEqual(bars.future_expiry("1OZJ7", today),
                         datetime(2027, 3, 29, 17, 30, tzinfo=timezone.utc))
        # GC / MGC: of the contract month itself; Feb 2027 ends on a Sunday
        self.assertEqual(bars.future_expiry("GCZ6", today),
                         datetime(2026, 12, 29, 18, 30, tzinfo=timezone.utc))
        self.assertEqual(bars.future_expiry("MGCG7", today),
                         datetime(2027, 2, 24, 18, 30, tzinfo=timezone.utc))

    def test_implied_rate(self):
        exp = datetime(2027, 3, 19, 13, 30, tzinfo=timezone.utc)
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp()
        r = bars.implied_rate(7252.625, 7186.2, exp, now)
        days = (exp.timestamp() - now) / 86400.0
        self.assertAlmostEqual(r["days"], days)
        self.assertAlmostEqual(r["rate"], (7252.625 / 7186.2 - 1) * 365 / days)
        self.assertAlmostEqual(r["rate"], 0.0370, places=4)                   # 3.70 % a year
        self.assertAlmostEqual(r["basis"], 66.425)
        self.assertIsNone(bars.implied_rate(7252.6, 7186.2, exp, exp.timestamp() - 3600))
        self.assertIsNone(bars.implied_rate(7252.6, None, exp, now))
        self.assertIsNone(bars.implied_rate(7252.6, 7186.2, None, now))


class HlCtxTests(unittest.TestCase):
    def setUp(self):
        hl_ctx.reset()
        self._fetch = hl_ctx.fetch
        self.asked = []

        def fake(dex):
            self.asked.append(dex)
            return {"xyz:SP500": {"funding": 0.00000625, "oracle": 7184.3}}
        hl_ctx.fetch = fake

    def tearDown(self):
        hl_ctx.fetch = self._fetch
        hl_ctx.reset()

    def test_coin_names(self):
        self.assertEqual(hl_ctx.coin_of("XYZ-SP500/USDC:USDC"), ("xyz", "xyz:SP500"))
        self.assertEqual(hl_ctx.coin_of("BTC/USDC:USDC"), ("", "BTC"))

    def test_read_in_the_background_then_served_until_too_old(self):
        hl_ctx._read("xyz")
        t = hl_ctx._cache["xyz"]["t"]
        hl_ctx._asked["xyz"] = t                       # the read just made
        g = hl_ctx.get("XYZ-SP500/USDC:USDC", now=t + 1)
        self.assertAlmostEqual(g["funding_h"], 0.00000625)
        self.assertAlmostEqual(g["funding_yr"], 0.00000625 * 8760)     # 5.48 % a year
        self.assertEqual(g["oracle"], 7184.3)
        self.assertIsNone(hl_ctx.get("XYZ-NOPE/USDC:USDC", now=t + 1))
        self.assertIsNone(hl_ctx.get("XYZ-SP500/USDC:USDC", now=t + hl_ctx.MAX_AGE_S + 1))

    def test_a_failed_read_keeps_the_last(self):
        hl_ctx._read("xyz")
        hl_ctx.fetch = lambda dex: (_ for _ in ()).throw(OSError("down"))
        hl_ctx._read("xyz")
        self.assertIn("xyz:SP500", hl_ctx._cache["xyz"]["coins"])


class PositionRatesTests(PanelBase):
    def setUp(self):
        super().setUp()
        dest = self.imported()
        self.s = data.strategies(self.ws)[f"{dest.parent.parent.name}/{dest.name}"]
        # a HIP-3 perp: the panel reads its funding and oracle from Hyperliquid
        self.s = self.s.__class__(**{**self.s.__dict__, "symbol": "XYZ-SP500/USDC:USDC"})

    def heartbeat(self, custom):
        (self.s.dir / data.STATE_NAME).write_text(json.dumps({
            "pos_units": 0.01, "venue": {"symbol": self.s.symbol, "bid": 7183.6, "ask": 7183.7},
            "custom": custom}), encoding="utf-8")

    def test_funding_and_implied_rate_on_the_perps_row(self):
        hl_ctx._cache["xyz"] = {"t": __import__("time").time(),
                                "coins": {"xyz:SP500": {"funding": 0.00000625, "oracle": 7184.3}}}
        hl_ctx._asked["xyz"] = hl_ctx._cache["xyz"]["t"]
        self.heartbeat({"future_symbol": "ESH7", "future_mid": 7252.625, "oracle": 7186.2})
        row = bars.positions(self.s)["rows"][0]
        self.assertAlmostEqual(row["funding_rate"]["yr"], 0.05475)
        c = row["implied"]
        self.assertEqual((c["symbol"], c["expiry"]), ("ESH7", "2027-03-19"))
        self.assertEqual(c["spot"], 7184.3)            # Hyperliquid's oracle before the bot's
        self.assertAlmostEqual(c["basis"], 68.325)
        self.assertGreater(c["rate"], 0.03)

    def test_nothing_known_nothing_shown(self):
        self.heartbeat({"oracle": 7186.2})                  # no future, Hyperliquid offline
        row = bars.positions(self.s)["rows"][0]
        self.assertIsNone(row["funding_rate"])
        self.assertIsNone(row["implied"])
        self.heartbeat({"future_symbol": "ESH7", "future_mid": 7252.625, "oracle": 7186.2})
        row = bars.positions(self.s)["rows"][0]
        self.assertEqual(row["implied"]["spot"], 7186.2)    # the bot's own oracle
        self.assertIsNone(row["funding_rate"])


if __name__ == "__main__":
    unittest.main()
