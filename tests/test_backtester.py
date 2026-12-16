"""atjte.backtester — the Backtester, in a temporary workspace: the
simulator's fills, limits and figures; a template's REAL class backtested in
its own process (the built-in ones and the Strategy Panel's mid_maker
sample, a sweep, refusals); bar sets (CSV, the panel's cache); backtest
files and layouts; the way back to the Strategy Panel (package + preset);
the action registry; Lambda's tool loop against a fake Claude; and, when
Textual is installed, the app headless.

    .venv\\Scripts\\python.exe atjte\\tests\\test_backtester.py
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from atjte import custom_types as ct
from atjte import presets, workspace
from atjte.backtester import actions, agent, bars, harness, library, notebook, sim
from atjte.engines.single.logic import Quote

SAMPLES = Path(ct.__file__).resolve().parent / "samples" / "strategy_types"
T0 = 1_765_000_000_000


def walk(n: int = 1500, step_ms: int = 900_000, seed: int = 3, drift: float = 0.0) -> list:
    random.seed(seed)
    rows, p = [], 100.0
    for i in range(n):
        o = p
        p *= 1 + drift + random.gauss(0, 0.002)
        h = max(o, p) * (1 + abs(random.gauss(0, 0.001)))
        lo = min(o, p) * (1 - abs(random.gauss(0, 0.001)))
        rows.append([T0 + i * step_ms, o, h, lo, p, 1.0])
    return rows


class Scripted:
    """A strategy for the simulator: a fixed list of quotes per call."""

    def __init__(self, script) -> None:
        self.script = script
        self.pos_units = 0.0
        self.calls = 0
        self.fills = []

    def bt_set(self, ts, bid, ask, last):
        self.ts, self.bid, self.ask = ts, bid, ask

    def quotes(self):
        self.calls += 1
        return self.script(self)

    def on_fill(self, side, units, price, key):
        self.fills.append((side, units, price, key))


def bar(i, o, h, lo, c):
    return sim.Bar(T0 / 1000 + i * 60, o, h, lo, c)


class SimTest(unittest.TestCase):

    def test_a_resting_buy_fills_only_through_its_price(self):
        bs = [bar(0, 100, 100, 100, 100), bar(1, 100, 100, 99.0, 99.5),
              bar(2, 99.5, 99.6, 98.9, 99.0)]
        s = Scripted(lambda st: [Quote("b", "buy", 99.0, 1.0)] if st.pos_units == 0 else [])
        r = sim.Simulator(bs, sim.SimConfig(half_spread_bps=0, maker_fee_bps=0)).run(s)
        # bar 1's low is 99.0: not THROUGH 99.0; bar 2's 98.9 is
        self.assertEqual([f[1] for f in r.fills], ["buy"])
        self.assertEqual(r.fills[0][0], bs[2].ts)
        touch = sim.Simulator(bs, sim.SimConfig(half_spread_bps=0, fill="touch")).run(
            Scripted(lambda st: [Quote("b", "buy", 99.0, 1.0)] if st.pos_units == 0 else []))
        self.assertEqual(touch.fills[0][0], bs[1].ts)

    def test_post_only_through_the_touch_is_refused_and_taker_fills(self):
        bs = [bar(i, 100, 100.5, 99.5, 100) for i in range(3)]
        r = sim.Simulator(bs, sim.SimConfig(half_spread_bps=10)).run(
            Scripted(lambda st: [Quote("x", "buy", 101.0, 1.0)]))
        self.assertEqual(r.counters["post_only_refused"], 3)
        self.assertEqual(r.fills, [])
        r = sim.Simulator(bs, sim.SimConfig(half_spread_bps=10, taker_fee_bps=10)).run(
            Scripted(lambda st: [Quote("x", "buy", 101.0, 1.0, post_only=False)]
                     if st.pos_units == 0 else []))
        self.assertEqual(len(r.fills), 1)
        self.assertAlmostEqual(r.fills[0][3], 100.1)              # the ask
        self.assertEqual(r.fills[0][7], "taker")
        self.assertAlmostEqual(r.fees, 100.1 * 10 / 1e4)

    def test_caps_count_every_resting_order(self):
        bs = [bar(0, 100, 100, 100, 100)] + [bar(i, 100, 100, 90, 95) for i in range(1, 6)]
        s = Scripted(lambda st: [Quote("a", "buy", 99, 1.0), Quote("b", "buy", 98, 1.0),
                                 Quote("c", "buy", 97, 1.0)])
        r = sim.Simulator(bs, sim.SimConfig(max_long=2.0, half_spread_bps=0)).run(s)
        self.assertLessEqual(max(abs(f[8]) for f in r.fills), 2.0 + 1e-9)
        self.assertGreater(r.counters["clamped"], 0)

    def test_the_daily_loss_limit_halts_entries_until_the_next_day(self):
        day = 86400
        bs = [sim.Bar(T0 / 1000 + i * 3600, p, p + 0.1, p - 0.1, p)
              for i, p in enumerate([100, 99.5, 90, 80, 79, 78] + [78] * 30)]
        s = Scripted(lambda st: [Quote("in", "buy", st.bid - 0.01, 1.0)])
        r = sim.Simulator(bs, sim.SimConfig(max_daily_loss=5, half_spread_bps=0,
                                            maker_fee_bps=0)).run(s)
        self.assertTrue(r.days_halted)
        self.assertLess(r.final_position, len(bs))               # entries stopped
        del day

    def test_round_trips_are_matched_first_in_first_out(self):
        lots = sim.Lots()
        for ts, side, units, price in ((1, "buy", 1, 10), (2, "buy", 1, 12), (3, "sell", 1.5, 15),
                                       (4, "sell", 1.5, 11)):
            lots.fill(sim.Fill(ts, side, units, price, 0.0, "", "", True, 0))
        nets = [round(t[8], 6) for t in lots.trades]
        self.assertEqual(nets, [5.0, 1.5, -0.5])                 # 10→15, 12→15 ×.5, 12→11 ×.5
        self.assertEqual(lots.trades[-1][2], "long")
        self.assertEqual(lots.lots[0][0], -1)                    # 1 unit short left

    def test_figures(self):
        self.assertEqual(sim.max_drawdown([0, 5, 2, 7, 1, 3]), 6)
        self.assertIsNone(sim.sharpe([0, 1]))
        self.assertGreater(sim.sharpe([0, 1, 2.1, 2.9, 4.2]), 0)
        rows = walk(50)
        bs = sim.bars_from_rows(rows + [[rows[0][0], 1, 1, 1, 1, 0], [0, None, 1, 1, 1]])
        self.assertEqual(len(bs), 50)
        self.assertAlmostEqual(sim.bar_seconds(bs), 900)

    def test_strategy_errors_pull_quotes_and_are_counted(self):
        def boom(st):
            raise RuntimeError("bad")
        r = sim.Simulator([bar(i, 100, 101, 99, 100) for i in range(4)]).run(Scripted(boom))
        self.assertEqual(r.counters["strategy_errors"], 4)
        self.assertEqual(r.errors, ["quotes(): RuntimeError: bad"])


class Workspace(unittest.TestCase):

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atjte_bt_"))
        self.ws = workspace.ensure(self.tmp / "ws")
        self._env = {k: os.environ.get(k) for k in ("ATJTE_WORKSPACES_FILE", "ATJTE_HOME",
                                                    "ATJTE_WORKSPACES_ROOT")}
        os.environ["ATJTE_WORKSPACES_FILE"] = str(self.tmp / "workspaces.json")
        os.environ["ATJTE_WORKSPACES_ROOT"] = str(self.tmp / "ws_root")

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        workspace.set_current(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bar_set(self, rows=None, name="TEST/USDC:USDC") -> bars.BarSet:
        return bars.write(self.ws, exchange="hyperliquid", symbol=name, timeframe="15m",
                          rows=rows or walk(), source="test")


class HarnessTest(Workspace):

    def test_builtin_templates_and_the_panels_sample_run_their_own_code(self):
        s = self.bar_set()
        for t in ("bollinger_reversion", "grid_ladder"):
            tpl = library.find(self.ws, t)
            self.assertEqual(tpl.source, "builtin")
            r = harness.run({"template_dir": str(tpl.path), "bars_file": str(s.path),
                             "inputs": {"ORDER_SIZE_UNITS": 1, "MAX_POSITION_UNITS": 3,
                                        "MAX_DAILY_LOSS_USD": 1000}})
            self.assertTrue(r["ok"], r.get("error"))
            self.assertGreater(r["metrics"]["fills"], 10, t)
            self.assertEqual(r["metrics"]["strategy_errors"], 0, r["result"]["errors"])
            self.assertLessEqual(r["metrics"]["max_abs_position"], 3 + 1e-9)
            self.assertTrue(r["result"]["state"])
        mm = library.find(self.ws, "mid_maker")
        r = harness.run({"template_dir": str(mm.path), "bars_file": str(s.path),
                         "inputs": {"ORDER_SIZE_UNITS": 1, "MAX_POSITION_UNITS": 2,
                                    "MAX_DAILY_LOSS_USD": 500},
                         "sweep": {"HALF_SPREAD_BPS": [10, 40]}})
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual(len(r["sweep"]), 2)
        nets = [x["metrics"]["net"] for x in r["sweep"]]
        self.assertEqual(nets, sorted(nets, reverse=True))
        self.assertEqual(r["metrics"]["net"], nets[0])           # the best run kept whole
        # different values really ran (module constants re-read per run)
        fills = {x["inputs"]["HALF_SPREAD_BPS"]: x["metrics"]["fills"] for x in r["sweep"]}
        self.assertGreater(fills[10], fills[40])

    def test_refusals(self):
        s = self.bar_set()
        tpl = library.find(self.ws, "grid_ladder")
        r = harness.run({"template_dir": str(tpl.path), "bars_file": str(s.path), "inputs": {}})
        self.assertFalse(r["ok"])
        self.assertIn("ORDER_SIZE_UNITS: required", r["error"])
        cross = library.find(self.ws, "spread_band")
        self.assertFalse(cross.runnable)
        r = harness.run({"template_dir": str(cross.path), "bars_file": str(s.path)})
        self.assertIn("Single-Exchange", r["error"])
        with self.assertRaises(harness.JobError):
            harness.combos({"A": list(range(10)), "B": list(range(10))})

    def test_a_workspace_package_wins_and_runs(self):
        dest = library.packages_dir(self.ws) / "mid_maker"
        shutil.copytree(SAMPLES / "mid_maker", dest)
        t = library.find(self.ws, "mid_maker")
        self.assertEqual(t.source, "package")
        self.assertEqual(Path(t.path), dest)


class BarsTest(Workspace):

    def test_csv_import_and_listing(self):
        csv = self.tmp / "eth.csv"
        lines = ["Date,Open,High,Low,Close,Volume"]
        for r in walk(30, 3_600_000):
            from datetime import datetime, timezone
            d = datetime.fromtimestamp(r[0] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            lines.append(f"{d},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]}")
        csv.write_text("\n".join(lines), encoding="utf-8")
        s = bars.import_csv(self.ws, csv, symbol="ETH")
        self.assertEqual((s.rows, s.timeframe, s.symbol), (30, "1h", "ETH"))
        panel_cache = Path(self.ws.data_dir) / "strategy_panel" / "bars" / "x_BTC_1h.json"
        panel_cache.parent.mkdir(parents=True)
        panel_cache.write_text(json.dumps({"exchange": "x", "symbol": "BTC", "timeframe": "1h",
                                           "bars": walk(5, 3_600_000)}), encoding="utf-8")
        ids = [b.id for b in bars.bar_sets(self.ws)]
        self.assertIn(s.id, ids)
        self.assertIn("panel:x_BTC_1h", ids)
        with self.assertRaises(ValueError):
            bars.parse_csv("a,b\n1,2\n")


class NotebookTest(Workspace):

    def test_files_layouts_and_repair(self):
        p = notebook.create(self.ws, "BTC grid", "Crypto/BTC")
        p2 = notebook.create(self.ws, "BTC grid", "Crypto/BTC")
        self.assertEqual(p2.stem, "BTC grid 2")
        folders, files = notebook.listing(self.ws)
        self.assertIn("Crypto/BTC", folders)
        self.assertEqual(sorted(e.rel for e in files), ["Crypto/BTC/BTC grid",
                                                         "Crypto/BTC/BTC grid 2"])
        doc = notebook.load(p)
        for layout, n in notebook.LAYOUTS.items():
            notebook.set_layout(doc, layout)
            self.assertEqual(len(doc["blocks"]), n)
        notebook.set_layout(doc, "single")
        notebook.set_layout(doc, "grid")
        self.assertEqual([b["view"] for b in doc["blocks"]][0], "equity")
        bad = dict(doc, layout="nope", blocks=[{"view": "x"}])
        fixed = notebook.check(bad)
        self.assertEqual(fixed["layout"], "top_two")
        self.assertEqual([b["view"] for b in fixed["blocks"]], ["empty", "empty", "empty"])
        with self.assertRaises(ValueError):
            notebook.path_of(self.ws, "../../escape")
        gone = notebook.remove(self.ws, p2)
        self.assertTrue(gone.is_file())
        self.assertEqual(len(notebook.listing(self.ws)[1]), 1)


class ActionsAndPanelTest(Workspace):

    def ctx(self):
        p = notebook.create(self.ws, "t")
        changed = []
        return actions.Context(self.ws, notebook.load(p), p,
                               changed=lambda: changed.append(1)), changed

    def test_every_action_has_a_valid_schema(self):
        for t in actions.tools_for_claude():
            s = t["input_schema"]
            self.assertEqual(s["type"], "object")
            self.assertFalse(s["additionalProperties"])
            self.assertTrue(set(s["required"]) <= set(s["properties"]), t["name"])
            self.assertTrue(t["description"])
        ctx, _ = self.ctx()
        self.assertEqual(actions.run("get_state", {"x": 1}, ctx)["status"], "error")
        self.assertEqual(actions.run("nope", {}, ctx)["status"], "error")

    def test_backtest_layout_notes_and_back_to_the_panel(self):
        s = self.bar_set()
        ctx, changed = self.ctx()
        out = actions.run("run_backtest", {
            "template": "grid_ladder", "bars": s.id,
            "inputs": {"ORDER_SIZE_UNITS": 0.5, "MAX_DAILY_LOSS_USD": 200,
                       "MAX_POSITION_UNITS": 2, "STEP_BPS": 30},
            "sweep": {"LEVELS": [2, 4]}}, ctx)
        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(len(out["sweep_best"]), 2)
        self.assertTrue(changed)
        self.assertIn("sweep", [b["view"] for b in ctx.doc["blocks"]])
        self.assertNotIn("curve", json.dumps(out))               # no bulky data to Claude
        st = actions.run("get_state", {}, ctx)
        self.assertEqual(st["shown_run"]["template"], "grid_ladder")
        self.assertEqual(actions.run("set_layout", {"layout": "grid", "views": [
            "price", "equity", "results", "notes"]}, ctx)["blocks"],
            ["price", "equity", "results", "notes"])
        actions.run("write_notes", {"markdown": "# found"}, ctx)
        self.assertEqual(notebook.load(ctx.path)["notes"], "# found")
        # back to the Strategy Panel: the template copied, the run's values a preset
        out = actions.run("to_strategy_panel", {"preset": "grid_test"}, ctx)
        self.assertEqual(out["status"], "ok", out)
        self.assertTrue(out["copied"])
        pkg = Path(out["package"])
        self.assertEqual(pkg, library.packages_dir(self.ws) / "grid_ladder")
        p = presets.find(self.ws, "grid_ladder", "grid_test")
        self.assertIsNotNone(p)
        self.assertEqual(p.inputs["STEP_BPS"], 30)
        self.assertEqual(p.inputs["MAX_POSITION_UNITS"], 2)
        self.assertEqual(p.market, {"exchange": "hyperliquid", "symbol": "TEST/USDC:USDC"})
        values, warnings = presets.check_inputs(p, ct.load_manifest(pkg),
                                                library.engine_specs())
        self.assertEqual(warnings, [])
        self.assertEqual(values["ORDER_SIZE_UNITS"], 0.5)
        # the panel's package is now the template the backtester finds (one code)
        self.assertEqual(library.find(self.ws, "grid_ladder").source, "package")
        out = actions.run("to_strategy_panel", {"preset": "grid_test"}, ctx)
        self.assertEqual(out["status"], "error")                 # a taken name: never replaced


class FakeClaude:
    """messages.create answers from a script: tool calls, then a reply."""

    def __init__(self, turns) -> None:
        self.turns = list(turns)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.requests.append(json.loads(json.dumps(kw["messages"], default=str)))
        blocks = self.turns.pop(0)
        content = []
        for b in blocks:
            if "tool" in b:
                content.append(SimpleNamespace(type="tool_use", id=b["id"], name=b["tool"],
                                               input=b.get("input", {}),
                                               model_dump=lambda mode=None, exclude_none=None,
                                               b=b: {"type": "tool_use", "id": b["id"],
                                                     "name": b["tool"],
                                                     "input": b.get("input", {})}))
            else:
                content.append(SimpleNamespace(type="text", text=b["text"],
                                               model_dump=lambda mode=None, exclude_none=None,
                                               b=b: {"type": "text", "text": b["text"]}))
        stop = "tool_use" if any("tool" in b for b in blocks) else "end_turn"
        return SimpleNamespace(content=content, stop_reason=stop)


class AgentTest(Workspace):

    def test_a_turn_runs_the_tools_and_keeps_the_conversation(self):
        s = self.bar_set()
        p = notebook.create(self.ws, "chat")
        ctx = actions.Context(self.ws, notebook.load(p), p)
        fake = FakeClaude([
            [{"text": "Running it."}, {"tool": "run_backtest", "id": "t1", "input": {
                "template": "bollinger_reversion", "bars": s.id,
                "inputs": {"ORDER_SIZE_UNITS": 1, "MAX_POSITION_UNITS": 1,
                           "MAX_DAILY_LOSS_USD": 100}}}],
            [{"text": "Net is shown in the results block."}]])
        steps = []
        reply = agent.run_turn(ctx, "backtest bollinger please sk-ant-abcdefghijklmnop",
                               say=lambda r, t: steps.append((r, t)), client=fake, block=2)
        self.assertEqual(reply, "Net is shown in the results block.")
        self.assertEqual(len(ctx.doc["runs"]), 1)
        msgs = ctx.doc["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user", "assistant"])
        self.assertIn("[Selected block 2:", msgs[0]["content"])
        self.assertNotIn("sk-ant-abcdefghijklmnop", json.dumps(fake.requests))
        result = json.loads(msgs[2]["content"][0]["content"])
        self.assertEqual(result["status"], "ok")
        self.assertTrue(any(r == "step" for r, _t in steps))
        # a turn cut off mid-tool is repaired before the next one
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": "z",
                                                       "name": "get_state", "input": {}}]})
        self.assertEqual(agent.repair(msgs), 1)
        self.assertEqual(msgs[-1]["content"][0]["tool_use_id"], "z")


MOMENTUM = """from atjte.sdk.single_exchange import SingleExchangeBot, setting

LOOKBACK = setting("LOOKBACK")
SIZE = setting("ORDER_SIZE_UNITS")


class MomentumBot(SingleExchangeBot):
    closes = None

    def quotes(self):
        mid = self.mid()
        if mid is None:
            return []
        if self.closes is None:
            self.closes = []
        self.closes.append(mid)
        self.closes = self.closes[-LOOKBACK:]
        if len(self.closes) < LOOKBACK:
            return []
        pos = self.position()
        if mid > self.closes[0] and pos <= 0:
            return [self.quote("buy", self.best_bid(), SIZE)]
        if mid < self.closes[0] and pos > 0:
            return [self.quote("sell", self.best_ask(), pos, purpose="exit")]
        return []
"""
MOMENTUM_INPUTS = [
    {"name": "LOOKBACK", "label": "Lookback (bars)", "type": "integer", "default": 20, "min": 2},
    {"name": "ORDER_SIZE_UNITS", "label": "Size", "type": "number", "required": True,
     "min": 0, "size": True}]


class AuthoringTest(Workspace):

    def test_the_code_check(self):
        from atjte.backtester.template_author import check_code
        base = "from atjte.sdk.single_exchange import SingleExchangeBot\n"
        ok = base + "class A(SingleExchangeBot):\n    def quotes(self):\n        return []\n"
        self.assertEqual(check_code(ok), ("A", []))
        for bad, why in (("import os\n" + ok, "import os"),
                         (ok + "x = open('f')\n", "open"),
                         (ok + "y = getattr(A, 'q')\n", "getattr"),
                         (ok + "z = A.__subclasses__()\n", "__subclasses__"),
                         (ok + ok.replace("class A", "class B").replace(base, ""), "2 Single"),
                         (base + "class A(SingleExchangeBot):\n    pass\n", "no quotes"),
                         ("def f(:\n", "syntax")):
            _cls, problems = check_code(bad)
            self.assertTrue(any(why in p for p in problems), (why, problems))

    def ctx(self):
        p = notebook.create(self.ws, "authoring")
        return actions.Context(self.ws, notebook.load(p), p)

    def test_create_a_template_then_a_strategy(self):
        ctx = self.ctx()
        out = actions.run("create_template", {
            "name": "momentum_test", "label": "Momentum test",
            "description": "Buys a rising market, sells when it turns.",
            "inputs": MOMENTUM_INPUTS, "code": MOMENTUM,
            "test_inputs": {"ORDER_SIZE_UNITS": 1, "MAX_POSITION_UNITS": 2,
                            "MAX_DAILY_LOSS_USD": 1000}}, ctx)
        self.assertEqual(out["status"], "ok", out)
        pkg = library.packages_dir(self.ws) / "momentum_test"
        m = ct.load_manifest(pkg)
        self.assertEqual(m.metadata.author, "Lambda (AI)")
        self.assertIn("ai-generated", m.metadata.tags)
        self.assertEqual({i.name for i in m.inputs if i.required},
                         {"ORDER_SIZE_UNITS", "MAX_POSITION_UNITS", "MAX_DAILY_LOSS_USD"})
        self.assertGreater(out["smoke_test"]["fills"], 0)
        self.assertEqual(library.find(self.ws, "momentum_test").source, "package")
        self.assertEqual(ctx.doc["code_template"], "momentum_test")
        self.assertIn("code", [b["view"] for b in ctx.doc["blocks"]])
        staging = Path(self.ws.data_dir) / "backtester" / "staging"
        self.assertEqual(list(staging.iterdir()), [])
        # never twice the same name
        again = actions.run("create_template", {
            "name": "momentum_test", "label": "x", "description": "x", "inputs": [],
            "code": MOMENTUM}, ctx)
        self.assertEqual(again["status"], "error")
        self.assertIn("new name", again["message"])
        # a strategy of it on the panel: DRY RUN, no gateway
        out = actions.run("create_strategy", {
            "name": "momentum_btc", "template": "momentum_test",
            "inputs": {"ORDER_SIZE_UNITS": 0.5, "MAX_POSITION_UNITS": 1,
                       "MAX_DAILY_LOSS_USD": 100}}, ctx)
        self.assertEqual(out["status"], "ok", out)
        self.assertTrue(out["dry_run"])
        project = Path(self.ws.strategies_dir) / out["strategy"]
        settings = (project / "project_settings.py").read_text(encoding="utf-8")
        self.assertNotIn("LIVE_TRADING = True", settings)
        self.assertIn("VENUE_CLIENT = ''", settings)                 # no gateway
        from atjte import presets
        self.assertIsNotNone(presets.find(self.ws, "momentum_test", "momentum_btc"))

    def test_a_template_that_fails_writes_nothing(self):
        ctx = self.ctx()
        broken = MOMENTUM.replace("return []\n        pos", "return [1 / 0]\n        pos")
        out = actions.run("create_template", {
            "name": "broken_test", "label": "Broken", "description": "raises",
            "inputs": MOMENTUM_INPUTS, "code": broken}, ctx)
        self.assertEqual(out["status"], "error")
        self.assertIn("raised", out["message"])
        self.assertFalse((library.packages_dir(self.ws) / "broken_test").exists())
        out = actions.run("create_template", {
            "name": "evil_test", "label": "Evil", "description": "x", "inputs": [],
            "code": "import os\n" + MOMENTUM}, ctx)
        self.assertEqual(out["status"], "error")
        self.assertIn("import os", out["message"])


class AppsTest(Workspace):

    def setUp(self) -> None:
        super().setUp()
        self._bt = os.environ.get("ATJTE_BACKTESTER")
        os.environ["ATJTE_BACKTESTER"] = "1"             # these test it switched ON

    def tearDown(self) -> None:
        if self._bt is None:
            os.environ.pop("ATJTE_BACKTESTER", None)
        else:
            os.environ["ATJTE_BACKTESTER"] = self._bt
        super().tearDown()

    def test_off_by_default(self):
        from atjte.panel import apps
        os.environ.pop("ATJTE_BACKTESTER")
        self.assertFalse(apps.enabled("backtester"))       # not in the dropdown
        self.assertNotIn("backtester", [k for k in apps.APPS if apps.enabled(k)])
        calls = []
        apps.switch(SimpleNamespace(exit=calls.append, open_url=calls.append), "backtester")
        self.assertEqual(calls, [])
        from atjte import cli
        self.assertEqual(cli.main(["backtest", "--list"]), 2)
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
        self.assertIn("/", paths)
        self.assertNotIn("/backtester", paths)
        os.environ["ATJTE_BACKTESTER"] = "1"
        self.assertTrue(apps.enabled("backtester"))

    def test_the_switch(self):
        from atjte.panel import apps
        calls = []
        fake = SimpleNamespace(exit=lambda r: calls.append(("exit", r)),
                               open_url=lambda u, new_tab=True: calls.append(("url", u, new_tab)))
        old = os.environ.pop("TEXTUAL_DRIVER", None)
        try:
            apps.switch(fake, "backtester")
            os.environ["TEXTUAL_DRIVER"] = "textual.drivers.web_driver:WebDriver"
            apps.switch(fake, "panel")
            apps.switch(fake, "nope")
        finally:
            os.environ.pop("TEXTUAL_DRIVER", None)
            if old is not None:
                os.environ["TEXTUAL_DRIVER"] = old
        self.assertEqual(calls, [("exit", ("switch", "backtester")), ("url", "/", False)])
        self.assertEqual(apps.app_class("backtester").__name__, "BacktesterApp")
        self.assertEqual(apps.app_class("panel").__name__, "StrategyPanelApp")

    def test_one_server_serves_both(self):
        try:
            from atjte.panel import web
        except ImportError:
            self.skipTest("textual-serve not installed")
        server = web.make_server(self.ws, 8099)

        async def routes():
            app = await server._make_app()
            return {r.resource.canonical for r in app.router.routes()
                    if r.resource is not None}
        paths = asyncio.run(routes())
        self.assertTrue({"/", "/ws", "/backtester", "/ws/backtester"} <= paths, paths)



class FileMenuTest(Workspace):

    def test_rename_and_delete_on_disk(self):
        a = notebook.create(self.ws, "Backtest")
        b = notebook.create(self.ws, "Gold", "Metals")
        taken = notebook.create(self.ws, "Gold")
        with self.assertRaises(ValueError):                      # the name is taken there
            notebook.rename(self.ws, taken, "Backtest")
        a2 = notebook.rename(self.ws, a, "BTC grid")
        self.assertEqual((a2.name, notebook.load(a2)["title"]), ("BTC grid.json", "BTC grid"))
        self.assertFalse(a.exists())
        m2 = notebook.rename_folder(self.ws, "Metals", "Commodities")
        self.assertTrue((m2 / b.name).is_file())
        gone = notebook.remove_folder(self.ws, "Commodities")
        self.assertTrue((gone / b.name).is_file())
        folders, files = notebook.listing(self.ws)
        self.assertNotIn("Commodities", folders)
        with self.assertRaises(ValueError):
            notebook.folder_path(self.ws, "../outside")

    def test_the_right_click_menu(self):
        try:
            from atjte.backtester.app import BacktesterApp
            from atjte.panel.edit_screen import PopupMenu, TextScreen
        except ImportError:
            self.skipTest("textual not installed")
        p = notebook.create(self.ws, "Backtest 3")

        async def go():
            app = BacktesterApp(self.ws)
            async with app.run_test(size=(160, 45)) as pilot:
                await pilot.pause(0.8)
                tree = app.query_one("#file-tree")
                line = next(i for i in range(10)
                            if (n := tree.get_node_at_line(i)) and n.data
                            and n.data[0] == "file")
                await pilot.click("#file-tree", offset=(4, line), button=3)
                await pilot.pause(0.3)
                menu = app.screen.query_one(PopupMenu)
                self.assertEqual([i for i, _l in menu._menu_items], ["rename", "remove"])
                menu.close("rename")
                await pilot.pause(0.3)
                self.assertTrue(len(app.screen.query(TextScreen)))
                app.screen.query_one(TextScreen).dismiss("Silver run")
                await pilot.pause(0.3)
                renamed = p.with_name("Silver run.json")
                self.assertTrue(renamed.is_file())
                self.assertEqual(app.cur.path, renamed)            # the open tab follows
                self.assertEqual(app.cur.doc["title"], "Silver run")
                # Delete from the keyboard: asked in a menu, then moved away
                tree.focus()
                await pilot.press("delete")
                await pilot.pause(0.3)
                menu = app.screen.query_one(PopupMenu)
                self.assertEqual(menu.highlighted, 3)              # Cancel first
                menu.close("remove")
                await pilot.pause(0.3)
                self.assertFalse(renamed.exists())
                self.assertEqual(app.docs, [])
                self.assertTrue(any((notebook.root(self.ws) / "_removed").iterdir()))
        asyncio.run(go())

class AppTest(Workspace):

    def test_the_app_headless(self):
        try:
            from atjte.backtester.app import Block, BacktesterApp
        except ImportError:
            self.skipTest("textual not installed")
        s = self.bar_set()
        p = notebook.create(self.ws, "headless")
        ctx = actions.Context(self.ws, notebook.load(p), p)
        actions.backtest(ctx, "grid_ladder", {"ORDER_SIZE_UNITS": 1, "MAX_POSITION_UNITS": 3,
                                              "MAX_DAILY_LOSS_USD": 100}, s.id, {},
                         {"LEVELS": [2, 3]})

        async def go():
            app = BacktesterApp(self.ws)
            async with app.run_test(size=(180, 50)) as pilot:
                await pilot.pause(0.8)
                self.assertEqual(len(app.docs), 1)
                self.assertEqual(len(list(app.query(Block))), 3)       # top_two
                for layout, n in notebook.LAYOUTS.items():
                    app.action_layout(layout)
                    await pilot.pause(0.4)
                    self.assertEqual(len(list(app.query(Block))), n, layout)
                for view in notebook.VIEWS:
                    app.action_block_view(0, view)
                    await pilot.pause(0.05)
                    body = str(app.query_one("#blk-body-0").render())
                    self.assertNotIn("could not draw", body, view)
                app.select_block(1)
                self.assertTrue(app.query_one("#blk-1").has_class("-selected"))
                await pilot.press("2")
                await pilot.pause(0.3)
                names = []
                stack = [app.query_one("#t-tpl").root]
                while stack:
                    n = stack.pop()
                    names += [c.data for c in n.children if isinstance(c.data, str)]
                    stack += list(n.children)
                self.assertTrue({"bollinger_reversion", "grid_ladder", "mid_maker"} <= set(names))
                self.assertIn("Highlight a template", str(app.query_one("#tp-text").render()))
                await pilot.press("3")
                await pilot.pause(0.3)
                self.assertEqual(app.query_one("#t-bars").row_count, 1)
                app.action_new_file()
                await pilot.pause(0.3)
                self.assertEqual(len(app.docs), 2)
                app.action_close_tab(-1)
                self.assertEqual(len(app.docs), 1)
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
