"""The panel's System tab reader (atjte.panel.system) on a fake /proc."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from atjte.panel import system


def _stat(utime, stime, start):
    # pid (comm) state + fields 4..; utime/stime are fields 14/15, starttime 22
    rest = ["S"] + ["0"] * 10 + [str(utime), str(stime)] + ["0"] * 6 + [str(start)] + ["0"] * 10
    return "123 (python3 x) " + " ".join(rest)


class FakeProc:
    def __init__(self, root: Path):
        self.root = root
        (root / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\n", encoding="utf-8")
        (root / "loadavg").write_text("0.50 0.40 0.30 1/200 999\n", encoding="utf-8")
        (root / "uptime").write_text("1000.0 1500.0\n", encoding="utf-8")
        (root / "meminfo").write_text("MemTotal: 4000000 kB\nMemFree: 1000000 kB\n"
                                      "MemAvailable: 2500000 kB\nSwapTotal: 0 kB\n"
                                      "SwapFree: 0 kB\n", encoding="utf-8")
        self.proc(10, ["/opt/atjte/venv/bin/python", "-m", "atjte", "bot",
                       "/w/strategies/okx_gold/strategies/oracle_maker"], 50, 100)
        self.proc(11, ["/opt/atjte/venv/bin/python", "-m", "atjte.gateways.ccxt.daemon",
                       "/w/gateways/ccxt/OKX"], 20, 100)
        self.proc(12, ["/usr/sbin/sshd", "-D"], 5, 10)

    def proc(self, pid, cmd, jiffies, start):
        d = self.root / str(pid)
        d.mkdir(exist_ok=True)
        (d / "cmdline").write_text("\0".join(cmd) + "\0", encoding="utf-8")
        (d / "stat").write_text(_stat(jiffies, 0, start), encoding="utf-8")
        (d / "statm").write_text("1000 2560 0 0 0 0 0", encoding="utf-8")

    def tick(self, busy, idle):
        (self.root / "stat").write_text(f"cpu  {100 + busy} 0 100 {800 + idle} 0 0 0 0 0 0\n",
                                        encoding="utf-8")


class SystemTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fake = FakeProc(Path(tmp.name))
        p = mock.patch.multiple(system, PROC=Path(tmp.name), HZ=100, PAGE=4096)
        p.start()
        self.addCleanup(p.stop)
        self.clock = [5000.0]
        q = mock.patch.object(system.time, "time", lambda: self.clock[0])
        q.start()
        self.addCleanup(q.stop)

    def test_cpu_memory_and_the_atjte_processes(self):
        s = system.Sampler((self.fake.root,))
        first = s.sample()
        self.assertIsNone(first.cpu_pct)          # from the next read on
        self.assertEqual(first.load, (0.5, 0.4, 0.3))
        self.assertEqual(first.mem_total, 4000000 * 1024)
        self.assertEqual(first.mem_used, 1500000 * 1024)
        self.assertEqual(first.uptime_s, 1000.0)
        self.assertEqual([(p.role, p.name) for p in first.procs],
                         [("gateway", "OKX"), ("bot", "okx_gold / oracle_maker")])
        self.assertTrue(all(p.cpu_pct is None for p in first.procs))
        self.fake.tick(busy=30, idle=70)              # 30 % busy since the last read
        self.fake.proc(10, ["python", "-m", "atjte", "bot",
                            "/w/strategies/okx_gold/strategies/oracle_maker"], 150, 100)
        self.clock[0] += 2.0
        snap = s.sample()
        self.assertAlmostEqual(snap.cpu_pct, 30.0)
        bot = next(p for p in snap.procs if p.role == "bot")
        self.assertAlmostEqual(bot.cpu_pct, 50.0)         # 100 jiffies over 2 s
        self.assertEqual(bot.rss, 2560 * 4096)
        self.assertAlmostEqual(bot.age_s, 1000.0 - 1.0)   # started 1 s after boot
        self.assertEqual(len(snap.disks), 1)

    def test_helpers(self):
        self.assertEqual(system.size(None), "—")
        self.assertEqual(system.size(812 * (1 << 20)), "812 MB")
        self.assertEqual(system.size(3.8 * (1 << 30)), "3.8 GB")
        self.assertEqual([system.level(x) for x in (None, 50, 85, 95)],
                         ["ok", "ok", "warn", "bad"])


if __name__ == "__main__":
    unittest.main()


class RegionTests(unittest.TestCase):
    """The page shows where the machine runs, never its host name."""

    def setUp(self):
        from atjte.panel import system as S
        self.S = S
        S._REGION.clear()
        self.addCleanup(S._REGION.clear)

    def test_the_zone_from_the_host_name_without_the_name(self):
        from unittest import mock
        fqdn = "trading-bot-tokyo.asia-northeast1-c.c.some-project.internal"
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no metadata")), \
                mock.patch.object(self.S.socket, "getfqdn", return_value=fqdn):
            r = self.S.region()
        self.assertEqual(r, "asia-northeast1, zone c")
        self.assertNotIn("trading", r)

    def test_nothing_known_is_a_dash(self):
        from unittest import mock
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no metadata")), \
                mock.patch.object(self.S.socket, "getfqdn", return_value="laptop"):
            self.assertEqual(self.S.region(), "—")
