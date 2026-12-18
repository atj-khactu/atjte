"""The futures_grid sample package: the grid hedged on an IBKR future (MES).

It installs and passes the run check on a project whose hedge client is the
IBKR gateway's hedge side; its orders, run in a subprocess the way the
runtime binds a strategy, sit around GRID_CENTER minus the carry, keep the
centre until the daily update and drop entries near expiry; the gateway
block its docstring shows parses.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from atjte import custom_types as C
from atjte import settings_io
from atjte import templates as T
from atjte import workspace as ws
from atjte.gateways.ibkr import config as ibcfg

SAMPLE = Path(C.__file__).resolve().parent / "samples" / "strategy_types" / "futures_grid"

#: calls orders() of the installed type with a stand-in position, MES price and clock
PROBE = textwrap.dedent('''
    import json, sys
    from datetime import datetime, timezone
    from pathlib import Path
    from atjte import runtime, custom_types as C
    runtime.bind_strategy(Path(sys.argv[1]))
    _m, mod = C.load_entry("futures_grid")
    B = mod.FuturesGridBot
    bot = object.__new__(B)
    bot.expiry = mod.expiry_moment(mod.CARRY_EXPIRY)
    bot.centre = bot.centre_ref = bot.centre_days = bot.centre_next = None
    st = {"pos": 0.0, "ref": 7252.6, "t": datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)}
    B.ref_mid = property(lambda s: st["ref"])
    B.position = lambda s: st["pos"]
    B.min_order_size = lambda s: 0.001
    B.log_once = lambda s, k, msg: None
    B.now = staticmethod(lambda: st["t"])
    out = {}
    def snap(tag):
        out[tag] = [[o.side, o.purpose, round(o.level, 2), o.size] for o in bot.orders()]
    snap("flat")
    st["pos"] = 5.0; snap("long5")
    st["pos"] = -10.0; snap("short10")
    st["ref"] = 7400.0; snap("moved")
    st["t"] = datetime(2026, 12, 19, 0, 6, tzinfo=timezone.utc); snap("updated")
    st["t"] = datetime(2027, 3, 17, 12, 0, tzinfo=timezone.utc); st["pos"] = 5.0
    snap("expiry")
    out["state"] = bot.state()
    print("PROBE" + json.dumps(out))
''')


class FuturesGridSampleTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.w = ws.ensure(Path(self._td.name) / "ws")
        m = C.install(SAMPLE, self.w).manifest
        self.manifest = m
        proj = self.w.strategies_dir / "sp500_mes"
        proj.mkdir(parents=True)
        shutil.copyfile(T.project_settings_template("arb"), proj / "project_settings.py")
        settings_io.write_settings(proj / "project_settings.py", {
            "EXCHANGE_ID": "'hyperliquid'", "SYMBOL_VENUE": "'XYZ-SP500/USDC:USDC'",
            "SYMBOL_MT5": "'MES202703'", "UNIT_LABEL": "'SP500'"})
        with open(proj / "project_settings.py", "a", encoding="utf-8") as f:
            f.write("\nMT5_CLIENT = 'atjte.clients.gateway.IbkrHedgeGatewayClient'\n"
                    "MT5_CLIENT_OPTIONS = {'gateway_port': 5662}\n")
        self.d = C.write_strategy_folder(m, proj / "strategies" / "futures_grid")
        shutil.copyfile(self.d / "strategy_settings_template.py",
                        self.d / "strategy_settings.py")
        self.env = {**os.environ, ws.ENV_HOME: str(self.w.root), "PYTHONIOENCODING": "utf-8"}

    def tearDown(self):
        self._td.cleanup()

    def _size(self):
        settings_io.write_settings(self.d / "strategy_settings.py", {
            "GRID_LEVEL_UNITS": "5.0", "MAX_POSITION_UNITS": "10.0",
            "MAX_SHORT_UNITS": "10.0"})

    def test_manifest(self):
        m = self.manifest
        self.assertEqual(m.base, "cross_exchange")
        self.assertEqual(m.legs["hedge"]["platform"], "ibkr")
        self.assertEqual(m.legs["hedge"]["symbol"], "MES202703")
        self.assertEqual(m.legs["venue"]["symbol"], "XYZ-SP500/USDC:USDC")
        self.assertEqual(set(m.size_settings),
                         {"GRID_LEVEL_UNITS", "MAX_POSITION_UNITS", "MAX_SHORT_UNITS"})

    def test_check_with_the_ibkr_hedge(self):
        cmd = [sys.executable, "-m", "atjte", "bot", str(self.d), "--check"]
        r = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout[-1000:])
        self.assertIn("GRID_LEVEL_UNITS: required", r.stderr)
        self._size()
        r = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        rep = json.loads(r.stdout[r.stdout.index("{"):])
        self.assertEqual(rep["type"], "custom:futures_grid")
        self.assertEqual(rep["SYMBOL_MT5"], "MES202703")
        self.assertFalse(rep["LIVE_TRADING"])

    def test_orders(self):
        self._size()
        r = subprocess.run([sys.executable, "-c", PROBE, str(self.d)], capture_output=True,
                           text=True, env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = json.loads(r.stdout[r.stdout.index("PROBE") + 5:])
        # centre = 0 − 7252.6 × 3.7 % × 91.1 d / 365 = −66.98; first levels ±2, then ±3
        self.assertEqual(out["flat"], [["buy", "entry", -68.98, 5.0], ["buy", "entry", -69.98, 5.0],
                                       ["sell", "entry", -64.98, 5.0],
                                       ["sell", "entry", -63.98, 5.0]])
        # long one level: its take-profit 3 above the entry, the next buy below
        self.assertEqual(out["long5"], [["sell", "exit", -65.98, 5.0],
                                        ["buy", "entry", -69.98, 5.0]])
        # short at the cap: both covers, no new sell
        self.assertEqual(out["short10"], [["buy", "exit", -67.98, 5.0],
                                          ["buy", "exit", -66.98, 5.0]])
        self.assertEqual(out["moved"], out["short10"])        # same day: the centre is kept
        self.assertEqual(out["updated"][0], ["buy", "exit", -68.96, 5.0])   # 00:05 UTC: re-set
        self.assertEqual(out["expiry"], [["sell", "exit", -0.58, 5.0]])     # exits only
        self.assertFalse(out["state"]["entries"])

    def test_docstring_hedge_block_parses(self):
        h = ibcfg.parse_hedge(
            {"listen_port": 5662, "account": "main", "fill_timeout_s": 10,
             "symbols": [{"sec_type": "FUT", "symbol": "MES", "exchange": "CME",
                          "expiry": "202703"}],
             "quote_source": {"gateway": "db_cme", "symbols": {"MES202703": "MESH7"}}},
            network="live", accounts=["main"], listen_port=5661)
        self.assertEqual([s.name for s in h.symbols], ["MES202703"])
        self.assertEqual(h.quote_symbols, {"MES202703": "MESH7"})
        src = (SAMPLE / "futures_grid.py").read_text(encoding="utf-8")
        self.assertIn('"expiry": "202703"', src)
        self.assertIn("SYMBOL_MT5 = 'MES202703'", src)


if __name__ == "__main__":
    unittest.main()
