"""The Bollinger split (2026-11-26): ``bollinger_bot`` = one entry band and
one exit band, ``bollinger_ladder_bot`` = the σ-ladders — dual-mode, no
network:

    .venv\\Scripts\\python.exe atjte\\tests\\arb\\test_bollinger_ladder.py

What it pins: each type's template carries only its own levels (the bands
one no ladder, the ladder one no band, both ladders set); the ladder type
refuses to start without either ladder, before anything else is imported;
the bands module still reads a ladder an older file sets (it keeps trading
it), and a ladder file needs no band.
"""

import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from atjte.literals import read_literals  # noqa: E402

ARB = Path(__file__).resolve().parents[2] / "src" / "atjte" / "strategy_types" / "arb"
LADDER_MOD = "atjte.strategy_types.arb.bollinger_ladder_bot.bollinger_ladder_bot"


class TemplatesTest(unittest.TestCase):
    def test_the_bands_template_has_no_ladder(self):
        v = read_literals(str(ARB / "bollinger_bot" / "strategy_settings_template.py"))
        self.assertIn("BB_STD_MULT", v)
        self.assertIn("BB_EXIT_STD_MULT", v)
        self.assertNotIn("BB_ENTRY_LADDER", v)
        self.assertNotIn("BB_EXIT_LADDER", v)

    def test_the_ladder_template_has_both_ladders_and_no_band(self):
        v = read_literals(str(ARB / "bollinger_ladder_bot" / "strategy_settings_template.py"))
        self.assertEqual(v["STRATEGY_TYPE"], "bollinger_ladder_bot")
        self.assertEqual(v["BB_ENTRY_LADDER"], [(0.5, 1.0), (1.0, 2.0)])
        self.assertEqual(v["BB_EXIT_LADDER"], [(1.0, 0.0)])
        self.assertNotIn("BB_STD_MULT", v)
        self.assertNotIn("BB_EXIT_STD_MULT", v)
        self.assertIsNotNone(v["MAX_POSITION_UNITS"])       # the slices are of it


class LadderRequiredTest(unittest.TestCase):
    def _import_with(self, **settings):
        fake = types.ModuleType("strategy_settings")
        fake.__dict__.update(settings)
        with mock.patch.dict(sys.modules, {"strategy_settings": fake}):
            sys.modules.pop(LADDER_MOD, None)
            try:
                return importlib.import_module(LADDER_MOD)
            finally:
                sys.modules.pop(LADDER_MOD, None)

    def test_a_missing_ladder_refuses_to_start(self):
        for missing in ("BB_ENTRY_LADDER", "BB_EXIT_LADDER"):
            have = {"BB_ENTRY_LADDER": [(1.0, 2.0)], "BB_EXIT_LADDER": [(1.0, 0.0)]}
            have[missing] = None
            with self.assertRaises(RuntimeError) as cm:
                self._import_with(**have)
            self.assertIn(missing, str(cm.exception))
            self.assertIn("Bollinger type", str(cm.exception))   # where one band lives


class BandsModuleTest(unittest.TestCase):
    def test_the_bands_are_optional_and_a_ladder_still_read(self):
        src = (ARB / "bollinger_bot" / "bollinger_bot.py").read_text(encoding="utf-8")
        # a ladder file names no band: never a required import
        self.assertIn('BB_STD_MULT = float(getattr(_S, "BB_STD_MULT", 1.0))', src)
        self.assertIn('BB_EXIT_STD_MULT = float(getattr(_S, "BB_EXIT_STD_MULT", 1.0))', src)
        # an older bands file that sets a ladder keeps trading it
        self.assertIn('BB_ENTRY_LADDER = getattr(_S, "BB_ENTRY_LADDER", None)', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
