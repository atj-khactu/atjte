"""The oracle_maker sample type: a bid and an ask on an OKX X-Perp around a
reference = a CME future's mid + the median of (the OKX index − it),
centred on the perp's median premium over that reference, skewed against
the position; the index alone while the future is closed. Runs on
test_single_engine's fixture project (venue 99 / 101: mid 100).
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_single_engine as T  # noqa: E402  (binds the fixture project first)

from atjte import custom_types as ct  # noqa: E402
from atjte.engines.single.logic import DayBook  # noqa: E402

PKG = Path(ct.__file__).resolve().parent / "samples" / "strategy_types" / "oracle_maker"


def _load():
    old = ct.CURRENT
    ct.CURRENT = ct.load_manifest(PKG)
    try:
        spec = importlib.util.spec_from_file_location("oracle_maker_under_test",
                                                      PKG / "oracle_maker.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        ct.CURRENT = old


OM = _load()


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeFuture:
    """The future, 20 above the index (its carry)."""
    def __init__(self, bid=119.9, ask=120.1, age=0.2, why=""):
        self.bid, self.ask, self.age, self.why = bid, ask, age, why

    def get_ticker(self):
        return SimpleNamespace(bid=self.bid, ask=self.ask)

    @property
    def ticker_age_s(self):
        return self.age

    @property
    def public_reason(self):
        return self.why

    def disconnect(self):
        pass


class FakeIndex:
    def __init__(self, px=99.98):
        self.px, self.why = px, ""

    def price(self, max_age_s):
        return (None, self.why) if self.why else (self.px, "")

    def age_s(self):
        return 0.3

    def disconnect(self):
        pass


class RollingMedianTests(unittest.TestCase):
    def test_median_after_the_warm_up_and_reload(self):
        r = OM.RollingMedian(window_s=300, min_s=60)
        for i in range(61):
            r.add(1000.0 + i, float(i % 3))
            if i < 60:
                self.assertIsNone(r.value)
        self.assertEqual(r.value, 1.0)
        again = OM.RollingMedian(window_s=300, min_s=60)
        self.assertEqual(again.load(r.dump(), 1061.0), 61)
        self.assertEqual(again.value, 1.0)
        self.assertEqual(OM.RollingMedian(300, 60).load(r.dump(), 9999.0), 0)   # stale


class OkxIndexTests(unittest.TestCase):
    def test_reads_the_index_and_says_when_stale(self):
        clk = Clock()
        body = b'{"code":"0","data":[{"instId":"XAU-USD","idxPx":"3697.5","ts":"1800000000000"}]}'
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body
        resp.__enter__.return_value = SimpleNamespace(read=lambda *a: body)
        with mock.patch.object(OM, "_now", clk), \
                mock.patch.object(OM.urllib.request, "urlopen", return_value=resp) as u:
            ix = OM.OkxIndex("XAU-USD", "my.okx.com")
            self.assertIsNone(ix.price(5)[0])
            ix.read_once()
            self.assertIn("my.okx.com/api/v5/market/index-tickers?instId=XAU-USD",
                          u.call_args[0][0].full_url)
            self.assertEqual(ix.price(5), (3697.5, ""))
            clk.t += 6
            px, why = ix.price(5)
            self.assertIsNone(px)
            self.assertIn("stale", why)


class HyperliquidOracleTests(unittest.TestCase):
    def test_takes_the_oracle_of_its_coin_from_the_websocket(self):
        clk = Clock()
        woke = []
        with mock.patch.object(OM, "_now", clk):
            ora = OM.HyperliquidOracle("xyz:SP500", on_quote=lambda: woke.append(1))
            self.assertEqual(ora.name, "the Hyperliquid xyz:SP500 oracle")
            px, why = ora.price(10)
            self.assertIsNone(px)
            self.assertIn("no xyz:SP500 oracle yet", why)
            ctx = {"oraclePx": "6930.7", "markPx": "6928.5", "midPx": "6928.45"}
            ora.take({"channel": "subscriptionResponse", "data": {}})
            ora.take({"channel": "activeAssetCtx", "data": {"coin": "BTC", "ctx": ctx}})
            self.assertIsNone(ora.px)                    # another coin's
            ora.take({"channel": "activeAssetCtx", "data": {"coin": "xyz:SP500", "ctx": ctx}})
            self.assertEqual(ora.price(10), (6930.7, ""))
            self.assertEqual((ora.mark, len(woke)), (6928.5, 1))
            ora.take({"channel": "activeAssetCtx", "data": {"coin": "xyz:SP500", "ctx": ctx}})
            self.assertEqual(len(woke), 1)               # unchanged: no wake
            ora.take({"channel": "activeAssetCtx",
                      "data": {"coin": "xyz:SP500", "ctx": {"oraclePx": "0"}}})
            self.assertEqual(ora.px, 6930.7)             # a bad price is ignored
            clk.t += 11
            px, why = ora.price(10)
            self.assertIsNone(px)
            self.assertIn("stale", why)


class GapRowsTests(unittest.TestCase):
    def test_the_missed_minutes_from_the_perp_and_the_future(self):
        """The perp's close as the mid; the reference as the bot builds it
        (future + the offset now), centred on the premium now; a minute the
        future did not trade is left out; only strictly inside the gap."""
        candles = [[m * 60_000, 0, 0, 0, 6929.0 + m, 0] for m in range(0, 6)]
        fut = [[m * 60_000, 0, 0, 0, 6990.0 + m, 0] for m in (1, 2, 4, 5)]    # 3: its break
        rows = OM.gap_rows(candles, fut, offset=-61.0, premium=-0.0003, after=60.0,
                           until=290.0)
        self.assertEqual([r["ts"] for r in rows], [90.0, 150.0, 270.0])
        v = rows[0]["v"]
        self.assertAlmostEqual(v["reference"], 6991.0 - 61.0)
        self.assertEqual(v["oracle"], v["reference"])
        self.assertAlmostEqual(v["fair"], 6930.0 * (1 - 0.0003))
        self.assertAlmostEqual(v["centre_vs_venue_bps"], (v["fair"] / 6930.0 - 1) * 1e4)
        self.assertEqual(v["backfill"], 1)

    def test_the_holes_in_the_history(self):
        self.assertEqual(OM.history_holes([], 0.0, 1000.0), [(0.0, 1000.0)])  # never ran
        ts = [500.0, 560.0, 620.0, 900.0]            # a stop from 620 to 900
        self.assertEqual(OM.history_holes(ts, 0.0, 950.0), [(0.0, 500.0), (620.0, 900.0)])
        self.assertEqual(OM.history_holes([0.0, 60.0, 120.0], 0.0, 150.0), [])


class OracleMakerTests(unittest.TestCase):
    def setUp(self):
        self._live = T.se.LIVE_TRADING
        T.se.LIVE_TRADING = True
        self.addCleanup(setattr, T.se, "LIVE_TRADING", self._live)
        for f in (T.se.STATE_FILE, T.se.BOOK_FILE, OM.OFFSETS_FILE):
            f.unlink(missing_ok=True)
            self.addCleanup(f.unlink, missing_ok=True)
        self.clk = Clock()
        p = mock.patch.multiple(OM, _now=self.clk, SIZE=1.0, FLAT=0.01, ENTRY=3e-4, EXIT=1e-4,
                                SKEW=0.0, MAX_BASIS=0.01, MAX_GAP=0.01, POST_ONLY=True,
                                ORACLE_BACKUP=False, CENTER_ON_PREMIUM=True)
        p.start()
        self.addCleanup(p.stop)
        self.bot = OM.OracleMakerBot()
        self.bot.venue = T.FakeVenue()
        self.bot.feed = T.FakeFeed()                     # venue 99 / 101: mid 100
        self.bot.book = DayBook(day=T.se._day(), pos0=0.0, mid0=100.0)
        self.bot.cme = FakeFuture()                      # mid 120.00
        self.bot.oracle = FakeIndex()                    # 99.98
        self.bot.offset = OM.RollingMedian(300, 60)
        self.bot.premium = OM.RollingMedian(300, 60)
        self.bot._cme_first = (self.bot.cme, (0.0, 0.0), True)     # ticking

    def run_for(self, seconds):
        for _ in range(seconds):
            self.bot.centre()
            self.clk.t += 1.0

    def test_the_index_alone_until_the_offset_is_measured_only_with_the_backup(self):
        self.assertIn("measuring", self.bot.centre()[1])        # off: nothing rests
        self.assertEqual(self.bot.quotes(), [])
        with mock.patch.multiple(OM, CENTER_ON_PREMIUM=False, ORACLE_BACKUP=True):
            c, why = self.bot.centre()
        self.assertEqual(why, "")
        self.assertEqual(c["source"], "oracle")
        self.assertIn("measuring", c["backup_reason"])
        self.assertAlmostEqual(c["ref"], 99.98)
        with mock.patch.object(OM, "ORACLE_BACKUP", False):
            self.assertIsNone(self.bot.centre()[0])

    def test_the_future_moves_the_reference_on_the_index_level(self):
        self.run_for(122)
        c, _ = self.bot.centre()
        self.assertEqual(c["source"], "future")
        self.assertAlmostEqual(c["ref"], 99.98)               # 120 + (99.98 - 120)
        self.bot.cme.bid, self.bot.cme.ask = 120.4, 120.6     # the future +0.5
        self.assertAlmostEqual(self.bot.centre()[0]["ref"], 100.48)

    def test_centred_on_the_perps_premium_and_quoted_around_it(self):
        self.run_for(122)
        c, _ = self.bot.centre()
        self.assertAlmostEqual(c["premium"], 100 / 99.98 - 1)  # the perp 2 bps over
        self.assertAlmostEqual(c["centre"], 100.0)
        q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["buy"].price, 100 * (1 - 3e-4))    # flat: both entries
        self.assertAlmostEqual(q["sell"].price, 100 * (1 + 3e-4))
        self.assertTrue(q["buy"].post_only)
        self.bot.pos_units = 2.0                               # long: the ask exits
        q = {x.side: x for x in self.bot.quotes()}
        self.assertEqual((q["sell"].purpose, q["buy"].purpose), ("exit", "entry"))
        self.assertAlmostEqual(q["sell"].price, 100 * (1 + 1e-4))
        with mock.patch.object(OM, "SKEW", 1e-4):              # 1 bp a unit against it
            q = {x.side: x for x in self.bot.quotes()}
            self.assertAlmostEqual(q["sell"].price, 100 * (1 - 2e-4) * (1 + 1e-4))

    def test_nothing_rests_while_the_future_is_closed(self):
        self.run_for(122)
        self.bot.cme.age = 999
        self.bot.oracle.px = 100.08
        c, why = self.bot.centre()
        self.assertIsNone(c)
        self.assertIn("unchanged", why)
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("unchanged", self.bot.state()["problem"])

    def test_the_index_alone_while_the_future_is_closed_with_the_backup(self):
        self.run_for(122)
        self.bot.cme.age = 999
        self.bot.oracle.px = 100.08
        with mock.patch.object(OM, "ORACLE_BACKUP", True):
            c, _ = self.bot.centre()
            st = self.bot.state()
        self.assertEqual(c["source"], "oracle")
        self.assertIn("unchanged", c["backup_reason"])
        self.assertAlmostEqual(c["ref"], 100.08)
        self.assertEqual((st["source"], st["problem"]), ("oracle", ""))

    def test_a_reconnected_future_counts_once_it_ticks(self):
        self.run_for(122)
        self.bot._cme_first = None
        self.assertIn("not ticking", self.bot._future()[1])
        self.assertEqual(self.bot.quotes(), [])
        self.bot.cme.bid = 119.8
        self.assertIsNotNone(self.bot._future()[0])

    def test_nothing_rests_on_a_stale_index_or_a_wild_gap(self):
        self.run_for(122)
        self.bot.oracle.why = "the XAU-USD index is stale (> 5 s)"
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("stale", self.bot.state()["problem"])
        self.bot.oracle.why = ""
        self.bot.cme.bid, self.bot.cme.ask = 129.9, 130.1     # the future 8 % off
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("from the oracle", self.bot.centre()[1])

    def test_the_future_inverted_and_scaled_into_the_oracles_units(self):
        self.assertEqual(OM.future_price(120.0), 120.0)
        with mock.patch.multiple(OM, REF_INVERT=True, REF_SCALE=100.0):
            self.assertAlmostEqual(OM.future_price(0.0067), 100.0 / 0.0067)
        self.bot.cme.bid, self.bot.cme.ask = 0.00999, 0.01001        # 1 / 0.01 = 100
        with mock.patch.object(OM, "REF_INVERT", True):
            self.assertAlmostEqual(self.bot._future()[0], 100.0)

    def test_the_atj_feed_as_the_oracle(self):
        ref = mock.MagicMock()
        ref.price.return_value, ref.age_s.return_value = 99.98, 0.4
        with mock.patch("atjte.gateways.atjfeed.client.FeedReference", return_value=ref):
            o = OM.FeedOracle("BTC/USD", 5680, "t")
        self.assertEqual(o.price(5), (99.98, ""))
        ref.price.return_value, ref.problem.return_value = None, "the feed is down"
        self.assertEqual(o.price(5), (None, "the feed is down"))
        self.bot.oracle = OM.FeedOracle.__new__(OM.FeedOracle)
        self.bot.oracle.ref, self.bot.oracle.name = mock.MagicMock(), "feed"
        self.bot.oracle.ref.price.return_value = 99.98
        self.run_for(122)
        self.assertEqual(self.bot.centre()[0]["source"], "future")

    def test_samples_saved_for_a_restart(self):
        self.run_for(122)
        self.bot._save(force=True)
        doc = OM.OracleMakerBot._read(OM.OFFSETS_FILE)
        r = OM.RollingMedian(300, 60)
        self.assertGreater(r.load(doc["offset"], self.clk.t), 50)
        self.assertAlmostEqual(r.value, 99.98 - 120.0)


if __name__ == "__main__":
    unittest.main()
