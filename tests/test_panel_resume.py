"""atjte.panel.resume: gateways and bots back after a reboot."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from atjte.panel import resume as R


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeWs:
    """Gateways and bots by key; a started gateway is up after `boot_s`."""

    def __init__(self, root, clock, gws=(), bots=(), boot_s=3.0):
        self.root, self.clock, self.boot_s = Path(root), clock, boot_s
        self.g = {k: NS(key=k, up=False, up_at=None) for k in gws}
        self.b = {k: NS(key=k, up=False, live_setting=True) for k in bots}
        self.log = []

    def gateways(self):
        return dict(self.g)

    def bots(self):
        return dict(self.b)

    def gateway_running(self, g):
        if g.up_at is not None and self.clock() >= g.up_at:
            g.up, g.up_at = True, None
        return g.up

    def bot_running(self, s):
        return s.up

    def start_gateway(self, g):
        self.log.append(("start_gw", g.key, self.clock()))
        g.up_at = self.clock() + self.boot_s
        return f"started {g.key}"

    def stop_gateway(self, g):
        self.log.append(("stop_gw", g.key))
        g.up = False
        return f"stopping {g.key}"

    def start_bot(self, s):
        self.log.append(("start_bot", s.key, self.clock()))
        s.up = True
        return 4242

    def stop_bot(self, s):
        self.log.append(("stop_bot", s.key))
        s.up = False


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.w = FakeWs(self.tmp.name, self.clock, gws=("gateways/ccxt/Kraken",
                                                        "gateways/ccxt/OKX",
                                                        "gateways/atjfeed/Feed"),
                        bots=("mm/feed_maker", "arb/other"))
        self.path = Path(self.tmp.name) / R.RESUME_NAME

    def run_resume(self):
        return R.resume(self.w, self.path, sleep=self.clock.sleep, clock=self.clock)

    def test_the_snapshot_lists_only_what_runs(self):
        self.w.g["gateways/ccxt/Kraken"].up = True
        self.w.b["mm/feed_maker"].up = True
        snap = R.write_snapshot(self.w, self.path, self.clock)
        self.assertEqual(snap["gateways"], ["gateways/ccxt/Kraken"])
        self.assertEqual(snap["bots"], ["mm/feed_maker"])
        self.assertEqual(json.loads(self.path.read_text())["bots"], ["mm/feed_maker"])

    def test_resume_starts_the_gateways_first_and_only_the_bots_that_ran(self):
        self.path.write_text(json.dumps({"t": 900, "gateways": ["gateways/ccxt/Kraken",
                                                                "gateways/atjfeed/Feed"],
                                         "bots": ["mm/feed_maker"]}))
        done = self.run_resume()
        self.assertEqual(sorted(done["gateways"]), ["gateways/atjfeed/Feed",
                                                    "gateways/ccxt/Kraken"])
        self.assertEqual(done["bots"], ["mm/feed_maker"])
        self.assertFalse(self.w.b["arb/other"].up)              # was stopped: stays stopped
        self.assertFalse(self.w.g["gateways/ccxt/OKX"].up_at)   # was stopped: stays stopped
        bot_t = next(t for a, k, t in self.w.log if a == "start_bot")
        self.assertGreaterEqual(bot_t, 1000 + self.w.boot_s)    # after its gateways were up

    def test_no_snapshot_starts_nothing(self):
        self.assertEqual(self.run_resume(), {"gateways": [], "bots": [], "skipped": []})
        self.assertEqual(self.w.log, [])

    def test_a_gone_strategy_or_a_failed_start_is_skipped(self):
        self.path.write_text(json.dumps({"t": 900, "gateways": ["gateways/ccxt/Gone"],
                                         "bots": ["mm/feed_maker", "deleted/bot"]}))

        def boom(s):
            raise OSError("no")
        self.w.start_bot = boom
        done = self.run_resume()
        self.assertEqual(done["bots"], [])
        self.assertEqual(len(done["skipped"]), 3)

    def test_shutdown_saves_then_stops_bots_before_gateways(self):
        self.w.g["gateways/ccxt/Kraken"].up = True
        self.w.b["mm/feed_maker"].up = True
        snap = R.shutdown(self.w, self.path, sleep=self.clock.sleep, clock=self.clock,
                          stopping=False)
        self.assertEqual(snap["bots"], ["mm/feed_maker"])
        acts = [a for a, *_ in self.w.log]
        self.assertEqual(acts, ["stop_bot", "stop_gw"])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["bots"], ["mm/feed_maker"])      # running at shutdown: back at boot

    def test_shutdown_keeps_a_fresh_timer_snapshot_while_the_machine_stops(self):
        # the bot's own unit was stopped first: it no longer runs here
        self.path.write_text(json.dumps({"t": self.clock() - 10,
                                         "gateways": ["gateways/ccxt/Kraken"],
                                         "bots": ["mm/feed_maker"]}))
        snap = R.shutdown(self.w, self.path, sleep=self.clock.sleep, clock=self.clock,
                          stopping=True)
        self.assertEqual(snap["bots"], ["mm/feed_maker"])
        self.assertEqual(json.loads(self.path.read_text())["bots"], ["mm/feed_maker"])

    def test_an_old_timer_snapshot_is_not_kept(self):
        self.path.write_text(json.dumps({"t": self.clock() - 600, "gateways": [],
                                         "bots": ["mm/feed_maker"]}))
        snap = R.shutdown(self.w, self.path, sleep=self.clock.sleep, clock=self.clock,
                          stopping=True)
        self.assertEqual(snap["bots"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
