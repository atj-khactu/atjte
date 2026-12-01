"""``BB_BRIDGE_GAPS`` / ``BB_BACKFILL_SOURCE``: the Bollinger window across a
closed market, and its startup backfill from a Databento gateway — dual-mode,
no network (the bot is built with ``__new__``):

    .venv\\Scripts\\python.exe atjte\\tests\\arb\\test_bollinger_bridge.py

Binds the library's bollinger fixture project like test_bollinger_min_std;
SKIPS itself when another strategy's settings are already loaded.

2026-11-22, GCG7 vs XAUUSD: the bot ran through the weekend and Sunday's
reopen dropped Friday's window as stale — 4 h of warm-up, no quotes.
"""

import sys
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _fixtures  # noqa: E402

if sys.modules.get("strategy_settings") is None:
    _fixtures.bind(_fixtures.make_project("bollinger_bot"))

try:
    from atjte.strategy_types.arb.bollinger_bot import bollinger_bot as bb  # noqa: E402
except ImportError:                                  # another strategy is bound
    bb = None


@unittest.skipIf(bb is None or not hasattr(sys.modules.get("strategy_settings"),
                                           "BB_PERIOD_MIN"),
                 "another strategy's settings are bound in this interpreter")
class BridgeTest(unittest.TestCase):
    def _bot(self, bars):
        bot = bb.BollingerBot.__new__(bb.BollingerBot)
        bot._samples = deque()
        bot._bars = deque(bars, maxlen=bb.BB_PERIOD_MIN + bb.BAR_GRACE_MIN + 60)
        bot.bb_mean = bot.bb_std = bot.bb_std_raw = bot.bb_source = None
        return bot

    def _weekend(self, friday_n, sunday_n=20, level=28.9):
        """Friday's last ``friday_n`` 1-min closes before a 49 h gap and
        ``sunday_n`` since the reopen, ending now."""
        now = time.time()
        reopen = now - sunday_n * 60.0
        close = reopen - 49 * 3600.0
        fri = [[close - 60.0 * (friday_n - i), level] for i in range(friday_n)]
        sun = [[reopen + 60.0 * i, level] for i in range(sunday_n)]
        return fri + sun

    def test_off_the_weekend_restarts_the_window(self):
        bot = self._bot(self._weekend(bb.BB_PERIOD_MIN))
        with mock.patch.object(bb, "BB_BRIDGE_GAPS", False):
            self.assertIsNone(bot._bands())

    def test_on_friday_carries_into_sunday(self):
        bot = self._bot(self._weekend(bb.BB_PERIOD_MIN))
        with mock.patch.object(bb, "BB_BRIDGE_GAPS", True):
            mean, _std = bot._bands()
        self.assertEqual(bot.bb_source, "1m")
        self.assertAlmostEqual(mean, 28.9)

    def test_a_gap_past_the_max_still_restarts(self):
        bot = self._bot(self._weekend(bb.BB_PERIOD_MIN))
        with mock.patch.object(bb, "BB_BRIDGE_GAPS", True), \
                mock.patch.object(bb, "BB_BRIDGE_MAX_GAP_H", 24.0):
            self.assertIsNone(bot._bands())

    def test_the_samples_file_is_pruned_by_traded_time(self):
        bot = self._bot([])
        now = time.time()
        stamps = [now - 1.0 * i for i in range(1, 601)] \
            + [now - 600.0 - 49 * 3600.0 - i for i in range(30000)]
        with mock.patch.object(bb, "BB_BRIDGE_GAPS", True):
            c = bot._samples_keep_cutoff(now, iter(stamps))
        kept = [t for t in stamps if t >= c]
        self.assertGreater(len(kept), int(bot.SAMPLES_KEEP_S) - 5)
        with mock.patch.object(bb, "BB_BRIDGE_GAPS", False):
            c = bot._samples_keep_cutoff(now, iter(stamps))
        self.assertEqual(sum(1 for t in stamps if t >= c), 600)


@unittest.skipIf(bb is None or not hasattr(sys.modules.get("strategy_settings"),
                                           "BB_PERIOD_MIN"),
                 "another strategy's settings are bound in this interpreter")
class DatabentoBackfillTest(unittest.TestCase):
    def _bot(self):
        bot = bb.BollingerBot.__new__(bb.BollingerBot)
        bot._samples = deque()
        bot._bars = deque(maxlen=bb.BB_PERIOD_MIN + bb.BAR_GRACE_MIN + 60)
        bot.bb_mean = bot.bb_std = bot.bb_std_raw = bot.bb_source = None
        bot.history_closes = mock.Mock(side_effect=AssertionError("no venue candles"))
        return bot

    def _closes(self, n=bb.BB_PERIOD_MIN if bb else 0, spike_at=None):
        m0 = int(time.time() // 60) * 60 - n * 60
        venue = {m0 + 60 * i: 3600.0 + 28.9 for i in range(n)}
        mt5 = {m0 + 60 * i: 3600.0 for i in range(n)}
        if spike_at is not None:
            venue[m0 + 60 * spike_at] += 14.0
        return venue, mt5

    def test_databento_closes_seed_the_bands_without_venue_candles(self):
        bot = self._bot()
        venue, mt5 = self._closes()
        bot._databento_closes = mock.Mock(return_value=venue)
        bot.mt5_history_closes = mock.Mock(return_value=mt5)
        with mock.patch.object(bb, "BB_BACKFILL_SOURCE", "databento"), \
                mock.patch.object(bb, "_log"):
            bot._backfill_bars()
        bot.history_closes.assert_not_called()
        self.assertEqual(len(bot._bars), bb.BB_PERIOD_MIN)
        mean, _ = bot._bands()
        self.assertAlmostEqual(mean, 28.9, places=6)

    def test_no_databento_bars_means_warm_up_not_a_fallback(self):
        bot = self._bot()
        bot._databento_closes = mock.Mock(return_value={})
        bot.mt5_history_closes = mock.Mock(return_value={})
        with mock.patch.object(bb, "BB_BACKFILL_SOURCE", "databento"), \
                mock.patch.object(bb, "_log"):
            bot._backfill_bars()
        bot.history_closes.assert_not_called()
        bot.mt5_history_closes.assert_not_called()
        self.assertEqual(len(bot._bars), 0)

    def test_a_backfilled_spike_is_left_out(self):
        bot = self._bot()
        venue, mt5 = self._closes(spike_at=bb.BB_PERIOD_MIN // 2)
        bot._databento_closes = mock.Mock(return_value=venue)
        bot.mt5_history_closes = mock.Mock(return_value=mt5)
        with mock.patch.object(bb, "BB_BACKFILL_SOURCE", "databento"), \
                mock.patch.object(bb._engine, "SPREAD_SPIKE_MAX", 3.0), \
                mock.patch.object(bb, "_log"):
            bot._backfill_bars()
        self.assertEqual(len(bot._bars), bb.BB_PERIOD_MIN - 1)
        self.assertTrue(all(abs(c - 28.9) < 1e-6 for _, c in bot._bars))


if __name__ == "__main__":
    unittest.main()
