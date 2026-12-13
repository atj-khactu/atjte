"""The feed_maker sample type (the ATJ Feed's fair value): its quotes rest
ENTRY_BPS / EXIT_BPS either side of the feed's price, and nothing rests while
the feed is down, stale or too far from the venue's mid. Runs in the
single suite's interpreter, on test_single_engine's fixture project.

    .venv\\Scripts\\python.exe -m unittest discover -s atjte\\tests\\single -t atjte\\tests\\single
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_single_engine as T  # noqa: E402  (binds the fixture project first)

from atjte import custom_types as ct  # noqa: E402
from atjte.engines.single.logic import DayBook  # noqa: E402

PKG = Path(ct.__file__).resolve().parent / "samples" / "strategy_types" / "feed_maker"


def _load():
    """feed_maker.py with its manifest's defaults (the fixture's settings
    file names none of its inputs)."""
    old = ct.CURRENT
    ct.CURRENT = ct.load_manifest(PKG)
    try:
        spec = importlib.util.spec_from_file_location("feed_maker_under_test",
                                                      PKG / "feed_maker.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        ct.CURRENT = old


FM = _load()


class FakeRef:
    def __init__(self, px=100.0, why=""):
        self.px, self.why = px, why

    def price(self, max_age_s=2.0):
        return None if self.why else self.px

    def problem(self, max_age_s=2.0):
        return self.why

    def status(self):
        return {"price": self.px, "age_s": 0.1, "n_used": 17, "problem": self.why}

    def disconnect(self):
        pass


class FeedMakerTests(unittest.TestCase):
    def setUp(self):
        self._live = T.se.LIVE_TRADING
        T.se.LIVE_TRADING = True
        self.addCleanup(setattr, T.se, "LIVE_TRADING", self._live)
        for f in (T.se.STATE_FILE, T.se.BOOK_FILE):
            f.unlink(missing_ok=True)
        self.bot = FM.FeedMakerBot()
        self.bot.venue = T.FakeVenue()
        self.bot.feed = T.FakeFeed()                    # venue mid 100
        self.bot.book = DayBook(day=T.se._day(), pos0=0.0, mid0=100.0)
        self.bot.ref = FakeRef(100.04)

    def turn(self):
        self.bot._loop_once()

    def test_defaults(self):
        self.assertEqual((round(FM.ENTRY * 1e4, 9), round(FM.EXIT * 1e4, 9), FM.SKEW,
                          FM.FEED_SYMBOL, FM.FEED_PORT), (2.0, 1.0, 0.0, "BTC/USDC", 5680))

    def test_flat_both_sides_enter_two_bps_around_the_fair_value_not_the_venue_mid(self):
        qs = {q.side: (q.price, q.purpose) for q in self.bot.quotes()}
        self.assertAlmostEqual(qs["buy"][0], 100.04 * (1 - 2e-4))
        self.assertAlmostEqual(qs["sell"][0], 100.04 * (1 + 2e-4))
        self.assertEqual((qs["buy"][1], qs["sell"][1]), ("entry", "entry"))
        self.turn()
        self.assertEqual(sorted((p[0], p[2]) for p in self.bot.venue.placed),
                         [("buy", round(100.04 * (1 - 2e-4), 1)),
                          ("sell", round(100.04 * (1 + 2e-4), 1))])
        st = self.bot.state()
        self.assertAlmostEqual(st["fair_vs_venue_bps"], 4.0, places=6)

    def test_the_side_that_reduces_the_position_exits_one_bp_away(self):
        from unittest import mock
        for pos, exit_side in ((0.001, "sell"), (-0.001, "buy")):
            with mock.patch.object(self.bot, "position", return_value=pos):
                qs = {q.side: (q.price, q.purpose) for q in self.bot.quotes()}
            enter = "buy" if exit_side == "sell" else "sell"
            sign = {"buy": -1, "sell": 1}
            self.assertEqual((qs[exit_side][1], qs[enter][1]), ("exit", "entry"))
            self.assertAlmostEqual(qs[exit_side][0], 100.04 * (1 + sign[exit_side] * 1e-4))
            self.assertAlmostEqual(qs[enter][0], 100.04 * (1 + sign[enter] * 2e-4))
        with mock.patch.object(self.bot, "position", return_value=1e-8):    # dust: flat
            self.assertEqual({q.purpose for q in self.bot.quotes()}, {"entry"})

    def test_maker_by_default_taker_sends_plain_limits(self):
        self.assertEqual(FM.ORDER_TYPE, "maker")
        self.assertTrue(all(q.post_only for q in self.bot.quotes()))
        self.addCleanup(setattr, FM, "POST_ONLY", FM.POST_ONLY)
        FM.POST_ONLY = False                             # ORDER_TYPE = "taker"
        qs = self.bot.quotes()
        self.assertEqual([q.post_only for q in qs], [False, False])
        self.assertFalse(any(q.ioc for q in qs))         # still limits that rest

    def test_a_dead_or_stale_feed_pulls_every_order(self):
        self.turn()
        self.assertEqual(len(self.bot.live), 2)
        self.bot.ref = FakeRef(why="the feed's BTC/USDC quote is 3.1 s old (limit 2 s)")
        self.turn()
        self.assertEqual(self.bot.live, {})
        self.assertEqual(self.bot.quotes(), [])

    def test_a_fair_value_far_from_the_venue_is_not_quoted(self):
        self.bot.ref = FakeRef(100.0 * (1 + 30e-4))            # 30 bps > 25
        self.assertEqual(self.bot.quotes(), [])
        self.bot.ref = FakeRef(100.0 * (1 + 20e-4))
        self.assertEqual(len(self.bot.quotes()), 2)

    def test_no_reference_yet_no_quotes(self):
        del self.bot.ref
        self.assertEqual(self.bot.quotes(), [])


if __name__ == "__main__":
    unittest.main()
