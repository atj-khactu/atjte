"""The gateway's own risk limits (atjte.gateways.risk) and their hooks in
the gateway (the gate, the fills, the cancel sweep) and the bot's client."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ccxt_gateway import BTC, TOKEN, FakeCcxtUpstream  # noqa: E402
from test_hl_gateway import wait_for  # noqa: E402

from atjte.gateways import risk as R  # noqa: E402
from atjte.gateways.ccxt import config as CFG  # noqa: E402
from atjte.gateways.ccxt import gateway as G  # noqa: E402
from atjte.gateways.fix import client as FC  # noqa: E402
from atjte.gateways.hyperliquid.client import HlGatewayClient  # noqa: E402


class Clock:
    def __init__(self, t=1_765_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(folder=None, **limits):
    alerts, cancelled = [], []
    clock = Clock()
    r = R.GatewayRisk(folder, R.RiskLimits(**limits), name="okx_main",
                      cancel=cancelled.append,
                      notify=lambda level, title, text, key="", resolve=False:
                      alerts.append((level, title, key, resolve)),
                      refusal=lambda t: RuntimeError(t), clock=clock, tz=None,
                      cancel_async=False)
    return r, clock, alerts, cancelled


class SettingsTest(unittest.TestCase):
    def test_empty_is_off(self):
        lim = R.settings({})
        self.assertFalse(lim.any)

    def test_a_percent_or_an_amount(self):
        lim = R.settings({"risk_max_daily_drawdown": "1%", "risk_max_daily_volume_usd": 5e7,
                          "risk_max_hourly_volume_usd": "1000000"})
        self.assertEqual(lim.drawdown, "1%")
        self.assertEqual(lim.drawdown_usd(200_000), 2000.0)
        self.assertIsNone(lim.drawdown_usd(None))
        self.assertEqual(lim.hourly_volume, 1e6)
        self.assertEqual(R.settings({"risk_max_daily_drawdown": 1500}).drawdown_usd(None), 1500.0)

    def test_bad_values_are_refused(self):
        for raw in ({"risk_max_daily_drawdown": "abc"}, {"risk_max_daily_drawdown": "0%"},
                    {"risk_max_daily_drawdown": -5}, {"risk_max_daily_volume_usd": "lots"},
                    {"risk_max_hourly_volume_usd": 0}):
            with self.assertRaises(R.RiskConfigError, msg=raw):
                R.settings(raw)

    def test_quote_and_notional(self):
        self.assertEqual(R.quote_of("USDC/EUR"), "EUR")
        self.assertEqual(R.quote_of("BTC/USDT:USDT"), "USDT")
        self.assertEqual(R.fill_notional({"cost": 930.0}), 930.0)
        self.assertEqual(R.fill_notional({"amount": 2, "price": 3.5}), 7.0)
        self.assertIsNone(R.fill_notional({}))


class VolumeTest(unittest.TestCase):
    def test_daily_volume_halts_and_cancels(self):
        r, clock, alerts, cancelled = make(daily_volume=10_000)
        r.on_fill("main", {"id": "1", "symbol": "BTC/USDT", "cost": 7_000})
        self.assertIsNone(r.halted("main"))
        r.on_fill("main", {"id": "2", "symbol": "BTC/USDT", "cost": 3_500})
        self.assertIn("daily volume", r.halted("main"))
        self.assertEqual(cancelled, ["main"])
        self.assertEqual(alerts[-1][0], "critical")
        with self.assertRaises(RuntimeError) as cm:
            r.gate("main")
        self.assertIn(R.MARKER, str(cm.exception))
        r.gate("sub1")                                  # another account: not halted

    def test_a_fill_seen_twice_counts_once(self):
        r, *_ = make(daily_volume=10_000)
        for _ in range(3):
            r.on_fill("main", {"id": "x", "symbol": "BTC/USDT", "cost": 4_000})
        self.assertEqual(r.status_of("main")["volume_usd"], 4_000)

    def test_hourly_volume_is_a_rolling_hour(self):
        r, clock, *_ = make(hourly_volume=10_000)
        r.on_fill("main", {"id": "1", "symbol": "BTC/USDT", "cost": 6_000})
        clock.t += 3601
        r.on_fill("main", {"id": "2", "symbol": "BTC/USDT", "cost": 6_000})
        self.assertIsNone(r.halted("main"))
        clock.t += 60
        r.on_fill("main", {"id": "3", "symbol": "BTC/USDT", "cost": 4_000})
        self.assertIn("last hour", r.halted("main"))

    def test_a_quote_currency_is_valued_in_usd(self):
        alerts, cancelled = [], []
        r = R.GatewayRisk(None, R.RiskLimits(daily_volume=1e9), rates=lambda a: {"EUR": 1.2},
                          clock=Clock(), tz=None, cancel_async=False)
        r.on_fill("main", {"id": "1", "symbol": "USDC/EUR", "cost": 1000.0})
        self.assertAlmostEqual(r.status_of("main")["volume_usd"], 1200.0)
        r.on_fill("main", {"id": "2", "symbol": "XYZ/ABC", "cost": 10.0})
        self.assertEqual(r.status_of("main")["unpriced"], ["ABC"])

    def test_a_warning_at_80_percent_once(self):
        r, clock, alerts, _ = make(daily_volume=10_000)
        r.on_fill("main", {"id": "1", "symbol": "BTC/USDT", "cost": 8_100})
        r.on_fill("main", {"id": "2", "symbol": "BTC/USDT", "cost": 100})
        warns = [a for a in alerts if a[0] == "warning"]
        self.assertEqual(len(warns), 1)


class DrawdownTest(unittest.TestCase):
    def feed(self, r, clock, pnls, nav0=100_000.0):
        for p in pnls:
            clock.t += 15
            r.on_pnl("main", p, nav0, clock.t)

    def test_a_held_drawdown_halts(self):
        r, clock, alerts, cancelled = make(drawdown="1%")        # 1,000 USD on 100k
        self.feed(r, clock, [500, 520, 510])                     # high held: 500
        self.assertEqual(r.status_of("main")["peak"], 500)
        self.feed(r, clock, [-400, -450, -480])                  # 500 − (−400) = 900: not yet
        self.assertIsNone(r.halted("main"))
        self.feed(r, clock, [-520, -530])                        # held high −480: 980
        self.assertIsNone(r.halted("main"))
        self.feed(r, clock, [-540])                              # held high −520: 1,020
        self.assertIn("daily drawdown", r.halted("main"))
        self.assertEqual(cancelled, ["main"])

    def test_one_odd_sample_neither_raises_the_high_nor_halts(self):
        """A deposit seen in the NAV a snapshot before its transfer is read
        (a spike), then a withdrawal the other way (a dip): both one sample."""
        r, clock, alerts, _ = make(drawdown=1000)
        self.feed(r, clock, [0, 0, 0, 50_000, 0, 0, 0])
        self.assertEqual(r.status_of("main")["peak"], 0)
        self.feed(r, clock, [-20_000, 0, 0])
        self.assertIsNone(r.halted("main"))

    def test_an_unpriced_transfer_is_no_figure(self):
        r, clock, *_ = make(drawdown=1000)
        self.feed(r, clock, [0, 0, 0])
        for _ in range(5):
            clock.t += 15
            r.on_pnl("main", -5_000, 100_000, clock.t, unpriced=True)
        self.assertIsNone(r.halted("main"))

    def test_on_snapshot_reads_nav_day(self):
        r, clock, *_ = make(drawdown=1000)
        body = {"accounts": [{"account": "main", "nav_day": {"pnl": -2000.0, "nav0": 1e5}}]}
        for _ in range(3):
            clock.t += 15
            r.on_snapshot(body)
        self.assertTrue(r.halted("main"))
        self.assertTrue(body["accounts"][0]["risk"]["halted"])

    def test_no_nav_for_long_is_a_warning(self):
        r, clock, alerts, _ = make(drawdown=1000)
        self.feed(r, clock, [0])
        clock.t += R.NAV_STALE_S + 1
        r.check_stale()
        self.assertTrue(any("not checked" in a[1] for a in alerts))


class HaltLifecycleTest(unittest.TestCase):
    def test_the_halt_survives_a_restart_and_lifts_at_the_next_day(self):
        with tempfile.TemporaryDirectory() as td:
            r, clock, alerts, _ = make(Path(td), daily_volume=100)
            r.on_fill("main", {"id": "1", "symbol": "BTC/USDT", "cost": 500})
            self.assertTrue(r.halted("main"))
            r2 = R.GatewayRisk(Path(td), R.RiskLimits(daily_volume=100), clock=clock, tz=None)
            self.assertTrue(r2.halted("main"))                       # the restart keeps it
            clock.t += 86_400
            self.assertIsNone(r2.halted("main"))                     # a new day lifts it

    def test_a_reset_signal_lifts_it(self):
        with tempfile.TemporaryDirectory() as td:
            r, clock, alerts, _ = make(Path(td), daily_volume=100)
            r.on_fill("main", {"id": "1", "symbol": "BTC/USDT", "cost": 500})
            (Path(td) / R.RESET_NAME).write_text("main", encoding="utf-8")
            self.assertEqual(r.check_reset_signal(), ["main"])
            self.assertFalse((Path(td) / R.RESET_NAME).exists())
            self.assertIsNone(r.halted("main"))
            self.assertTrue(alerts[-1][3])                           # a PagerDuty resolve
            # the day's volume is kept: the next fill over it halts again
            r.on_fill("main", {"id": "2", "symbol": "BTC/USDT", "cost": 1})
            self.assertTrue(r.halted("main"))


class GatewayHookTest(unittest.TestCase):
    """The limits in a running CCXT gateway, a bot leased to it."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self._td.name)
        self.up = FakeCcxtUpstream()
        holder = {}
        self.risk = R.GatewayRisk(self.dir, R.RiskLimits(daily_volume=1_000), name="t",
                                  cancel=lambda a: holder["gw"].cancel_account_orders(a),
                                  refusal=lambda t: G.GatewayRefusal(t, R.ERROR_TYPE),
                                  tz=None)
        self.gw = G.CcxtGateway(self.up, port=0, token=TOKEN,
                                owners_file=self.dir / "owners.json", risk=self.risk)
        holder["gw"] = self.gw
        self.gw.start()
        FC.clear_risk_halt()
        self.c = HlGatewayClient("btc_grid", BTC, "main", port=self.gw.port, token=TOKEN)
        self.assertTrue(self.c.start(3.0), self.c.reason)

    def tearDown(self):
        self.c.stop()
        self.gw.stop()
        FC.clear_risk_halt()
        self._td.cleanup()

    def test_a_breach_cancels_the_bots_orders_and_refuses_new_ones(self):
        o = self.c.place("buy", 0.01, 100.0)
        self.assertIsNone(FC.risk_halt())
        self.up.h["on_fill"]("main", {"id": "f1", "symbol": BTC, "cost": 1_500.0})
        wait_for(lambda: any(x[0] == "cancel" and o["id"] in x[3] for x in self.up.calls))
        with self.assertRaises(FC.risk_halt_class()) as cm:
            self.c.place("buy", 0.01, 99.0)
        self.assertIn(R.MARKER, str(cm.exception))
        self.assertIn(R.MARKER, FC.risk_halt())                    # the engines read this
        self.c.cancel_all()                                         # a cancel still passes
        st = self.gw.status()["risk"]["accounts"]["main"]
        self.assertTrue(st["halted"])

    def test_a_halt_refuses_an_amend_too(self):
        self.up.amend_ok = True
        o = self.c.place("buy", 0.01, 100.0)
        self.risk._cancel = lambda _a: None          # the order still rests: the gate alone
        self.risk.halt("main", "test")
        with self.assertRaises(FC.risk_halt_class()):
            self.c.amend(o["id"], "", 101.0)


class ConfigTest(unittest.TestCase):
    def write(self, d: Path, raw: dict) -> None:
        (d / CFG.CONFIG_NAME).write_text(json.dumps(raw), encoding="utf-8")

    def test_the_keys_load(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.write(d, {"venue": "ccxt", "exchange": "okx",
                           "risk_max_daily_drawdown": "1%",
                           "risk_max_hourly_volume_usd": 5e6})
            cfg = CFG.load(str(d))
            self.assertEqual(cfg.risk.drawdown, "1%")
            self.assertEqual(cfg.status()["risk"]["max_hourly_volume_usd"], 5e6)

    def test_a_drawdown_needs_okx_and_the_snapshots(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.write(d, {"venue": "ccxt", "exchange": "kraken",
                           "risk_max_daily_drawdown": 500})
            with self.assertRaises(CFG.ConfigError):
                CFG.load(str(d))
            self.write(d, {"venue": "ccxt", "exchange": "okx", "publish_accounts": False,
                           "risk_max_daily_drawdown": 500})
            with self.assertRaises(CFG.ConfigError):
                CFG.load(str(d))
            self.write(d, {"venue": "ccxt", "exchange": "kraken",
                           "risk_max_daily_volume_usd": 1e6})
            self.assertEqual(CFG.load(str(d)).risk.daily_volume, 1e6)


if __name__ == "__main__":
    unittest.main()
