"""The cme_maker sample type: the live OKX USDC/EUR bot's logic (the arb
engine's bollinger_ladder_spot_bot, hedge off) priced off CME re-anchored
to the ATJ Feed. The reference is CME mid + the median of (feed mid − CME
mid), ∓ the feed's half spread; the band is the spread (venue mid −
reference) in price points; orders follow grid_model's ladder, zero rule,
exit limit and one-per-side, priced reference bid / ask + level on the safe
tick. Runs in the single suite's interpreter, on test_single_engine's
fixture project.

    .venv\\Scripts\\python.exe -m unittest discover -s atjte\\tests\\single -t atjte\\tests\\single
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

PKG = Path(ct.__file__).resolve().parent / "samples" / "strategy_types" / "cme_maker"


def _load():
    old = ct.CURRENT
    ct.CURRENT = ct.load_manifest(PKG)
    try:
        spec = importlib.util.spec_from_file_location("cme_maker_under_test",
                                                      PKG / "cme_maker.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        ct.CURRENT = old


CM = _load()
ALL_DAY = {d: None for d in CM.DAYS}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeCme:
    def __init__(self, bid=100.49, ask=100.51, age=0.2, why=""):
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


class FakeRef:
    def __init__(self, bid=100.03, ask=100.05, why=""):
        self.bid, self.ask, self.why = bid, ask, why

    def price(self, max_age_s=2.0):
        return None if self.why else (self.bid + self.ask) / 2.0

    def quote(self):
        return {"last": (self.bid + self.ask) / 2.0, "bid": self.bid, "ask": self.ask}

    def problem(self, max_age_s=2.0):
        return self.why

    def age_s(self):
        return 0.1

    def disconnect(self):
        pass


L1 = [(1.0, 1.0)]
L0 = [(1.0, 0.0)]


class LadderTests(unittest.TestCase):
    """grid_model's single-band ladder: in at ∓1σ, out at the mean."""

    def test_flat_both_entries(self):
        o = CM.ladder_long(0, mean=0.0, std=0.1, cap=10, clip=4, entry_ladder=L1,
                           exit_ladder=L0, zero_rule=False)
        self.assertEqual([(x.side, x.purpose, x.level, x.size) for x in o],
                         [("buy", "entry", -0.1, 4)])
        o = CM.ladder_short(0, mean=0.0, std=0.1, cap=10, clip=4, entry_ladder=L1,
                            exit_ladder=L0, zero_rule=False)
        self.assertEqual([(x.side, x.purpose, x.level, x.size) for x in o],
                         [("sell", "entry", 0.1, 4)])

    def test_a_long_exits_at_the_mean_and_tops_up_to_the_cap(self):
        o = CM.ladder_long(8, mean=0.0, std=0.1, cap=10, clip=4, entry_ladder=L1,
                           exit_ladder=L0, zero_rule=False)
        self.assertEqual([(x.side, x.purpose, x.level, x.size) for x in o],
                         [("sell", "exit", 0.0, 4), ("buy", "entry", -0.1, 2)])

    def test_one_per_side_the_exit_outranks_the_other_sides_entry(self):
        kw = dict(BB_ENTRY_LADDER=L1, BB_EXIT_LADDER=L0, SIZE=4.0, BB_SHORT=True,
                  BB_ZERO_RULE=False, BB_EXIT_ZERO_LIMIT=None)
        with mock.patch.multiple(CM, **kw):
            o = CM.band_orders(3, 0.0, 0.1, cap_long=10, cap_short=10)
        self.assertEqual(sorted((x.side, x.purpose, x.level) for x in o),
                         [("buy", "entry", -0.1), ("sell", "exit", 0.0)])
        with mock.patch.multiple(CM, **kw):
            o = CM.band_orders(-3, 0.0, 0.1, cap_long=10, cap_short=10)
        self.assertEqual(sorted((x.side, x.purpose, x.level) for x in o),
                         [("buy", "exit", 0.0), ("sell", "entry", 0.1)])

    def test_zero_rule_and_its_band(self):
        # a sell entry only while its level is above -zero_band
        o = CM.ladder_short(0, mean=-0.002, std=0.001, cap=10, clip=4, entry_ladder=L1,
                            exit_ladder=L0, zero_rule=True, zero_band=0.0003)
        self.assertEqual(o, [])                         # level -0.001
        o = CM.ladder_short(0, mean=-0.0012, std=0.001, cap=10, clip=4, entry_ladder=L1,
                            exit_ladder=L0, zero_rule=True, zero_band=0.0003)
        self.assertEqual([x.level for x in o], [-0.0002])
        # a buy entry only while its level is below +zero_band
        o = CM.ladder_long(0, mean=0.002, std=0.001, cap=10, clip=4, entry_ladder=L1,
                           exit_ladder=L0, zero_rule=True, zero_band=0.0003)
        self.assertEqual(o, [])                         # level +0.001
        o = CM.ladder_long(0, mean=0.002, std=0.001, cap=10, clip=4, entry_ladder=L1,
                           exit_ladder=L0, zero_rule=False)
        self.assertEqual([x.level for x in o], [0.001])

    def test_exits_held_within_the_limit_of_zero(self):
        o = [CM.DesiredOrder("a", "sell", "exit", 1, -0.003, 1),
             CM.DesiredOrder("b", "buy", "exit", 1, 0.002, 1),
             CM.DesiredOrder("c", "buy", "entry", 1, 0.005, 1)]
        out = CM.clamp_exit_levels(o, 0.001)
        self.assertEqual([x.level for x in out], [-0.001, 0.001, 0.005])

    def test_safe_tick(self):
        self.assertAlmostEqual(CM.safe_tick("buy", 0.930057, 0.00001), 0.93005)
        self.assertAlmostEqual(CM.safe_tick("sell", 0.930051, 0.00001), 0.93006)
        self.assertAlmostEqual(CM.safe_tick("buy", 0.93005, 0.00001), 0.93005)
        self.assertIsNone(CM.safe_tick("buy", -1.0, 0.01))


class SessionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(CM.parse_session("00:00-16:55, 17:05-24:00"),
                         [(0, 1015), (1025, 1440)])
        self.assertEqual(CM.parse_session("closed"), [])
        self.assertIsNone(CM.parse_session(None))
        with self.assertRaises(ValueError):
            CM.parse_session("17:05-16:00")

    def test_new_york_hours(self):
        s = {d: CM.parse_session(v) for d, v in (
            ("MON", "00:00-16:55, 17:05-24:00"), ("TUE", None), ("WED", None),
            ("THU", None), ("FRI", "00:00-16:55"), ("SAT", "closed"), ("SUN", "17:05-24:00"))}
        # 2026-12-14 (a Monday) 22:00 UTC = 17:00 in New York (UTC-5)
        import datetime as dt
        mon = dt.datetime(2026, 12, 14, 22, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertFalse(CM.session_open(mon, "America/New_York", s))       # the break
        self.assertTrue(CM.session_open(mon + 600, "America/New_York", s))  # 17:10
        self.assertFalse(CM.session_open(mon + 5 * 86400, "America/New_York", s))  # Saturday


class OffsetModelTests(unittest.TestCase):
    def test_additive_median_after_the_warm_up(self):
        m = CM.OffsetModel(window_s=300, min_s=60)
        t = 1000.0
        for i in range(60):
            self.assertTrue(m.add(t + i, 100.04, 100.50))
        self.assertIsNone(m.offset)
        self.assertFalse(m.add(t + 59.5, 100.0, 100.0))     # one a second
        m.add(t + 60, 100.10, 100.50)
        self.assertAlmostEqual(m.offset, -0.46)
        for i in range(61, 400):
            m.add(t + i, 100.10, 100.50)
        self.assertAlmostEqual(m.offset, -0.40)             # the window moved on
        self.assertLessEqual(m.span_s(), 300)

    def test_reload_for_the_same_reference_only(self):
        m = CM.OffsetModel(window_s=300, min_s=60)
        for i in range(70):
            m.add(1000.0 + i, 1.0, 1.2)
        doc = m.dump()
        n = CM.OffsetModel(window_s=300, min_s=60)
        self.assertEqual(n.load(doc, 1070.0), 70)
        self.assertAlmostEqual(n.offset, -0.2)
        self.assertEqual(CM.OffsetModel().load({**doc, "ref_symbol": "6EM7"}, 1070.0), 0)


class SpreadBandTests(unittest.TestCase):
    def test_one_minute_closes_until_a_full_window_of_seconds(self):
        b = CM.SpreadBand(period_min=2, min_std=0.0)
        t = 6000.0                                           # a minute boundary
        self.assertIsNone(b.stats(t))
        for i in range(60):
            b.add(t + i, 1.0)
        b.add(t + 60, 3.0)
        mean, std = b.stats(t + 61)                          # closes 1.0, 3.0
        self.assertEqual(b.source, "1m")
        self.assertAlmostEqual(mean, 2.0)
        self.assertAlmostEqual(std, 1.0)                     # population sigma
        for i in range(61, 125):
            b.add(t + i, 3.0)
        b.stats(t + 125)
        self.assertEqual(b.source, "1s")
        self.assertEqual(len(b.samples), 120)

    def test_sigma_floor_and_reload(self):
        b = CM.SpreadBand(period_min=1, min_std=0.5)
        for i in range(60):
            b.add(6000.0 + i, 1.0)
        self.assertEqual(b.stats(6060.0), (1.0, 0.5))
        self.assertEqual(b.std_raw, 0.0)
        c = CM.SpreadBand(period_min=1, min_std=0.5)
        self.assertEqual(c.load(b.dump(), 6060.0), 60)
        self.assertEqual(c.stats(6060.0), (1.0, 0.5))


class BackfillTests(unittest.TestCase):
    def test_venue_closes_less_the_feed_fair_value(self):
        doc = {"rows": {"EUR": [
            [60_000, 1.08, {"USDC": 1.0}],
            [120_000, 1.08, {"USDC": 1.0}],
        ]}}
        candles = [[60_000, 0, 0, 0, 1 / 1.08, 0],
                   [120_500, 0, 0, 0, 1 / 1.08 + 0.0001, 0],
                   [180_000, 0, 0, 0, 0.9, 0]]          # no fair value that minute
        out = CM.backfill_closes(doc, "EUR", "USDC", candles, 0, 1e9, inverted=True)
        self.assertEqual([t for t, _ in out], [60.0, 120.0])
        self.assertAlmostEqual(out[0][1], 0.0)
        self.assertAlmostEqual(out[1][1], 0.0001)
        self.assertEqual(len(CM.backfill_closes(doc, "EUR", "USDC", candles, 100, 1e9)), 1)

    def test_a_long_stop_refills_the_whole_window(self):
        """2026-12-17: after a 2 h stop the band's saved closes were older than
        its window; the backfill filled only the minutes before the oldest of
        them (none) and the bot warmed up for an hour. Every minute of the
        window is filled now, the bot's own closes winning."""
        now = 100 * 3600.0 + 30                              # 30 s into a minute
        band = CM.SpreadBand(period_min=60, min_std=0.0)
        band.bars.extend([[now - 7200 + 60 * i, 0.5] for i in range(30)])   # 2 h old
        band.bars.append([now // 60 * 60 - 60, 0.0002])                    # its own, fresh
        minutes = [now // 60 * 60 - 60 * k for k in range(1, 62)]
        doc = {"rows": {"EUR": [[m * 1000, 1.08, {"USDC": 1.0}] for m in minutes]}}
        candles = [[m * 1000, 0, 0, 0, 1 / 1.08 + 0.0001, 0] for m in sorted(minutes)]
        fake = SimpleNamespace(
            band=band, _feed_minutes=lambda: doc,
            venue=SimpleNamespace(exchange=SimpleNamespace(
                fetch_ohlcv=lambda *a, **k: candles)))
        with mock.patch.object(CM, "FEED_SYMBOL", "EUR/USDC"), mock.patch.object(CM, "log"):
            CM.CmeMakerBot._backfill(fake, now)
        self.assertIsNotNone(band.stats(now))
        self.assertEqual(band.source, "1m")
        own = dict((t, x) for t, x in band.bars)
        self.assertEqual(own[now // 60 * 60 - 60], 0.0002)          # the bot's own kept

    def test_gap_rows_for_the_minutes_the_bot_was_stopped(self):
        """The chart's minute history for a stop: the venue close against the
        feed's fair value, only strictly inside the gap, marked backfill."""
        doc = {"rows": {"EUR": [[m * 60_000, 1.08, {"USDC": 1.0}] for m in range(1, 6)]}}
        candles = [[m * 60_000, 0, 0, 0, 1 / 1.08 + 0.0001 * m, 0] for m in range(0, 7)]
        rows = CM.gap_rows(doc, "EUR", "USDC", candles, after=100.0, until=290.0,
                           inverted=True)
        self.assertEqual([r["ts"] for r in rows], [150.0, 210.0, 270.0])
        v = rows[0]["v"]
        self.assertAlmostEqual(v["fair"], 1 / 1.08)
        self.assertAlmostEqual(v["spread"], 0.0002)
        self.assertEqual((v["backfill"], v["inverted"], v["feed"]), (1, True, 1.08))
        # the panel's premium of that minute: spread / fair, in bps
        self.assertAlmostEqual(v["spread"] / v["fair"] * 1e4, 0.0002 * 1.08 * 1e4)


class CmeMakerTests(unittest.TestCase):
    def setUp(self):
        self._live = T.se.LIVE_TRADING
        T.se.LIVE_TRADING = True
        self.addCleanup(setattr, T.se, "LIVE_TRADING", self._live)
        for f in (T.se.STATE_FILE, T.se.BOOK_FILE, CM.OFFSETS_FILE, CM.SPREAD_FILE,
                  CM.BAND_FILE):
            f.unlink(missing_ok=True)
            self.addCleanup(f.unlink, missing_ok=True)
        self.clk = Clock()
        patches = dict(_now=self.clk, INVERTED=False, SESSIONS=ALL_DAY, SIZE=2.0,
                       MIN_ORDER_UNITS=0.5, MAX_POSITION_UNITS=10.0, ALLOCATION_PCT=None,
                       BB_ENTRY_LADDER=L1, BB_EXIT_LADDER=L0, BB_SHORT=True,
                       BB_ZERO_RULE=False, BB_EXIT_ZERO_LIMIT=None,
                       ALLOW_TAKER_ENTRY=True, ALLOW_TAKER_EXIT=True,
                       SESSION_REOPEN_BLACKOUT_S=0.0, MAX_GAP=0.01, MAX_BASIS=0.01)
        p = mock.patch.multiple(CM, **patches)
        p.start()
        self.addCleanup(p.stop)
        t = mock.patch.object(CM.CmeMakerBot, "tick_size", 0.01)
        t.start()
        self.addCleanup(t.stop)
        self.bot = CM.CmeMakerBot()
        self.bot.venue = T.FakeVenue()
        self.bot.feed = T.FakeFeed()                    # venue 99 / 101: mid 100
        self.bot.book = DayBook(day=T.se._day(), pos0=0.0, mid0=100.0)
        self.bot.cme = FakeCme()                        # mid 100.50
        self.bot.ref = FakeRef()                        # 100.03 / 100.05: mid 100.04
        self.bot.offset = CM.OffsetModel(window_s=300, min_s=60)
        self.bot.band = CM.SpreadBand(period_min=1, min_std=0.02)
        self.bot._was_live = True
        self.bot._cme_first = (self.bot.cme, (0.0, 0.0), True)
        self.bot.venue.balances_t = 4e9                  # read (the clock never passes it)     # ticking

    def run_for(self, seconds):
        for _ in range(seconds):
            self.bot.signal()
            self.clk.t += 1.0

    def test_nothing_rests_until_the_offset_and_the_band_are_measured(self):
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("measuring", self.bot.state()["problem"])
        self.run_for(61)
        self.assertIsNotNone(self.bot.offset.offset)
        self.run_for(61)
        self.assertEqual(len(self.bot.quotes()), 2)

    def test_reference_and_prices(self):
        self.run_for(125)
        s, why = self.bot.signal()
        self.assertEqual(why, "")
        self.assertAlmostEqual(s["mid"], 100.04)        # 100.50 + (100.04 - 100.50)
        self.assertAlmostEqual(s["bid"], 100.03)        # -/+ the feed's half spread
        self.assertAlmostEqual(s["ask"], 100.05)
        self.assertAlmostEqual(s["mean"], -0.04)        # venue mid 100 - 100.04
        self.assertAlmostEqual(s["std"], 0.02)          # the floor
        q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["buy"].price, 99.97)   # 100.03 + (-0.04 - 0.02)
        self.assertAlmostEqual(q["sell"].price, 100.03)  # 100.05 + (-0.04 + 0.02)
        self.assertEqual((q["buy"].size, q["sell"].size), (2.0, 2.0))
        self.assertFalse(q["buy"].post_only)            # taker allowed: at the level
        self.assertEqual((q["buy"].purpose, q["sell"].purpose), ("entry", "entry"))

    def test_a_long_exits_at_the_mean(self):
        self.run_for(125)
        self.bot.pos_units = 3.0
        q = {x.side: x for x in self.bot.quotes()}
        self.assertEqual(q["sell"].purpose, "exit")
        self.assertAlmostEqual(q["sell"].price, 100.01)  # 100.05 - 0.04
        self.assertEqual(q["sell"].size, 2.0)

    def test_post_only_is_kept_inside_the_book(self):
        self.bot.feed.ticker = SimpleNamespace(bid=99.95, ask=99.96)
        self.run_for(125)
        with mock.patch.object(CM, "ALLOW_TAKER_ENTRY", False):
            self.bot.feed.ticker = SimpleNamespace(bid=99.90, ask=99.92)
            q = {x.side: x for x in self.bot.quotes()}
        self.assertTrue(q["buy"].post_only)
        self.assertLess(q["buy"].price, 99.92)

    def test_stale_cme_feed_or_session_pull_everything(self):
        self.run_for(125)
        self.assertEqual(len(self.bot.quotes()), 2)
        self.bot.cme.age = 999
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("unchanged", self.bot.state()["problem"])
        self.bot.cme.age = 0.1
        self.bot.ref.why = "the feed's EUR/USDC quote is 9.0 s old"
        self.assertEqual(self.bot.quotes(), [])
        self.bot.ref.why = ""
        with mock.patch.object(CM, "SESSIONS", {d: [] for d in CM.DAYS}):
            self.assertEqual(self.bot.quotes(), [])
            self.assertIn("outside the trading sessions", self.bot.state()["problem"])

    def test_a_start_is_no_reopen(self):
        self.bot._was_live = None
        with mock.patch.object(CM, "SESSION_REOPEN_BLACKOUT_S", 120.0):
            self.run_for(125)
            self.assertEqual(len(self.bot.quotes()), 2)

    def test_a_reopen_blackout(self):
        self.run_for(125)
        with mock.patch.object(CM, "SESSION_REOPEN_BLACKOUT_S", 120.0):
            self.bot.cme.age = 999
            self.bot.quotes()
            self.bot.cme.age = 0.1
            self.assertEqual(self.bot.quotes(), [])
            self.assertIn("blackout", self.bot.state()["problem"])
            self.run_for(121)
            self.assertEqual(len(self.bot.quotes()), 2)

    # ── the ATJ Feed backup ──────────────────────────────────────────────────
    def backup(self, size=1.0, min_std=0.05):
        p = mock.patch.multiple(CM, FEED_BACKUP=True, BACKUP_SIZE=size, BACKUP_MIN_STD=min_std)
        p.start()
        self.addCleanup(p.stop)

    def test_backup_quotes_off_the_feed_while_cme_is_stale(self):
        self.backup()
        self.run_for(125)
        self.bot.cme.age = 999
        self.bot.ref.bid, self.bot.ref.ask = 100.13, 100.15     # the feed moves: mid 100.14
        s, why = self.bot.signal()
        self.assertEqual(why, "")
        self.assertEqual(s["mode"], "feed")
        self.assertIn("unchanged", s["backup_reason"])
        self.assertAlmostEqual(s["mid"], 100.14)                # the feed's own mid
        self.assertAlmostEqual(s["std"], 0.05)                  # the backup's floor
        q = {x.side: x for x in self.bot.quotes()}
        self.assertEqual((q["buy"].size, q["sell"].size), (1.0, 1.0))   # its clip
        st = self.bot.state()
        self.assertEqual((st["source"], st["problem"]), ("feed", ""))
        self.assertAlmostEqual(st["bb_std"], 0.05)
        # CME back (no blackout set): CME again, the normal clip
        self.bot.cme.age = 0.1
        s, _ = self.bot.signal()
        self.assertEqual(s["mode"], "cme")
        self.assertEqual({x.size for x in self.bot.quotes()}, {2.0})

    def test_backup_trades_outside_the_sessions_and_keeps_the_band(self):
        self.backup()
        self.run_for(125)
        with mock.patch.object(CM, "SESSIONS", {d: [] for d in CM.DAYS}):
            t = self.clk.t
            self.run_for(10)
            self.assertGreaterEqual(self.bot.band.samples[-1][0], t + 9)   # still sampled
            self.assertEqual(len(self.bot.quotes()), 2)
            self.assertIn("outside the trading sessions", self.bot.signal()[0]["backup_reason"])

    def test_backup_through_the_reopen_blackout(self):
        self.backup()
        self.run_for(125)
        with mock.patch.object(CM, "SESSION_REOPEN_BLACKOUT_S", 120.0):
            self.bot.cme.age = 999
            self.bot.quotes()
            self.bot.cme.age = 0.1                               # CME reopens
            self.assertEqual(self.bot.signal()[0]["mode"], "feed")
            self.assertEqual(len(self.bot.quotes()), 2)
            self.run_for(121)
            self.assertEqual(self.bot.signal()[0]["mode"], "cme")

    def test_backup_only_while_the_sessions_are_closed(self):
        """FEED_BACKUP_ONLY_CLOSED: the break and the weekend on the feed;
        CME stale or the reopen blackout inside a session rest nothing."""
        self.backup()
        self.run_for(125)
        with mock.patch.object(CM, "FEED_BACKUP_ONLY_CLOSED", True):
            self.bot.cme.age = 999                               # stale, session open
            s, why = self.bot.signal()
            self.assertIsNone(s)
            self.assertIn("unchanged", why)
            self.assertEqual(self.bot.quotes(), [])
            with mock.patch.object(CM, "SESSIONS", {d: [] for d in CM.DAYS}):
                self.assertEqual(self.bot.signal()[0]["mode"], "feed")   # closed: the feed
                self.assertEqual(len(self.bot.quotes()), 2)
            with mock.patch.object(CM, "SESSION_REOPEN_BLACKOUT_S", 120.0):
                self.bot.quotes()
                self.bot.cme.age = 0.1                           # CME reopens: blackout
                s, why = self.bot.signal()
                self.assertIsNone(s)
                self.assertIn("reopen blackout", why)
                self.assertEqual(self.bot.quotes(), [])

    def test_cme_counts_only_once_it_ticks_after_a_connect(self):
        self.bot._cme_first = None
        self.bot.cme = FakeCme()                        # its last quote, handed over at once
        s, why = self.bot._cme()
        self.assertIsNone(s)
        self.assertIn("not ticking since the connect", why)
        self.bot.cme.bid = 100.48                       # it moves: live
        self.assertIsNotNone(self.bot._cme()[0])
        self.bot.cme.bid = 100.49
        self.assertIsNotNone(self.bot._cme()[0])        # and stays live

    def test_backup_needs_the_feed(self):
        self.backup()
        self.run_for(125)
        self.bot.cme.age = 999
        self.bot.ref.why = "the feed's EUR/USDC quote is 9.0 s old"
        self.assertEqual(self.bot.quotes(), [])
        self.assertIn("9.0 s old", self.bot.state()["problem"])

    def test_caps_from_the_days_split_and_free_funds(self):
        self.run_for(125)
        v = self.bot.venue
        v.base_inventory, v.balance_value = 3.0, 7.0
        with mock.patch.object(CM, "ALLOCATION_PCT", 100.0):
            self.assertEqual(self.bot.caps(), (4.0, 3.0))
            self.assertEqual(self.bot.position_caps(), (4.0, 3.0))
            v.quote_balance, v.base_balance = 99.97 * 1.05 * 1.5, 0.4
            q = {x.side: x for x in self.bot.quotes()}
        self.assertAlmostEqual(q["buy"].size, 1.5)       # quote held / (price x 1.05)
        self.assertNotIn("sell", q)                      # 0.4 held: under the min order

    def test_funds_not_counted_twice_between_balance_reads(self):
        """The total read, less fills since the read and the OTHER resting
        orders of the side: an order placed after the read, or a fill since
        it, does not make room (OKX refused buys for EUR, 2026-12-16)."""
        from atjte.engines.single.logic import Live
        self.run_for(125)
        v = self.bot.venue
        v.balances_t = self.clk.t
        v.quote_balance, v.base_balance = 1000.0, 5.0
        with mock.patch.object(CM, "SPOT_FUNDS_SAFETY", 1.0):
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b1"), 10.0)
            # another buy rests (placed after the read): its quote is locked
            self.bot.live = {"b2": Live("b2", "buy", 100.0, 4.0, "o2")}
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b1"), 6.0)
            # the order being re-sized itself is not taken off
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b2"), 10.0)
            # b2 fills after the read: its quote is spent, not free again
            self.bot.live = {}
            self.clk.t += 1.0
            self.bot.on_fill("buy", 4.0, 100.0, "b2")
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b1"), 6.0)
            # a sell fill takes base off the same way
            self.bot.on_fill("sell", 2.0, 101.0, "s1")
            self.assertAlmostEqual(self.bot._free("sell", 101.0, "s2"), 3.0)
            # the next read covers the fills: they drop out
            self.clk.t += 10.0
            v.balances_t, v.quote_balance = self.clk.t, 600.0
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b1"), 6.0)
            v.quote_balance = None                       # never read: not known
            self.assertIsNone(self.bot._free("buy", 100.0, "b1"))

    def test_base_locked_by_something_else_is_not_sold(self):
        """Coin the account locks for something else (another market's margin)
        is left out: the read's total less its free less this bot's own resting
        orders. A whole-balance sell was refused every 3 s for 12 USDC of the
        leftover XAU X-Perp's margin (2026-12-18)."""
        from atjte.engines.single.logic import Live
        self.run_for(125)
        v = self.bot.venue
        v.balances_t = self.clk.t
        v.base_balance, v.free_base = 49001.46, 48989.29          # 12.17 held elsewhere
        v.quote_balance, v.free_quote = 325983.75, 279182.51      # one 50k buy of ours rests
        self.bot.live = {"b1": Live("b1", "buy", 0.93588, 49998.65, "o1")}
        with mock.patch.object(CM, "KEEP_FREE_BASE_UNITS", 0.0), \
                mock.patch.object(CM, "SPOT_FUNDS_SAFETY", 1.0):
            self.assertAlmostEqual(self.bot._free("sell", 0.936, "s1"), 48989.29, places=2)
            # the buy side: our own resting buy is not "elsewhere" (it is re-sized itself)
            self.assertAlmostEqual(self.bot._free("buy", 0.93588, "b1"),
                                   (325983.75 - (325983.75 - 279182.51 - 49998.65 * 0.93588))
                                   / 0.93588, places=2)
            # nothing locked elsewhere: the whole balance
            v.free_base = 49001.46
            self.assertAlmostEqual(self.bot._free("sell", 0.936, "s1"), 49001.46, places=2)
            # a sell of ours resting at the read is ours, not elsewhere
            v.free_base = 39001.46
            self.bot.live = {"s9": Live("s9", "sell", 0.937, 10000.0, "o9")}
            self.assertAlmostEqual(self.bot._free("sell", 0.936, "s9"), 49001.46, places=2)
            self.assertAlmostEqual(self.bot._free("sell", 0.936, "s1"), 39001.46, places=2)

    def test_sells_leave_the_kept_base_free(self):
        """KEEP_FREE_BASE_UNITS: no sell dips into it; buys are untouched
        (1000 USDC kept for the XAU X-Perp's margin, 2026-12-16)."""
        self.run_for(125)
        v = self.bot.venue
        v.balances_t = self.clk.t
        v.quote_balance, v.base_balance = 1000.0, 5.0
        with mock.patch.multiple(CM, SPOT_FUNDS_SAFETY=1.0, KEEP_FREE_BASE_UNITS=2.0):
            self.assertAlmostEqual(self.bot._free("sell", 101.0, "s1"), 3.0)
            self.assertAlmostEqual(self.bot._free("buy", 100.0, "b1"), 10.0)
            v.base_balance = 1.5                         # under the kept amount: nothing
            self.assertAlmostEqual(self.bot._free("sell", 101.0, "s1"), 0.0)

    def test_no_quotes_without_fresh_balances(self):
        self.run_for(125)
        v = self.bot.venue
        v.base_inventory, v.balance_value = 3.0, 7.0
        with mock.patch.object(CM, "ALLOCATION_PCT", 100.0):
            v.balances_t = None                              # never read: no fallback
            self.assertEqual(self.bot.caps(), (None, None))
            self.assertEqual(self.bot.quotes(), [])
            v.balances_t = self.clk.t - 10
            self.assertEqual(self.bot.caps(), (4.0, 3.0))
            self.assertTrue(self.bot.quotes())
            v.balances_t = self.clk.t - 61                   # four reads missed
            self.assertEqual(self.bot.quotes(), [])
            self.assertIn("61 s ago", self.bot.balances_problem())
            v.balances_t, v.balance_value = self.clk.t, None  # the split not taken
            self.assertEqual(self.bot.caps(), (None, None))
        v.balances_t = None                                  # a fixed cap needs them too
        self.assertEqual(self.bot.quotes(), [])

    def test_spread_and_offset_saved_for_a_restart(self):
        self.run_for(125)
        self.bot._save(force=True)
        b = CM.SpreadBand(period_min=1, min_std=0.02)
        self.assertGreater(b.load(CM.CmeMakerBot._read(CM.SPREAD_FILE), self.clk.t), 50)
        o = CM.OffsetModel(window_s=300, min_s=60)
        o.load(CM.CmeMakerBot._read(CM.OFFSETS_FILE), self.clk.t)
        self.assertAlmostEqual(o.offset, -0.46)
        self.assertTrue(CM.BAND_FILE.is_file())          # the panel's bps samples

    def test_state(self):
        self.run_for(125)
        st = self.bot.state()
        self.assertAlmostEqual(st["fair"], 100.04)
        self.assertAlmostEqual(st["bb_lower"], -0.06)
        self.assertAlmostEqual(st["bb_upper_bps"], -0.02 / 100.04 * 1e4)
        self.assertEqual(st["problem"], "")
        self.assertEqual(st["bb_source"], "1s")


if __name__ == "__main__":
    unittest.main()
