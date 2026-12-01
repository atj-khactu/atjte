"""The recorded-spread helpers (atjte.engines.common.spread_filter) — dual-mode:

    .venv\\Scripts\\python.exe atjte\\tests\\test_spread_filter.py
    .venv\\Scripts\\python.exe atjte\\tests\\run_all.py core

The spikes are the CME close's (2026-11-19 22:00 UTC: GC printed a closing
mid against a frozen XAUUSD, the spread 43.87 against a ~30.2 median) and
the Sunday reopen's (40.15 -> 32.35 -> 28.50 in three seconds).
"""

import unittest

from atjte.engines.common.spread_filter import SpikeFilter, bridged_cutoff, drop_spikes


class SpikeFilterTest(unittest.TestCase):
    def _filter(self, level=30.0, n=60, max_dev=3.0, confirm=30.0):
        f = SpikeFilter(max_dev, window=n, confirm_s=confirm)
        f.seed([level] * n)
        return f

    def test_the_close_spike_is_left_out(self):
        f = self._filter(30.18)
        self.assertTrue(f.check(0.0, 43.87))

    def test_normal_noise_is_kept(self):
        f = self._filter(28.88)
        for t, v in enumerate((28.5, 29.1, 28.55, 30.0, 27.0)):
            self.assertFalse(f.check(float(t), v), v)

    def test_the_reopen_burst_is_left_out_then_the_market_kept(self):
        f = self._filter(28.88)                 # Friday's reference
        self.assertTrue(f.check(0.0, 40.15))
        self.assertTrue(f.check(1.0, 32.35))
        self.assertFalse(f.check(2.0, 28.50))

    def test_a_lasting_move_is_a_new_level(self):
        f = self._filter(30.0, confirm=30.0)
        self.assertTrue(f.check(0.0, 36.0))
        self.assertTrue(f.check(29.0, 36.0))
        self.assertFalse(f.check(30.0, 36.0))   # lasted: kept from here
        f.keep(36.0)
        self.assertFalse(f.check(31.0, 36.2))   # the reference restarted at the new level

    def test_a_short_spike_restarts_the_confirm_clock(self):
        f = self._filter(30.0, confirm=30.0)
        self.assertTrue(f.check(0.0, 40.0))
        self.assertFalse(f.check(10.0, 30.1))   # back: the run ends
        self.assertTrue(f.check(35.0, 40.0))    # a new run, not 35 s old

    def test_off_and_empty_keep_everything(self):
        self.assertFalse(SpikeFilter(0.0).check(0.0, 1e9))
        self.assertFalse(SpikeFilter(3.0).check(0.0, 1e9))   # no reference yet


class DropSpikesTest(unittest.TestCase):
    def test_a_close_far_from_its_neighbours_is_dropped(self):
        series = [(i * 60.0, 30.0 + (0.1 if i % 2 else 0.0)) for i in range(40)]
        series[20] = (1200.0, 43.87)
        kept, dropped = drop_spikes(series, 3.0)
        self.assertEqual(dropped, 1)
        self.assertNotIn((1200.0, 43.87), kept)
        self.assertEqual(len(kept), 39)

    def test_off_keeps_all(self):
        series = [(0.0, 1.0), (60.0, 99.0), (120.0, 1.0)]
        self.assertEqual(drop_spikes(series, None), (series, 0))
        self.assertEqual(drop_spikes(series, 0.0), (series, 0))


class BridgedCutoffTest(unittest.TestCase):
    GAP, MAX = 300.0, 96 * 3600.0

    def test_contiguous_data_is_the_clock(self):
        now = 10_000.0
        stamps = [now - i for i in range(1, 5000)]        # newest first
        c = bridged_cutoff(stamps, now, 1000.0, self.GAP, self.MAX)
        self.assertAlmostEqual(c, now - 1000.0)

    def test_the_weekend_does_not_age_the_window(self):
        # Friday: 4 h of 1 min bars up to the close; Sunday: 20 min since the reopen
        close = 100_000.0
        reopen = close + 49 * 3600.0
        now = reopen + 20 * 60.0
        friday = [close - 60.0 * i for i in range(240)]
        sunday = [now - 60.0 * i for i in range(1, 21)]
        stamps = sunday + friday                          # newest first
        span = 4 * 3600.0
        c = bridged_cutoff(stamps, now, span, self.GAP, self.MAX)
        kept = [t for t in stamps if t >= c]
        self.assertEqual(len(kept), 241)                  # 20 Sunday + 221 Friday ≈ 4 h
        self.assertLess(c, close)

    def test_a_gap_longer_than_the_max_restarts_the_window(self):
        now = 1_000_000.0
        recent = [now - 60.0 * i for i in range(1, 11)]
        old = [recent[-1] - 100 * 3600.0 - 60.0 * i for i in range(240)]
        c = bridged_cutoff(recent + old, now, 4 * 3600.0, self.GAP, self.MAX)
        self.assertEqual(c, recent[-1])                   # nothing before the gap

    def test_a_short_series_is_all_kept(self):
        self.assertEqual(bridged_cutoff([5.0, 4.0], 6.0, 100.0, self.GAP, self.MAX),
                         float("-inf"))


if __name__ == "__main__":
    unittest.main()
