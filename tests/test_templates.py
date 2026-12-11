"""atjte.templates — what the library ships and how a project is built from it.

    .venv\\Scripts\\python.exe atjte\\tests\\test_templates.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from atjte import templates as T
from atjte.literals import read_literals


class TestEngines(unittest.TestCase):
    def test_files_exist_per_engine(self):
        self.assertEqual(T.ENGINES, ("arb", "gamma", "single"))
        for eng in T.ENGINES:
            self.assertTrue(T.engine_settings_file(eng).is_file(), eng)
            self.assertTrue(T.project_settings_template(eng).is_file(), eng)
        self.assertEqual(T.engine_module_name("arb"), "atjte.engines.arb.arb_bot")
        self.assertEqual(T.engine_module_name("gamma"), "atjte.engines.gamma.gamma_bot")
        # the single-exchange engine's strategies are imported types only
        self.assertEqual(T.engine_module_name("single"),
                         "atjte.engines.single.single_engine")
        self.assertEqual(T.strategy_types("single"), {})
        # the catalogue offers only the engines with a panel dialog
        self.assertEqual(T.LISTED_ENGINES, ("arb",))
        self.assertEqual({t["engine"] for t in T.strategy_types().values()}, {"arb"})
        self.assertIn("gamma_gamma_scalp", T.strategy_types("gamma"))
        with self.assertRaises(ValueError):
            T.engine_dir("futures")

    def test_retired_literals_run_the_one_engine(self):
        for old in ("perp", "spot", "ccxt"):
            self.assertEqual(T.canonical_engine(old), "arb", old)
            self.assertEqual(T.engine_module_name(old), "atjte.engines.arb.arb_bot")
            self.assertEqual(T.engine_settings_file(old), T.engine_settings_file("arb"))
            self.assertEqual(T.engine_dir(old), T.engine_dir("arb"))
        self.assertIsNone(T.canonical_engine("futures"))
        self.assertIsNone(T.canonical_engine(None))

    def test_project_templates_carry_engine_and_identity(self):
        for eng in T.ENGINES:
            lit = read_literals(T.project_settings_template(eng))
            self.assertEqual(lit.get("ENGINE"), eng)
            for name in T.IDENTITY_NAMES[eng]:
                self.assertIn(name, lit, (eng, name))
        self.assertEqual(set(T.IDENTITY_NAMES), set(T.ENGINES))
        self.assertEqual(set(T.ENGINE_VENUES), set(T.ENGINES))

    def test_engine_defaults_hold_no_identity(self):
        lit = read_literals(T.engine_settings_file("arb"))
        for name in (*T.IDENTITY_NAMES["arb"], "SYMBOL_KRAKEN"):
            self.assertNotIn(name, lit)
        for name in ("MARKET_KIND", "UNIT_LABEL", "BASE_INVENTORY_UNITS",
                     "HEDGE_THRESHOLD_UNITS"):
            self.assertIn(name, lit)
        # every platform connection through a gateway: the connectors, and no
        # key role / venue dead man's switch in a bot
        self.assertIn("VENUE_CLIENT", lit)
        self.assertIn("MT5_CLIENT", lit)
        self.assertNotIn("VENUE_ROLE_PREFIX", lit)
        self.assertNotIn("DEAD_MAN_TIMEOUT_S", lit)


class TestTypes(unittest.TestCase):
    def test_listing(self):
        types = T.strategy_types()
        self.assertEqual(set(types), {"grid", "grid_futures", "grid_futures_spot", "bollinger", "bollinger_ladder", "bollinger_ladder_spot", "fixed",
                                      "fixed_entry_exit", "grid_stock",
                                      "bollinger_fair_basis", "bollinger_smooth"})
        self.assertEqual(types["bollinger_fair_basis"]["label"],
                         "Bollinger Ladder - Fair Basis Filter")
        self.assertEqual(types["bollinger_fair_basis"]["dir"], "bollinger_fair_basis_bot")
        self.assertEqual(types["grid_futures"]["kind"], "grid_futures")
        self.assertIn("Grid-futures", types["grid_futures"]["label"])
        self.assertEqual(types["fixed"]["engine"], "arb")
        self.assertEqual(types["fixed"]["kind"], "fixed")
        self.assertEqual(types["fixed_entry_exit"]["dir"], "fixed_entry_exit")
        self.assertEqual(types["fixed_entry_exit"]["entry"], "fixed_entry_exit.py")
        self.assertIn("Fixed entry / exit", types["fixed_entry_exit"]["label"])
        self.assertEqual(types["grid"]["label"], "Grid")          # no engine suffix
        self.assertEqual(types["grid"]["dir"], "grid_bot")
        self.assertEqual(types["grid"]["entry"], "grid_bot.py")
        self.assertTrue(types["bollinger"]["blurb"])
        self.assertTrue(Path(types["grid"]["path"]).is_dir())
        # a retired literal lists the one engine's types
        self.assertEqual(set(T.strategy_types(engine="perp")), set(types))

    def test_type_dir(self):
        self.assertTrue((T.type_dir("arb", "grid_bot") / "strategy_settings_template.py").is_file())
        self.assertEqual(T.type_dir("spot", "grid_bot"), T.type_dir("arb", "grid_bot"))
        with self.assertRaises(LookupError):
            T.type_dir("arb", "ladder_bot")

    def test_listing_never_imports_the_entry_modules(self):
        import sys
        T.strategy_types()
        self.assertNotIn("atjte.strategy_types.arb.grid_bot.grid_bot", sys.modules)
        self.assertNotIn("strategy_settings", sys.modules)


class TestCopy(unittest.TestCase):
    def test_a_preset_is_copied_as_the_folders_template(self):
        types = T.strategy_types()
        self.assertEqual(types["grid_stock"]["preset"], "stock")
        self.assertEqual(types["grid_stock"]["kind"], "grid")
        self.assertIn("stocks", types["grid_stock"]["label"])
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "proj" / "strategies" / "grid_bot"
            T.copy_strategy_type("arb", "grid_bot", dest, preset="stock")
            self.assertEqual(sorted(p.name for p in dest.iterdir()),
                             ["grid_bot.py", "strategy_settings_template.py"])
            self.assertIn("GRID_STEP = '10bps'", (dest / "strategy_settings_template.py")
                          .read_text(encoding="utf-8"))
            with self.assertRaises(LookupError):
                T.copy_strategy_type("arb", "grid_bot", Path(td) / "x", preset="nope")

    def test_shim_and_template_only(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "proj" / "strategies" / "grid_bot"
            out = T.copy_strategy_type("arb", "grid_bot", dest)
            self.assertEqual(out, dest)
            names = sorted(p.name for p in dest.iterdir())
            self.assertEqual(names, ["grid_bot.py", "strategy_settings_template.py"])
            text = (dest / "grid_bot.py").read_text(encoding="utf-8")
            self.assertTrue(T.is_shim(text))
            self.assertIn("run_strategy(Path(__file__).resolve().parent)", text)
            compile(text, "grid_bot.py", "exec")
            # a second copy leaves an edited template alone unless overwrite
            (dest / "strategy_settings_template.py").write_text("X = 1\n", encoding="utf-8")
            T.copy_strategy_type("arb", "grid_bot", dest)
            self.assertEqual((dest / "strategy_settings_template.py").read_text(encoding="utf-8"), "X = 1\n")
            T.copy_strategy_type("arb", "grid_bot", dest, overwrite=True)
            self.assertIn("LIVE_TRADING", (dest / "strategy_settings_template.py").read_text(encoding="utf-8"))

    def test_shim_source_names_the_type(self):
        src = T.shim_source("bollinger_bot", "arb")
        self.assertIn("atjte.strategy_types.arb.bollinger_bot", src)
        # a retired literal names where the type lives NOW
        self.assertIn("atjte.strategy_types.arb.bollinger_bot", T.shim_source("bollinger_bot", "spot"))
        self.assertTrue(T.is_shim(src))
        self.assertFalse(T.is_shim("print('hi')"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
