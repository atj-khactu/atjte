"""atjte.simulator — a strategy on the Strategy Panel replayed over its
market's history, in a temporary workspace: the candles a strategy reads
through its venue (built from the run's bars, none from the future), its
``time.time()`` on the bar's clock, the job made from the strategy's own
settings (and replay-only values, never written back), the playback
cursor, the dropdown / server wiring and, when Textual is installed, the
app headless.

    .venv\\Scripts\\python.exe atjte\\tests\\test_simulator.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_backtester import Workspace, walk          # noqa: E402

from atjte.backtester import actions, bars, harness, notebook  # noqa: E402
from atjte.panel import data  # noqa: E402
from atjte.simulator import replay  # noqa: E402

CANDLE_CODE = '''import time

from atjte.sdk.single_exchange import SingleExchangeBot, setting

TF = setting("CANDLE_TF")


class CandleBot(SingleExchangeBot):
    seen = None

    def quotes(self):
        if self.seen is None:
            self.seen = []
        now = time.time()
        try:
            rows = self.venue.exchange.fetch_ohlcv(self.venue.symbol, TF, limit=3)
        except ValueError as e:
            self.seen.append(["error", str(e)])
            return []
        self.seen.append([now, self.now(), rows[-1][0] if rows else None, len(rows)])
        return []

    def state(self):
        return {"seen": self.seen[-50:] if self.seen else [], "first": (self.seen or [None])[0]}
'''
CANDLE_MANIFEST = {
    "format": "atjte-strategy-type", "version": 1, "name": "candle_reader",
    "label": "Candle reader", "description": "reads candles", "base": "single_exchange",
    "entry": "candle_reader.py", "class": "CandleBot",
    "legs": {"venue": {"market_kind": "auto"}},
    "inputs": [{"name": "CANDLE_TF", "label": "tf", "type": "text", "default": "1h"}]}


class HistoryTest(Workspace):

    def template(self) -> Path:
        d = self.tmp / "candle_reader"
        d.mkdir()
        (d / "strategy.json").write_text(json.dumps(CANDLE_MANIFEST), encoding="utf-8")
        (d / "candle_reader.py").write_text(CANDLE_CODE, encoding="utf-8")
        return d

    def run_tf(self, tf: str) -> dict:
        rows = walk(400, step_ms=900_000)                  # 15 m bars
        out = harness.run({"template_dir": str(self.template()), "inputs": {"CANDLE_TF": tf},
                           "bars": rows, "timeframe": "15m", "symbol": "X/USD"})
        self.assertTrue(out["ok"], out)
        return out

    def test_candles_from_the_bars_none_from_the_future(self):
        out = self.run_tf("1h")
        seen = out["result"]["state"]["seen"]
        self.assertTrue(seen)
        for wall, clock, last_open, n in seen:
            self.assertEqual(wall, clock)                  # time.time() = the bar's clock
            self.assertLess(clock, 1.0e10)
            self.assertLessEqual(last_open / 1000 + 3600, clock + 1e-6)   # CLOSED at the clock
            self.assertEqual(last_open % 3_600_000, 0)     # 1 h candles, aligned
            self.assertEqual(n, 3)
        self.assertEqual(out["notes"], [])

    def test_a_finer_timeframe_is_refused(self):
        out = self.run_tf("1m")
        first = out["result"]["state"]["first"]
        self.assertEqual(first[0], "error")
        self.assertIn("no 1m candles", first[1])


class ReplayTest(Workspace):
    """A grid ladder strategy added to Main (as the panel does), its market
    set, a bar set of that market."""

    def setUp(self) -> None:
        super().setUp()
        p = notebook.create(self.ws, "setup")
        ctx = actions.Context(self.ws, notebook.load(p), p)
        out = actions.run("create_strategy", {
            "name": "grid_btc", "template": "grid_ladder",
            "inputs": {"ORDER_SIZE_UNITS": 0.1, "MAX_POSITION_UNITS": 1.0,
                       "MAX_DAILY_LOSS_USD": 1000, "STEP_BPS": 20}}, ctx)
        self.assertEqual(out["status"], "ok", out)
        self.project = Path(self.ws.strategies_dir) / out["strategy"]
        ps = self.project / "project_settings.py"
        text = ps.read_text(encoding="utf-8")
        text = text.replace("EXCHANGE_ID = ''", "EXCHANGE_ID = 'kraken'", 1)
        text = text.replace("SYMBOL_VENUE = ''", "SYMBOL_VENUE = 'BTC/USD'", 1)
        ps.write_text(text, encoding="utf-8")
        self.rows = walk(1200, step_ms=3_600_000)
        bars.write(self.ws, exchange="kraken", symbol="BTC/USD", timeframe="1h",
                   rows=self.rows, source="test")
        self.s = next(iter(data.strategies(self.ws).values()))
        self.now = self.rows[-1][0] / 1000 + 3600

    def snapshot(self) -> dict:
        return {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}

    def test_the_job_is_the_strategys_own_settings(self):
        job = replay.job_for(self.ws, self.s, "1h", 30)
        self.assertEqual(Path(job["template_dir"]).name, "grid_ladder")
        self.assertEqual(job["inputs"]["STEP_BPS"], 20)
        self.assertEqual(job["inputs"]["ORDER_SIZE_UNITS"], 0.1)
        self.assertEqual(job["symbol"], "BTC/USD")
        self.assertFalse(job["market"]["market_orders"])
        self.assertAlmostEqual(job["since"], self.now - 30 * 86400)   # back from the last bar
        over = replay.job_for(self.ws, self.s, "1h", 30,
                              overrides={"STEP_BPS": 35, "NOT_AN_INPUT": 1})
        self.assertEqual(over["inputs"]["STEP_BPS"], 35)
        self.assertNotIn("NOT_AN_INPUT", over["inputs"])
        with self.assertRaises(replay.ReplayError):          # no 4h bars of it
            replay.job_for(self.ws, self.s, "4h", 30)
        self.assertEqual(replay.missing(self.s), [])
        self.assertEqual(replay.default_timeframe(self.s), "1h")

    def test_a_replay_runs_saves_and_changes_nothing(self):
        before = self.snapshot()
        out = replay.run(self.ws, self.s, "1h", 90, overrides={"STEP_BPS": 30})
        self.assertTrue(out["ok"], out)
        self.assertGreater(out["metrics"]["fills"], 0)
        self.assertEqual(out["inputs"]["STEP_BPS"], 30)
        self.assertEqual(self.snapshot(), before)          # the strategy is untouched
        last = replay.load_last(self.ws, self.s)
        self.assertEqual(last["overrides"], {"STEP_BPS": 30})
        tl = replay.Timeline(last)
        self.assertTrue(tl.at_end)
        tl.seek(0)
        f0 = tl.frame()
        self.assertEqual((f0.fills, f0.position), (0, 0.0))
        tl.seek(len(tl) - 1)
        self.assertEqual(tl.frame().fills, out["metrics"]["fills"])
        tl.seek(len(tl) // 2)
        curve, fills = tl.upto()
        self.assertEqual(len(curve), tl.i + 1)
        self.assertTrue(all(f[0] <= curve[-1][0] for f in fills))
        tl.step(10 ** 6)
        self.assertTrue(tl.at_end)

    def test_unset_required_values(self):
        sf = self.s.settings_file
        text = sf.read_text(encoding="utf-8")
        sf.write_text("\n".join(l for l in text.splitlines()
                                if not l.startswith("ORDER_SIZE_UNITS")) + "\n",
                      encoding="utf-8")
        s = next(iter(data.strategies(self.ws).values()))
        self.assertEqual(replay.missing(s), ["ORDER_SIZE_UNITS"])
        out = replay.run(self.ws, s, "1h", 30)
        self.assertFalse(out["ok"])
        self.assertIn("ORDER_SIZE_UNITS", out["error"])
        self.assertEqual(replay.missing(s, {"ORDER_SIZE_UNITS": 0.2}), [])

    def test_no_gateway_no_fetch(self):
        with self.assertRaises(replay.ReplayError):
            replay.fetch(self.ws, self.s, "1h", 30)

    def test_the_app(self):
        try:
            from atjte.simulator.app import SimulatorApp
        except ImportError:
            self.skipTest("textual not installed")

        async def go():
            app = SimulatorApp(self.ws)
            async with app.run_test(size=(170, 50)) as pilot:
                await pilot.pause(0.5)
                self.assertEqual(app.key, self.s.key)
                self.assertIn("do not reach back", str(app.query_one("#sim-chart").render()))  # old test bars
                app.days[app.key] = 90
                await pilot.press("enter")
                for _ in range(100):
                    await pilot.pause(0.2)
                    if app.result:
                        break
                self.assertTrue(app.result and app.result["ok"],
                                (app.busy, str(app.query_one("#error").render()), app.key))
                self.assertTrue(app.playing)
                await pilot.press("space")
                self.assertFalse(app.playing)
                i = app.tl.i
                await pilot.press("right")
                self.assertEqual(app.tl.i, i + 1)
                await pilot.press("end")
                self.assertTrue(app.tl.at_end)
                now = str(app.query_one("#sim-now").render())
                self.assertIn("position", now)
                self.assertIn(f"fills {app.result['metrics']['fills']}", now)
        asyncio.run(go())


class AppsTest(Workspace):
    """(the Workspace base: a TEMPORARY workspace list, never the machine's)"""

    def test_both_off_by_default(self):
        """The Simulator and the Backtester are off: no dropdown, no paths."""
        from atjte.panel import apps
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATJTE_BACKTESTER", None)
            os.environ.pop("ATJTE_SIMULATOR", None)
            self.assertFalse(apps.has_switcher())
            self.assertEqual(apps.title("panel"), "Strategy Panel")
            self.assertEqual([k for k in apps.APPS if apps.enabled(k)], ["panel"])

    def test_the_dropdown_and_the_server(self):
        from atjte.panel import apps
        old = os.environ.pop("ATJTE_BACKTESTER", None)
        old_sim = os.environ.get("ATJTE_SIMULATOR")
        os.environ["ATJTE_SIMULATOR"] = "1"                 # switched on for this test
        try:
            self.assertTrue(apps.has_switcher())
            self.assertEqual(apps.title("panel"), "Strategy Panel ▾")
            self.assertEqual([k for k in apps.APPS if apps.enabled(k)], ["panel", "simulator"])
            self.assertEqual(apps.app_class("simulator").__name__, "SimulatorApp")
            try:
                from atjte.panel import web
            except ImportError:
                return
            server = web.make_server(self.ws, 8099)

            async def routes():
                app = await server._make_app()
                return {r.resource.canonical for r in app.router.routes()
                        if r.resource is not None}
            paths = asyncio.run(routes())
            self.assertTrue({"/", "/simulator", "/ws/simulator"} <= paths, paths)
            self.assertNotIn("/backtester", paths)
        finally:
            if old is not None:
                os.environ["ATJTE_BACKTESTER"] = old
            if old_sim is None:
                os.environ.pop("ATJTE_SIMULATOR", None)
            else:
                os.environ["ATJTE_SIMULATOR"] = old_sim

if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    unittest.main()
