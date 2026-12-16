"""atjte.custom_types — imported strategy types: the manifest, input
validation, the type library (install / replace / zip), the settings
template, and a real ``python -m atjte bot <dir> --check`` of the sample
Cross-Exchange type in a subprocess (refused while a required input is
unset, then resolved).

    .venv\\Scripts\\python.exe atjte\\tests\\test_custom_types.py
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from atjte import custom_types as C
from atjte import settings_io
from atjte import templates as T
from atjte import workspace as ws
from atjte.literals import read_literals

SAMPLE = Path(C.__file__).resolve().parent / "samples" / "strategy_types" / "spread_band"


def _raw() -> dict:
    return json.loads((SAMPLE / C.MANIFEST).read_text(encoding="utf-8"))


class ManifestTests(unittest.TestCase):
    def test_sample_parses(self):
        m = C.load_manifest(SAMPLE)
        self.assertEqual(m.name, "spread_band")
        self.assertEqual(m.engine, "arb")
        self.assertEqual(m.legs["venue"]["exchange"], "hyperliquid")
        self.assertEqual(m.legs["hedge"]["platform"], "mt5")
        self.assertIn("ORDER_SIZE_UNITS", m.size_settings)
        self.assertNotIn("WARMUP_LOG", [i.name for i in m.exposed])

    def _bad(self, mutate, needle):
        raw = _raw()
        mutate(raw)
        with self.assertRaises(C.ManifestError) as cm:
            C.parse_manifest(raw)
        self.assertIn(needle, str(cm.exception))

    def test_refusals(self):
        self._bad(lambda r: r.update(format="x"), "not a strategy type manifest")
        self._bad(lambda r: r.update(name="Bad-Name"), "lower-case")
        self._bad(lambda r: r.update(base="triangle"), "base")
        self._bad(lambda r: r["legs"].pop("hedge"), "legs.hedge is missing")
        self._bad(lambda r: r["legs"]["venue"].update(exchange="nowhere"), "not a supported")
        self._bad(lambda r: r["legs"]["hedge"].update(platform="fax"), "platform")
        self._bad(lambda r: r["inputs"].append({"name": "LIVE_TRADING", "type": "boolean",
                                                "default": False}), "cannot be an input")
        self._bad(lambda r: r["inputs"].append({"name": "X", "type": "number"}),
                  "give a default")
        self._bad(lambda r: r["inputs"].append({"name": "X", "type": "number",
                                                "required": True, "exposed": False}),
                  "must be exposed")
        self._bad(lambda r: r["inputs"].append({"name": "X", "type": "number",
                                                "default": -1, "min": 0}), "at least 0")
        self._bad(lambda r: r["inputs"].append(copy.deepcopy(r["inputs"][0])), "twice")

    def test_single_exchange_has_one_leg(self):
        raw = _raw()
        raw["base"] = "single_exchange"
        self._bad(lambda r: r.update(base="single_exchange"), "not hedge")
        raw["legs"].pop("hedge")
        self.assertEqual(C.parse_manifest(raw).engine, "single")


class InputTests(unittest.TestCase):
    def test_types(self):
        I = C.Input
        self.assertIsNone(C.input_error(I("A", "integer", minimum=1), 3))
        self.assertIn("whole", C.input_error(I("A", "integer"), 2.5))
        self.assertIn("at most", C.input_error(I("A", "number", maximum=1), 2))
        self.assertIn("True or False", C.input_error(I("A", "boolean"), 1))
        self.assertIsNone(C.input_error(I("A", "choice", choices=("a", "b")), "b"))
        self.assertIn("one of", C.input_error(I("A", "choice", choices=("a",)), "z"))
        self.assertIsNone(C.input_error(I("A", "date"), "2026-12-09"))
        self.assertIn("date", C.input_error(I("A", "date"), "09/12/2026"))
        self.assertIsNone(C.input_error(I("A", "time"), "16:30"))
        self.assertIn("time", C.input_error(I("A", "time"), "25:00"))
        self.assertIsNone(C.input_error(I("A", "number_list", minimum=0), [1, 2.5]))
        self.assertIn("every number", C.input_error(I("A", "number_list", minimum=0), [-1]))
        self.assertIsNone(C.input_error(I("A", "number", optional=True), None))
        self.assertIn("required", C.input_error(I("A", "number", required=True), None))

    def test_check_values(self):
        m = C.load_manifest(SAMPLE)
        errs = C.check_values(m, {"ORDER_SIZE_UNITS": None})
        self.assertTrue(any(e.startswith("ORDER_SIZE_UNITS: required") for e in errs))
        self.assertTrue(any(e.startswith("MAX_POSITION_UNITS: required") for e in errs))
        self.assertEqual(C.check_values(m, {"ORDER_SIZE_UNITS": 1.0,
                                            "MAX_POSITION_UNITS": 2.0}), [])
        self.assertTrue(C.check_values(m, {"ORDER_SIZE_UNITS": 1.0,
                                           "MAX_POSITION_UNITS": 2.0, "SIDES": "up"}))


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = ws.ensure(Path(self._td.name) / "ws")

    def tearDown(self):
        self._td.cleanup()

    def test_install_list_replace(self):
        t = C.install(SAMPLE, self.ws)
        self.assertTrue((t.path / "spread_band.py").is_file())
        self.assertEqual(t.code_hash, C.code_hash(SAMPLE))
        self.assertIn("spread_band", C.installed(self.ws))
        with self.assertRaises(C.ManifestError):
            C.install(SAMPLE, self.ws)
        C.install(SAMPLE, self.ws, replace=True)
        self.assertTrue((self.ws.types_dir / "spread_band.previous").is_dir())
        self.assertEqual(set(C.installed(self.ws)), {"spread_band"})

    def test_zip_of_the_folder(self):
        z = Path(self._td.name) / "pkg.zip"
        with zipfile.ZipFile(z, "w") as f:
            for p in SAMPLE.iterdir():
                if p.is_file():
                    f.write(p, f"spread_band/{p.name}")
        t = C.install(z, self.ws)
        self.assertEqual(t.code_hash, C.code_hash(SAMPLE))

    def test_syntax_error_refused(self):
        bad = Path(self._td.name) / "bad"
        shutil.copytree(SAMPLE, bad)
        (bad / "spread_band.py").write_text("def broken(:\n", encoding="utf-8")
        with self.assertRaises(C.ManifestError) as cm:
            C.install(bad, self.ws)
        self.assertIn("line 1", str(cm.exception))
        self.assertFalse((self.ws.types_dir / "spread_band").exists())

    def test_settings_template(self):
        m = C.load_manifest(SAMPLE)
        d = C.write_strategy_folder(m, Path(self._td.name) / "s" / "spread_band",
                                    {"ORDER_SIZE_UNITS": 0.5})
        lit = read_literals(d / "strategy_settings_template.py")
        self.assertEqual(lit["STRATEGY_TYPE"], "custom:spread_band")
        self.assertIs(lit["LIVE_TRADING"], False)
        self.assertEqual(lit["ORDER_SIZE_UNITS"], 0.5)
        self.assertIsNone(lit["MAX_POSITION_UNITS"])
        self.assertEqual(lit["SIDES"], "both")
        self.assertTrue(T.is_shim((d / "spread_band.py").read_text(encoding="utf-8")))


class RunCheckTests(unittest.TestCase):
    def test_check_refuses_then_resolves(self):
        with tempfile.TemporaryDirectory() as td:
            w = ws.ensure(Path(td) / "ws")
            m = C.install(SAMPLE, w).manifest
            proj = w.strategies_dir / "custom_proj"
            proj.mkdir(parents=True)
            shutil.copyfile(T.project_settings_template("arb"), proj / "project_settings.py")
            settings_io.write_settings(proj / "project_settings.py", {
                "EXCHANGE_ID": "'hyperliquid'", "SYMBOL_VENUE": "'XYZ-SP500/USDC:USDC'",
                "SYMBOL_MT5": "'US500'", "UNIT_LABEL": "'index'"})
            d = C.write_strategy_folder(m, proj / "strategies" / "spread_band")
            env = {**os.environ, ws.ENV_HOME: str(w.root)}
            cmd = [sys.executable, "-m", "atjte", "bot", str(d), "--check"]
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 2, r.stdout[-1000:])
            self.assertIn("ORDER_SIZE_UNITS: required", r.stderr)
            settings_io.write_settings(d / "strategy_settings.py", {
                "ORDER_SIZE_UNITS": "1.0", "MAX_POSITION_UNITS": "3.0"})
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            rep = json.loads(r.stdout[r.stdout.index("{"):])
            self.assertEqual(rep["type"], "custom:spread_band")
            self.assertEqual(rep["custom"]["base"], "cross_exchange")
            self.assertEqual(rep["SYMBOL_MT5"], "US500")
            self.assertFalse(rep["LIVE_TRADING"])

    def test_single_exchange_check(self):
        """A Single-Exchange type on the single engine: refused until its
        required inputs are set, then resolved with no hedge leg; refused on
        an arb project."""
        sample = SAMPLE.parent / "mid_maker"
        with tempfile.TemporaryDirectory() as td:
            w = ws.ensure(Path(td) / "ws")
            m = C.install(sample, w).manifest
            self.assertEqual(m.engine, "single")
            proj = w.strategies_dir / "single_proj"
            proj.mkdir(parents=True)
            shutil.copyfile(T.project_settings_template("single"), proj / "project_settings.py")
            settings_io.write_settings(proj / "project_settings.py", {
                "EXCHANGE_ID": "'hyperliquid'", "SYMBOL_VENUE": "'BTC/USDC:USDC'"})
            d = C.write_strategy_folder(m, proj / "strategies" / "mid_maker")
            env = {**os.environ, ws.ENV_HOME: str(w.root)}
            cmd = [sys.executable, "-m", "atjte", "bot", str(d), "--check"]
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 2, r.stdout[-1000:])
            self.assertIn("ORDER_SIZE_UNITS: required", r.stderr)
            settings_io.write_settings(d / "strategy_settings.py", {
                "ORDER_SIZE_UNITS": "0.01", "MAX_POSITION_UNITS": "0.05",
                "MAX_DAILY_LOSS_USD": "50.0"})
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            rep = json.loads(r.stdout[r.stdout.index("{"):])
            self.assertEqual(rep["engine"], "single")
            self.assertEqual(rep["custom"]["base"], "single_exchange")
            self.assertEqual(rep["SYMBOL_VENUE"], "BTC/USDC:USDC")
            self.assertIsNone(rep["SYMBOL_MT5"])
            self.assertFalse(rep["LIVE_TRADING"])
            # the same type in an arb project: refused before any code runs
            arb = w.strategies_dir / "arb_proj"
            arb.mkdir()
            shutil.copyfile(T.project_settings_template("arb"), arb / "project_settings.py")
            d2 = C.write_strategy_folder(m, arb / "strategies" / "mid_maker")
            r = subprocess.run([sys.executable, "-m", "atjte", "bot", str(d2), "--check"],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 2)
            self.assertIn("Single-Exchange", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class WhenTests(unittest.TestCase):
    """An input's ``when``: shown in the settings form only while another
    input holds one of the listed values."""

    def test_parsed_and_applied(self):
        i = C.parse_input({"name": "ENTRY_BPS", "type": "number", "default": 1.0,
                           "when": {"QUOTE_MODE": ["fixed"]}}, "t")
        self.assertTrue(i.shown_for({"QUOTE_MODE": "fixed"}))
        self.assertFalse(i.shown_for({"QUOTE_MODE": "bollinger"}))
        self.assertTrue(i.shown_for({}))                      # not given: shown
        self.assertTrue(C.parse_input({"name": "X", "type": "number", "default": 1}, "t").shown_for({}))

    def test_a_malformed_rule_is_refused(self):
        for bad in ("fixed", {"QUOTE_MODE": "fixed"}, {"QUOTE_MODE": []}):
            with self.assertRaises(C.ManifestError):
                C.parse_input({"name": "X", "type": "number", "default": 1, "when": bad}, "t")

    def test_the_oracle_makers_fields_follow_its_quote_mode(self):
        m = C.load_manifest(Path(C.__file__).resolve().parent / "samples" / "strategy_types"
                            / "oracle_maker")
        by = {i.name: i for i in m.inputs}
        band = {"QUOTE_MODE": "bollinger"}
        self.assertFalse(by["ENTRY_BPS"].shown_for(band))
        self.assertTrue(by["BB_STD_MULT"].shown_for(band))
        self.assertFalse(by["BB_STD_MULT"].shown_for({"QUOTE_MODE": "fixed"}))
        self.assertTrue(by["MAX_FAIR_GAP_BPS"].shown_for(band))
