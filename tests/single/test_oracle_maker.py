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


class OracleUpdateCountTests(unittest.TestCase):
    def test_hyperliquid_counts_a_new_oracle_price_only(self):
        o = OM.HyperliquidOracle("xyz:SP500")
        msg = lambda px, mark: {"channel": "activeAssetCtx", "data": {           # noqa: E731
            "coin": "xyz:SP500", "ctx": {"oraclePx": str(px), "markPx": str(mark)}}}
        o.take(msg(6930.0, 6929.0))
        o.take(msg(6930.0, 6929.5))                          # only the mark moved
        self.assertEqual(o.seq, 1)
        o.take(msg(6931.2, 6929.5))
        self.assertEqual(o.seq, 2)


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


    def test_takes_the_index_from_the_websocket(self):
        """index-tickers pushes set the price and count each update; other
        messages and other indexes are ignored; the socket is the REST
        host's (2026-12-16)."""
        clk = Clock()
        woke = []
        with mock.patch.object(OM, "_now", clk):
            ix = OM.OkxIndex("XAU-USD", "www.okx.com", on_quote=lambda: woke.append(1))
            self.assertEqual(ix.ws_url(), "wss://ws.okx.com:8443/ws/v5/public")
            self.assertEqual(OM.OkxIndex("XAU-USD", "eea.okx.com").ws_url(),
                             "wss://wseea.okx.com:8443/ws/v5/public")
            self.assertEqual(OM.OkxIndex("XAU-USD", "my.okx.com").ws_url(),
                             "wss://ws.okx.com:8443/ws/v5/public")
            ix.take({"event": "subscribe", "arg": {"channel": "index-tickers",
                                                    "instId": "XAU-USD"}})
            self.assertIsNone(ix.price(5)[0])
            push = lambda px, ts, inst="XAU-USD": ix.take({                # noqa: E731
                "arg": {"channel": "index-tickers", "instId": inst},
                "data": [{"instId": inst, "idxPx": px, "ts": ts}]})
            push("3697.5", "1800000000000")
            self.assertEqual((ix.price(5), ix.seq, ix.via, len(woke)), ((3697.5, ""), 1, "websocket", 1))
            push("3697.5", "1800000000100")              # a new print, the same price
            self.assertEqual((ix.seq, len(woke)), (2, 1))
            push("3700", "1800000000200", inst="XAG-USD")   # not ours
            self.assertEqual(ix.px, 3697.5)
            push("3698.1", "1800000000300")
            self.assertEqual((ix.px, ix.seq, len(woke)), (3698.1, 3, 2))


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


class BandTests(unittest.TestCase):
    def test_the_band_of_the_last_closes_floored(self):
        closes = {m * 60: x for m, x in enumerate([1.0, 3.0, 1.0, 3.0])}
        lo, mean, up, sd = OM.band_of(closes, 180, 60, 1.0, 0.0, 2)
        self.assertEqual((lo, mean, up, sd), (1.0, 2.0, 3.0, 1.0))
        self.assertEqual(OM.band_of(closes, 180, 60, 2.0, 1.5, 2)[3], 1.5)   # sigma floored
        self.assertIsNone(OM.band_of(closes, 180, 60, 1.0, 0.0, 5))           # too few
        self.assertEqual(OM.band_of(closes, 180, 2, 1.0, 0.0, 2)[1], 2.0)     # the last 2 only

    def test_one_close_a_minute_the_last_sample(self):
        b = OM.BandStats(window_min=60, mult=1.0, min_std=0.0, min_minutes=2)
        for t, x in ((0, 5.0), (30, 1.0), (61, 3.0)):
            b.add(float(t), x)
        self.assertEqual(b.closes, {0: 1.0, 60: 3.0})
        self.assertEqual(b.band(61.0)[1], 2.0)
        self.assertEqual(b.seed({0: 9.0, 120: 4.0}), 1)          # a minute it had is kept
        again = OM.BandStats(window_min=60, mult=1.0, min_std=0.0, min_minutes=2)
        self.assertEqual(again.load(b.dump(), 130.0), 3)

    def test_one_level_out_at_the_mean(self):
        """One level (1 sigma), capture 0: the old rules."""
        band = (-2.0, 0.0, 2.0, 2.0)
        bo = lambda bid, ask, pos: OM.band_orders(bid, ask, band, pos, 0.001, size=0.1,  # noqa: E731
                                                  levels=[1.0], capture=0.0, zero_rule=False)
        self.assertEqual(bo(-3.0, -1.0, 0.0), [])                                 # inside
        self.assertEqual(bo(-5.0, -2.5, 0.0), [("buy-entry-1", "buy", -2.0, 0.1, "entry")])
        self.assertEqual(bo(2.5, 3.0, 0.0), [("sell-entry-1", "sell", 2.0, 0.1, "entry")])
        self.assertEqual(bo(0.5, 1.0, 0.1), [("sell-exit-1", "sell", 0.0, 0.1, "exit")])
        self.assertEqual(bo(0.5, 1.0, -0.04), [("buy-exit-1", "buy", 0.0, 0.04, "exit")])
        self.assertEqual(OM.band_orders(-5.0, -2.5, None, 0.0, 0.001), [])     # no band yet

    def test_always_quote_rests_the_entries_at_the_band(self):
        """BB_ALWAYS_QUOTE: flat, a bid at the lower band and an ask at the
        upper with the book inside; long, the exit and the next level's bid."""
        band = (-2.0, 0.0, 2.0, 2.0)
        bo = lambda bid, ask, pos: OM.band_orders(bid, ask, band, pos, 0.001, size=0.1,  # noqa: E731
                                                  levels=[1.0, 2.0], capture=0.0,
                                                  zero_rule=False, always=True)
        self.assertEqual(bo(-0.5, 0.5, 0.0), [("buy-entry-1", "buy", -2.0, 0.1, "entry"),
                                              ("sell-entry-1", "sell", 2.0, 0.1, "entry")])
        self.assertEqual(bo(-0.5, 0.5, 0.1), [("sell-exit-1", "sell", 0.0, 0.1, "exit"),
                                              ("buy-entry-2", "buy", -4.0, 0.1, "entry")])
        self.assertEqual(OM.band_orders(-0.5, 0.5, band, 0.0, 0.001, size=0.1, levels=[1.0],
                                        capture=0.0, zero_rule=False, always=False), [])

    def test_two_levels_each_capturing_two_sigma(self):
        """Levels 1 and 2 sigma (sigma 1 bp, mean 0), capture 2: lot 1 in at
        -1, out at +1; lot 2 in at -2 (only once lot 1 is full), out at 0."""
        band = (-1.0, 0.0, 1.0, 1.0)
        bo = lambda bid, ask, pos: OM.band_orders(bid, ask, band, pos, 0.001, size=0.1,  # noqa: E731
                                                  levels=[1.0, 2.0], capture=2.0,
                                                  zero_rule=False)
        # flat, the ask under -1 but over -2: level 1 only
        self.assertEqual(bo(-1.6, -1.5, 0.0), [("buy-entry-1", "buy", -1.0, 0.1, "entry")])
        # lot 1 held: its exit at +1, and level 2 once the ask is under -2
        self.assertEqual(bo(-1.6, -1.5, 0.1), [("sell-exit-1", "sell", 1.0, 0.1, "exit")])
        self.assertEqual(bo(-2.6, -2.5, 0.1), [("sell-exit-1", "sell", 1.0, 0.1, "exit"),
                                               ("buy-entry-2", "buy", -2.0, 0.1, "entry")])
        # both held: lot 2 out at the mean, lot 1 at +1; no third entry
        self.assertEqual(bo(-3.1, -3.0, 0.2), [("sell-exit-1", "sell", 1.0, 0.1, "exit"),
                                               ("sell-exit-2", "sell", 0.0, 0.1, "exit")])
        # lot 1 part-filled: the rest of level 1 first
        got = bo(-1.6, -1.5, 0.04)
        self.assertEqual([g[0] for g in got], ["sell-exit-1", "buy-entry-1"])
        self.assertAlmostEqual(got[1][3], 0.06)
        # short: the mirror
        self.assertEqual(bo(2.5, 2.6, -0.1), [("buy-exit-1", "buy", -1.0, 0.1, "exit"),
                                              ("sell-entry-2", "sell", 2.0, 0.1, "entry")])

    def test_the_zero_filter(self):
        """Mean -3, sigma 0.5: every level is below 0, so buys only; the
        sells' levels (-2.5, -2) are below 0 too: none. Exits pass."""
        band = (-3.5, -3.0, -2.5, 0.5)
        bo = lambda bid, ask, pos: OM.band_orders(bid, ask, band, pos, 0.001, size=0.1,  # noqa: E731
                                                  levels=[1.0, 2.0], capture=2.0,
                                                  zero_rule=True)
        self.assertEqual(bo(-3.7, -3.6, 0.0), [("buy-entry-1", "buy", -3.5, 0.1, "entry")])
        self.assertEqual(bo(-1.9, -1.8, 0.0), [])                    # a sell entry: filtered
        self.assertEqual(bo(-1.9, -1.8, -0.1), [("buy-exit-1", "buy", -3.5, 0.1, "exit")])

    def test_the_band_written_into_the_history_rows(self):
        def row(m, mid):            # fair = reference 100 (no premium), mid as given
            return {"ts": m * 60 + 30.0, "v": {"fair": 100.0, "reference": 100.0,
                                                "centre_vs_venue_bps": (100.0 / mid - 1) * 1e4}}
        rows = [row(m, 100.0 + (0.01 if m % 2 else -0.01)) for m in range(4)]
        rows[0]["v"]["bb_mean_bps"] = 9.0                       # one it has: left alone
        n = OM.annotate_band(rows, window_min=60, mult=1.0, min_std=0.0, min_minutes=2)
        self.assertEqual(n, 3)
        v = rows[3]["v"]
        self.assertAlmostEqual(OM.history_spread(v), 1.0)
        self.assertAlmostEqual(v["bb_mean_bps"], 0.0, places=6)
        self.assertAlmostEqual(v["bb_upper_bps"], 1.0, places=6)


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
        t = mock.patch.object(OM.OracleMakerBot, "tick_size", 0.01)
        t.start()
        self.addCleanup(t.stop)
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
            self.assertAlmostEqual(q["sell"].price, 99.99)   # 99.98999 up to the tick

    def test_a_post_only_quote_through_the_book_goes_a_tick_inside(self):
        """The market falls under the centre: the exit sell would cross the
        bid and be refused (ten refusals stop the bot); it rests one tick
        over the bid. A buy through the ask one tick under the ask."""
        self.run_for(122)
        self.bot.pos_units = 2.0                               # long: the ask exits
        self.bot.feed.ticker = SimpleNamespace(bid=100.5, ask=100.6)    # the book above the exit
        q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["buy"].price, 100 * (1 - 3e-4))   # inside: stays
        self.bot.feed.ticker = SimpleNamespace(bid=99.0, ask=100.005)   # the sell at 100.01 is fine
        self.assertAlmostEqual({x.side: x for x in self.bot.quotes()}["sell"].price,
                               100 * (1 + 1e-4))
        self.bot.feed.ticker = SimpleNamespace(bid=100.02, ask=100.06)  # 100.01 would cross the bid
        q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["sell"].price, 100.03)
        self.bot.feed.ticker = SimpleNamespace(bid=99.90, ask=99.95)    # 99.97 would cross the ask
        self.bot.pos_units = 0.0
        q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["buy"].price, 99.94)

    def test_close_only_from_the_week_before_the_references_expiry_week(self):
        """NIYH7: 2nd Friday of March 2027 = the 12th; close-only from Monday
        1 March (UTC) until REF_SYMBOL is rolled (2026-12-17)."""
        import datetime as dt
        ts = lambda *d: dt.datetime(*d, tzinfo=dt.timezone.utc).timestamp()   # noqa: E731
        self.assertEqual(OM.contract_expiry("NIYH7", 2, dt.date(2026, 12, 17)), dt.date(2027, 3, 12))
        self.assertEqual(OM.contract_expiry("ESH7", 3, dt.date(2026, 12, 17)), dt.date(2027, 3, 19))
        self.assertIsNone(OM.contract_expiry("XAU-USD", 2))
        self.assertEqual(OM.expiry_close_only("NIYH7", 2, ts(2027, 2, 28, 23, 59)), "")
        self.assertIn("close-only since 2027-03-01", OM.expiry_close_only("NIYH7", 2, ts(2027, 3, 1)))
        self.assertTrue(OM.expiry_close_only("NIYH7", 2, ts(2027, 3, 20)))     # until rolled
        self.assertEqual(OM.expiry_close_only("NIYM7", 2, ts(2027, 3, 20)), "")
        self.assertEqual(OM.expiry_close_only("NIYH7", 0, ts(2027, 3, 5)), "")  # off

    def test_close_only_keeps_the_exits_and_drops_the_entries(self):
        self.run_for(122)
        self.bot.pos_units = 2.0                                  # long: the sell exits
        with mock.patch.object(OM, "expiry_close_only", lambda *a: "NIYH7 expires"):
            qs = self.bot.quotes()
        self.assertEqual([(q.side, q.purpose) for q in qs], [("sell", "exit")])

    def test_a_post_only_price_is_rounded_away_from_the_book(self):
        """Inside the spread, on the tick: a buy rounded down, a sell up, so
        the venue's own rounding cannot put either through the book."""
        self.bot.feed.ticker = SimpleNamespace(bid=99.90, ask=100.10)
        self.assertAlmostEqual(self.bot.post_only_px("buy", 100.0951), 100.09)
        self.assertAlmostEqual(self.bot.post_only_px("sell", 99.9049), 99.91)
        self.assertAlmostEqual(self.bot.post_only_px("buy", 100.10), 100.09)
        self.assertAlmostEqual(self.bot.post_only_px("sell", 99.90), 99.91)
        self.assertAlmostEqual(self.bot.post_only_px("buy", 99.97), 99.97)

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

    def test_bollinger_mode_buys_at_the_band_a_tick_inside(self):
        """The ask (+102 bps over the 99.98 reference) under a lower band at
        ~+120: a maker buy at the band, which is through the book, so one
        tick under the best ask. Flat: no sell (the bid is not over the upper)."""
        with mock.patch.multiple(OM, BB=True, BB_MIN_MINUTES=2, BB_WINDOW_MIN=60,
                                 BB_STD_MULT=1.0, BB_MIN_STD_BPS=0.5):
            self.run_for(70)                                  # the offset measured
            self.bot.bstats = OM.BandStats()
            m0 = int(self.clk.t // 60 * 60)
            self.bot.bstats.seed({m0 - 60 * k: 150.0 + (k % 2) for k in range(1, 30)})
            qs = self.bot.quotes()
            self.assertEqual([(q.side, q.price, q.purpose) for q in qs], [("buy", 100.99, "entry")])
            self.assertEqual(qs[0].key, "buy-entry-1")
            st = self.bot.state()
            self.assertGreater(st["bb_lower_bps"], st["ask_vs_ref_bps"])
            self.assertIsNone(st["entry_bps"])
            self.assertEqual(st["fair"], st["reference"])

    def test_bollinger_mode_exits_what_is_held_at_the_mean(self):
        """Long 0.04 (a part fill): one sell of 0.04 at the band's mean,
        inside the spread (it crosses nothing); no entry buy (the ask is inside the band)."""
        with mock.patch.multiple(OM, BB=True, BB_MIN_MINUTES=2, BB_WINDOW_MIN=60,
                                 BB_STD_MULT=1.0, BB_MIN_STD_BPS=0.5):
            self.run_for(70)
            self.bot.bstats = OM.BandStats()
            m0 = int(self.clk.t // 60 * 60)
            self.bot.bstats.seed({m0 - 60 * k: 2.0 for k in range(1, 30)})
            with mock.patch.object(self.bot, "position", return_value=0.04):
                qs = self.bot.quotes()
            self.assertEqual([(q.side, q.size, q.price, q.purpose) for q in qs],
                             [("sell", 0.04, 100.0, "exit")])

    def test_one_offset_sample_per_oracle_update(self):
        """An oracle that counts its updates: the offset takes a sample only
        when the count moves (Hyperliquid's ~3 s prints), however often the
        bot looks; each against the future's mid of that moment."""
        self.bot.oracle.seq = 1
        for _ in range(10):                                  # 10 s, one print
            self.bot.model()
            self.clk.t += 1.0
        self.assertEqual(len(self.bot.offset.samples), 1)
        for k in range(2, 6):                                # a print every 3 s
            self.bot.oracle.seq = k
            for _ in range(3):
                self.bot.model()
                self.clk.t += 1.0
        self.assertEqual(len(self.bot.offset.samples), 5)
        self.assertEqual(self.bot.state()["offset_sampling"], "each oracle update")
        del self.bot.oracle.seq                              # no count: each second
        for _ in range(3):
            self.bot.model()
            self.clk.t += 1.0
        self.assertEqual(len(self.bot.offset.samples), 8)

    def test_the_offset_pairs_each_print_with_the_future_of_lag_before(self):
        """ORACLE_LAG_S 3: the future moves 120 -> 121 at t0; an oracle print
        1 s later is paired with 120 (the future 3 s before), one 4 s
        later with 121. A stale future clears the tape: no pairing."""
        with mock.patch.object(OM, "ORACLE_LAG_S", 3.0):
            self.bot.ftape = OM.FutureTape(13.0)
            self.bot.oracle.seq = 0
            for _ in range(5):                               # the tape: 120.00
                self.bot.model()
                self.clk.t += 1.0
            self.bot.cme.mid = 121.0
            self.bot.cme.bid, self.bot.cme.ask = 120.99, 121.01
            self.bot.model()
            self.clk.t += 1.0
            self.bot.oracle.seq = 1
            self.bot.model()
            self.assertAlmostEqual(self.bot.offset.samples[-1][1], 99.98 - 120.0)
            self.clk.t += 3.0
            self.bot.oracle.seq = 2
            self.bot.model()
            self.assertAlmostEqual(self.bot.offset.samples[-1][1], 99.98 - 121.0)

    def test_the_future_tape(self):
        t = OM.FutureTape(10.0)
        self.assertIsNone(t.at(5.0))
        t.add(10.0, 1.0)
        t.add(11.0, 1.0)                                     # unchanged: no row
        t.add(12.0, 2.0)
        self.assertEqual((t.at(9.0), t.at(11.5), t.at(12.0)), (None, 1.0, 2.0))
        t.add(30.0, 3.0)                                     # older than keep_s dropped
        self.assertEqual(t.at(25.0), 2.0)
        t.clear()
        self.assertIsNone(t.at(30.0))

    def test_samples_saved_for_a_restart(self):
        self.run_for(122)
        self.bot._save(force=True)
        doc = OM.OracleMakerBot._read(OM.OFFSETS_FILE)
        r = OM.RollingMedian(300, 60)
        self.assertGreater(r.load(doc["offset"], self.clk.t), 50)
        self.assertAlmostEqual(r.value, 99.98 - 120.0)


if __name__ == "__main__":
    unittest.main()
