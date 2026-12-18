"""atjte.panel — the Strategy Panel's data and import, in a temporary
workspace: the Single-Exchange catalogue, heartbeat status, settings by the
manifest's categories, gateways and their accounts, the package check (a
listing gateway, a CCXT gateway with no list, none at all), the import (the
project, the code, the live settings file; one project per market +
account; a changed package refused).

    .venv\\Scripts\\python.exe atjte\\tests\\test_panel.py
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from atjte import custom_types as ct
from atjte import workspace
from atjte import reporting
from atjte.literals import read_literals
from atjte.panel import bars, data, edit, feed, hl_ctx, importer, packages, prefs

SAMPLES = Path(ct.__file__).resolve().parent / "samples" / "strategy_types"
SYMBOL = "BTC/USDC:USDC"                     # the mid_maker sample's venue leg


def _gateway(ws, kind: str, name: str, cfg: dict, *, markets=None, running=True,
             accounts=None) -> Path:
    d = ws.gateways_dir / kind / name
    d.mkdir(parents=True)
    (d / "gateway.json").write_text(json.dumps({"name": name, "venue": kind, **cfg}),
                                    encoding="utf-8")
    if markets is not None:
        (d / "markets.json").write_text(json.dumps({"t": time.time(), "markets": markets}),
                                        encoding="utf-8")
    if running:
        (d / "gateway_state.json").write_text(json.dumps({"t": time.time(), "pid": 1,
                                                          "clients": ["a"]}), encoding="utf-8")
    if accounts is not None:
        (d / "account_state.json").write_text(json.dumps({"accounts": accounts}),
                                              encoding="utf-8")
    return d


class PanelBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atjte_panel_"))
        self.ws = workspace.ensure(self.tmp / "ws")
        self.pkg = self.tmp / "pkgs" / "mid_maker"
        shutil.copytree(SAMPLES / "mid_maker", self.pkg)
        # the workspace list is the user's: never the real one in a test
        self._env = {k: os.environ.get(k) for k in ("ATJTE_WORKSPACES_FILE", "ATJTE_HOME",
                                                    "ATJTE_WORKSPACES_ROOT")}
        os.environ["ATJTE_WORKSPACES_FILE"] = str(self.tmp / "workspaces.json")
        self.ws_root = self.tmp / "ws_root"
        os.environ["ATJTE_WORKSPACES_ROOT"] = str(self.ws_root)
        # Hyperliquid's public figures (the POSITIONS table): never the network
        hl_ctx.reset()
        off = mock.patch.object(hl_ctx, "fetch", side_effect=OSError("offline in tests"))
        off.start()
        self.addCleanup(off.stop)

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        workspace.set_current(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def hl_gateway(self, **kw):
        return _gateway(self.ws, "hyperliquid", "hl_main",
                        {"listen_port": 5610, "accounts": ["main"]},
                        markets=[{"symbol": SYMBOL, "kind": "swap"}], **kw)

    def imported(self) -> Path:
        self.hl_gateway()
        chk = importer.check(self.ws, self.pkg)
        return importer.run(self.ws, self.pkg, chk.code_hash, "", "hl_main")


class PackagesTests(PanelBase):
    def test_find_packages_skips_broken(self):
        root = self.pkg.parent
        (root / "broken").mkdir()
        (root / "broken" / "strategy.json").write_text("{nope", encoding="utf-8")
        (root / "not_a_package").mkdir()
        found = importer.find_packages(root, "mine")
        self.assertEqual([p.name for p in found], ["mid_maker"])
        self.assertEqual(found[0].base, importer.SINGLE)
        self.assertTrue(importer.holds_packages(root))
        self.assertFalse(importer.holds_packages(self.pkg))
        self.assertEqual(importer.source_of(f'"{self.pkg / "strategy.json"}"'), self.pkg)

    def test_check_without_gateway(self):
        chk = importer.check(self.ws, self.pkg)
        self.assertTrue(chk.single)
        self.assertFalse(chk.ok)
        self.assertRegex(chk.problems[0], r"^no Hyperliquid .*gateway is set up")

    def test_check_listing_gateway(self):
        self.hl_gateway()
        chk = importer.check(self.ws, self.pkg)
        self.assertTrue(chk.ok, chk.problems)
        self.assertEqual([(c.name, c.listed) for c in chk.candidates], [("hl_main", True)])

    def test_check_symbol_not_listed(self):
        _gateway(self.ws, "hyperliquid", "hl_main", {"listen_port": 5610},
                 markets=[{"symbol": "ETH/USDC:USDC", "kind": "swap"}])
        chk = importer.check(self.ws, self.pkg)
        self.assertFalse(chk.ok)
        self.assertIs(chk.candidates[0].listed, False)

    def test_check_ccxt_gateway_has_no_list(self):
        raw = json.loads((self.pkg / "strategy.json").read_text(encoding="utf-8"))
        raw["legs"]["venue"].update(exchange="coinbase", symbol="BTC/USDC", market_kind="spot")
        (self.pkg / "strategy.json").write_text(json.dumps(raw), encoding="utf-8")
        _gateway(self.ws, "ccxt", "cb", {"exchange": "coinbase", "listen_port": 5650,
                                         "accounts": ["main"]})
        _gateway(self.ws, "ccxt", "kr", {"exchange": "kraken", "listen_port": 5651})
        chk = importer.check(self.ws, self.pkg)
        self.assertEqual([c.name for c in chk.candidates], ["cb"])   # not Kraken's
        self.assertIsNone(chk.candidates[0].listed)
        self.assertTrue(chk.ok)

    def test_mt5_gateway_and_magic(self):
        """An MT5 symbol: the MT5 gateways listing it (symbols.json), the
        account = the gateway, and one magic per project above every magic
        in use (the workspace's settings and the terminal's tickets)."""
        raw = json.loads((self.pkg / "strategy.json").read_text(encoding="utf-8"))
        raw["legs"]["venue"].update(exchange="mt5", symbol="BTCUSD", market_kind="swap")
        (self.pkg / "strategy.json").write_text(json.dumps(raw), encoding="utf-8")
        d = _gateway(self.ws, "mt5", "oanda", {"listen_port": 5626},
                     accounts=[{"account": "terminal", "positions": [{"magic": 78005}]}])
        _gateway(self.ws, "mt5", "other", {"listen_port": 5627})
        (d / "symbols.json").write_text(json.dumps({"symbols": ["BTCUSD", "EURUSD"]}),
                                        encoding="utf-8")
        (self.ws.gateways_dir / "mt5" / "other" / "symbols.json").write_text(
            json.dumps({"symbols": ["EURUSD"]}), encoding="utf-8")
        chk = importer.check(self.ws, self.pkg)
        self.assertTrue(chk.ok, chk.problems)
        self.assertEqual([(c.name, c.listed) for c in chk.candidates],
                         [("oanda", True), ("other", False)])
        dest = importer.run(self.ws, self.pkg, chk.code_hash, "btc_mt5", "oanda")
        proj = read_literals(dest.parent.parent / "project_settings.py")
        self.assertEqual(proj["EXCHANGE_ID"], "mt5")
        self.assertEqual(proj["ACCOUNT"], "oanda")
        self.assertEqual(proj["VENUE_CLIENT"], "atjte.clients.gateway.MT5VenueClient")
        self.assertEqual(proj["VENUE_CLIENT_OPTIONS"]["gateway_port"], 5626)
        self.assertEqual(proj["VENUE_CLIENT_OPTIONS"]["magic"], 78006)   # above the ticket's
        g = next(x for x in data.gateways(self.ws) if x.name == "oanda")
        self.assertEqual(importer.next_magic(self.ws, g), 78007)         # the project's taken
        # one project per market + account
        chk = importer.check(self.ws, self.pkg)
        self.assertFalse(chk.ok)

    def test_cross_exchange_refused(self):
        chk = importer.check(self.ws, SAMPLES / "spread_band")
        self.assertFalse(chk.single)
        self.assertFalse(chk.ok)
        with self.assertRaises(ValueError):
            importer.run(self.ws, SAMPLES / "spread_band", chk.code_hash, "", "x")


class ImportTests(PanelBase):
    def test_import_writes_project_and_code(self):
        dest = self.imported()
        proj = dest.parent.parent
        self.assertEqual(proj.name, "btc_hyperliquid_mid_maker")
        lit = read_literals(proj / "project_settings.py")
        self.assertEqual(lit["ENGINE"], "single")
        self.assertEqual(lit["EXCHANGE_ID"], "hyperliquid")
        self.assertEqual(lit["SYMBOL_VENUE"], SYMBOL)
        self.assertEqual(lit["MARKET_KIND"], "swap")
        self.assertEqual(lit["VENUE_CLIENT"], "atjte.clients.gateway.HyperliquidGatewayClient")
        self.assertEqual(lit["VENUE_CLIENT_OPTIONS"]["gateway_port"], 5610)
        self.assertEqual(lit["VENUE_CLIENT_OPTIONS"]["network"], "mainnet")
        live = read_literals(dest / "strategy_settings.py")
        self.assertEqual(live["STRATEGY_TYPE"], "custom:mid_maker")
        self.assertIs(live["LIVE_TRADING"], False)
        self.assertIn("mid_maker", ct.installed(self.ws))

    def test_one_project_per_market_and_account(self):
        self.imported()
        chk = importer.check(self.ws, self.pkg)
        self.assertFalse(chk.ok)                             # said at the check already
        self.assertIn("already trades", chk.candidates[0].detail)
        with self.assertRaisesRegex(ValueError, "already trades"):
            importer.run(self.ws, self.pkg, chk.code_hash, "another_one", "hl_main")
        self.assertFalse((self.ws.strategies_dir / "another_one").exists())

    def test_workspace_state(self):
        other = self.pkg.parent / "other"
        shutil.copytree(SAMPLES / "spread_band", other)
        pkgs = importer.find_packages(self.pkg.parent, "mine")
        self.assertEqual(importer.workspace_state(self.ws, pkgs),
                         {self.pkg: "new", other: "new"})
        self.imported()
        self.assertEqual(importer.workspace_state(self.ws, pkgs)[self.pkg],
                         "installed · 1 strategy")
        (self.pkg / "mid_maker.py").write_text("# changed\n", encoding="utf-8")
        self.assertEqual(importer.workspace_state(self.ws, pkgs)[self.pkg],
                         "installed · other code · 1 strategy")

    def test_changed_package_refused(self):
        self.hl_gateway()
        chk = importer.check(self.ws, self.pkg)
        (self.pkg / "mid_maker.py").write_text("# changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed since it was checked"):
            importer.run(self.ws, self.pkg, chk.code_hash, "", "hl_main")
        self.assertEqual(list(self.ws.strategies_dir.iterdir()), [])

    def test_bad_name_refused(self):
        self.hl_gateway()
        chk = importer.check(self.ws, self.pkg)
        with self.assertRaisesRegex(ValueError, "project name"):
            importer.run(self.ws, self.pkg, chk.code_hash, "x", "hl_main")


class DataTests(PanelBase):
    def test_catalogue_status_and_settings(self):
        dest = self.imported()
        strats = data.strategies(self.ws)
        key = f"{dest.parent.parent.name}/{dest.name}"
        self.assertEqual(list(strats), [key])
        s = strats[key]
        self.assertEqual(s.label, "Mid maker")
        st = data.status(s)
        self.assertFalse(st["running"])
        self.assertFalse(st["live"])
        (dest / "bot_state.json").write_text(json.dumps({
            "pid": 7, "alive": True, "live_trading": True, "pos_units": 0.5,
            "risk": {"pnl": 12.5, "day": "2026-12-09"}}), encoding="utf-8")
        st = data.status(s)
        self.assertTrue(st["running"])
        self.assertEqual((st["pid"], st["live"], st["position"], st["day_pnl"]),
                         (7, True, 0.5, 12.5))
        sections = dict(data.settings_sections(s))
        self.assertEqual(list(sections)[0], "Strategy")          # first, the market in it
        self.assertNotIn("Market", sections)
        names = [x.name for x in sections["Strategy"]]
        self.assertLess(names.index("LIVE_TRADING"), names.index("EXCHANGE_ID"))
        self.assertIn("Exposure Settings", sections)
        size = next(x for x in sections["Exposure Settings"] if x.name == "ORDER_SIZE_UNITS")
        self.assertTrue(size.missing)                      # required, unset
        spread = next(x for x in sections["Signal Settings"] if x.name == "HALF_SPREAD_BPS")
        self.assertFalse(spread.inherited)                 # the file sets it
        self.assertEqual(data.daily_pnl(s), [])

    def test_cross_exchange_projects_left_out(self):
        proj = self.ws.strategies_dir / "arb_one"
        (proj / "strategies" / "grid_bot").mkdir(parents=True)
        (proj / "project_settings.py").write_text("ENGINE = 'arb'\n", encoding="utf-8")
        (proj / "strategies" / "grid_bot" / "strategy_settings.py").write_text(
            "LIVE_TRADING = False\n", encoding="utf-8")
        self.assertEqual(data.strategies(self.ws), {})

    def test_gateways_and_accounts(self):
        self.hl_gateway(accounts=[
            {"account": "main", "balances": [{"currency": "USDC", "total": 100.0}],
             "equity": 100.0, "margin": {"used": 10.0, "free": 90.0},
             "summary": {"upnl": 1.5, "positions": 1, "orders": 2}}])
        _gateway(self.ws, "ibkr", "ib", {"listen_port": 5660, "network": "paper"},
                 running=False, accounts=[
                     {"account": "main", "balances": [{"currency": "EUR"}], "equity": 50.0,
                      "summary": {"upnl": -1.0}}])
        gws = data.gateways(self.ws)
        self.assertEqual([(g.kind, g.running, g.network) for g in gws],
                         [("hyperliquid", True, "mainnet"), ("ibkr", False, "paper")])
        rows = data.account_rows(gws)
        totals = {r["ccy"]: r for r in rows if r.get("total")}
        self.assertEqual(totals["USD"]["equity"], 100.0)   # USDC counted as USD
        self.assertEqual(totals["EUR"]["upnl"], -1.0)
        self.assertEqual(data.for_venue(gws, "hyperliquid")[0].name, "hl_main")

    def test_the_nav_in_one_base_currency(self):
        """Every account's NAV in the Settings tab's base currency: OKX's own
        rate (usd_per with its day's NAV), a bot's live mid wins; a margin
        account with no equity (Hyperliquid) is valued at margin.total."""
        from types import SimpleNamespace as NS
        okx = NS(name="OKX", kind="ccxt", accounts_doc={"t": 0, "accounts": [
            {"account": "main", "equity": 1072.3, "equity_ccy": "USD",
             "balances": [{"currency": "EUR", "total": 500.0}, {"currency": "USDC", "total": 536.15}],
             "margin": {"currency": "USDC", "total": 536.15}, "summary": {"upnl": -10.723},
             "nav_day": {"usd_per": {"USDC": 1.0, "EUR": 1.0723}}}]})
        hl = NS(name="HL", kind="hyperliquid", accounts_doc={"t": 0, "accounts": [
            {"account": "sub", "balances": [{"currency": "USDC", "total": 6159.42}],
             "margin": {"currency": "USDC", "used": 136.4, "free": 6023.0, "total": 6159.42},
             "positions": [{"symbol": "x"}], "summary": {"upnl": 2.8, "positions": 1}}]})
        jp = NS(name="JP", kind="ibkr", accounts_doc={"t": 0, "accounts": [
            {"account": "main", "equity": 1000.0, "equity_ccy": "JPY"}]})
        rows = data.account_rows([okx, hl])
        self.assertEqual(rows[1]["equity"], 6159.42)                    # margin.total
        rates = data.usd_rates([okx, hl])
        self.assertEqual(rates["EUR"], 1.0723)
        b = data.in_base(rows, "USD", rates)
        self.assertAlmostEqual(b["nav"], 1072.3 + 6159.42)
        b = data.in_base(rows, "EUR", rates)
        self.assertAlmostEqual(rows[0]["nav_base"], 1000.0)
        self.assertAlmostEqual(b["nav"], 1000.0 + 6159.42 / 1.0723)
        self.assertAlmostEqual(b["upnl"], -10.0 + 2.8 / 1.0723)
        self.assertEqual(b["missing"], [])
        # a bot's live mid on USDC/EUR (EUR per USDC) wins over the day's rate
        live = data.usd_rates([okx], {"OKX": {"USDC": (0.9, "EUR")}})
        self.assertAlmostEqual(live["EUR"], 1 / 0.9)
        # a currency with no rate: that account is left out, and named
        rows = data.account_rows([okx, jp])
        b = data.in_base(rows, "EUR", data.usd_rates([okx, jp]))
        self.assertEqual(b["missing"], ["JPY"])
        self.assertIsNone(rows[1]["nav_base"])
        self.assertAlmostEqual(b["nav"], 1000.0)

    def test_a_spot_account_is_valued_from_its_balances(self):
        bal = [{"currency": "USDC", "total": 138.11, "used": 47.95},
               {"currency": "BTC", "total": 0.002, "used": 0.0005},
               {"currency": "GBP", "total": 2.29, "used": 0.0},
               {"currency": "ETH", "total": 0.0}]
        v = data.spot_value(bal, "USDC", {"BTC": (48000.0, "USDC")})
        self.assertAlmostEqual(v["equity"], 138.11 + 96.0)
        self.assertAlmostEqual(v["in_orders"], 47.95 + 24.0)
        self.assertEqual(v["unpriced"], ["GBP"])                 # no price: left out
        self.assertEqual(data.spot_value(bal, "USD", {})["unpriced"], ["BTC", "GBP"])

    def test_spot_marks_from_running_bots(self):
        from types import SimpleNamespace as NS
        strats = {"a": NS(symbol="BTC/USDC"), "b": NS(symbol="ETH/USDC")}
        status = {"a": {"running": True, "hb": {"venue": {"bid": 99.0, "ask": 101.0}}},
                  "b": {"running": False, "hb": {"venue": {"bid": 1.0, "ask": 2.0}}}}
        self.assertEqual(data.spot_marks(strats, status, {"a": "Kraken", "b": "Kraken"}),
                         {"Kraken": {"BTC": (100.0, "USDC")}})

    def test_daily_total(self):
        out = data.daily_total({"a": [{"date": "2026-12-07", "net": 10.0},
                                      {"date": "2026-12-08", "net": -4.0}],
                                "b": [{"date": "2026-12-08", "net": 1.5}]})
        self.assertEqual(out, [{"date": "2026-12-07", "net": 10.0, "cum": 10.0},
                               {"date": "2026-12-08", "net": -2.5, "cum": 7.5}])

    def test_prefs(self):
        self.assertEqual(prefs.font_size(self.ws), prefs.DEFAULT_FONT_SIZE)
        prefs.set_font_size(self.ws, 14)
        self.assertEqual(prefs.font_size(self.ws), 14)
        with self.assertRaises(ValueError):
            prefs.set_font_size(self.ws, 99)


class EditTests(PanelBase):
    """Editing a setting: parsed, checked by its spec, written in place."""

    def setUp(self) -> None:
        super().setUp()
        self.dest = self.imported()
        self.s = data.strategies(self.ws)[f"{self.dest.parent.parent.name}/{self.dest.name}"]
        self.live = self.dest / "strategy_settings.py"

    def setting(self, name: str) -> data.Setting:
        return next(st for _, items in data.settings_sections(self.s) for st in items
                    if st.name == name)

    def put(self, name: str, raw):
        st = self.setting(name)
        return edit.save(self.s, st, edit.parse(st, raw), edit.digest(self.s))

    def test_kinds(self):
        self.assertEqual(self.setting("SYMBOL_VENUE").kind, "identity")
        self.assertEqual(self.setting("STRATEGY_TYPE").kind, "type")
        self.assertEqual(self.setting("LIVE_TRADING").kind, "live")
        self.assertEqual(self.setting("ORDER_SIZE_UNITS").kind, "input")
        close = self.setting("CLOSE_ONLY")
        self.assertEqual((close.kind, close.source, close.value), ("engine", "default", False))
        names = [st.name for cat, items in data.settings_sections(self.s) for st in items]
        self.assertEqual(names.count("MAX_POSITION_UNITS"), 1)   # the type's input wins
        self.assertIsNotNone(edit.why_not_editable(self.setting("SYMBOL_VENUE")))

    def test_input_checked_by_its_spec(self):
        st = self.setting("ORDER_SIZE_UNITS")
        with self.assertRaises(ValueError):
            edit.parse(st, "abc")
        self.assertEqual(edit.problem(self.s, st, edit.parse(st, "-1")), "at least 0")
        self.assertEqual(edit.problem(self.s, st, None), "required: set a value")
        with self.assertRaisesRegex(ValueError, "at least"):
            edit.save(self.s, st, -1.0, edit.digest(self.s))
        before = self.live.read_text(encoding="utf-8")
        self.put("ORDER_SIZE_UNITS", "0.01")
        after = self.live.read_text(encoding="utf-8")
        self.assertIn("ORDER_SIZE_UNITS = 0.01    # REQUIRED", after)   # comment kept
        self.assertEqual(len(before.splitlines()), len(after.splitlines()))
        self.assertEqual(read_literals(self.live)["ORDER_SIZE_UNITS"], 0.01)

    def test_engine_setting_appended(self):
        self.put("CLOSE_ONLY", True)
        self.put("MAX_SHORT_UNITS", "0.2")
        lit = read_literals(self.live)
        self.assertIs(lit["CLOSE_ONLY"], True)
        self.assertEqual(lit["MAX_SHORT_UNITS"], 0.2)
        self.put("MAX_SHORT_UNITS", "")                    # empty = None (optional)
        self.assertIsNone(read_literals(self.live)["MAX_SHORT_UNITS"])
        self.assertEqual(self.live.read_text(encoding="utf-8").count("MAX_SHORT_UNITS ="), 1)

    def test_type_hides_engine_settings(self):
        """manifest hide_engine_settings: off the form, the engine's default
        kept; one the file sets still shows (as the file's own)."""
        names = lambda: [st.name for _, items in data.settings_sections(self.s) for st in items]
        self.assertIn("VENUE_TICKER_STALE_S", names())
        self.s.manifest.raw["hide_engine_settings"] = ["VENUE_TICKER_STALE_S", "MAX_SHORT_UNITS",
                                                       "NOT_AN_ENGINE_SETTING"]
        self.assertEqual(data.hidden_engine_settings(self.s.manifest),
                         {"VENUE_TICKER_STALE_S", "MAX_SHORT_UNITS"})
        shown = names()
        self.assertNotIn("VENUE_TICKER_STALE_S", shown)
        self.assertNotIn("MAX_SHORT_UNITS", shown)
        self.assertIn("CLOSE_ONLY", shown)
        self.live.write_text(self.live.read_text(encoding="utf-8") + "MAX_SHORT_UNITS = 0.3\n",
                             encoding="utf-8")
        other = dict(data.settings_sections(self.s)).get("Other settings in the file") or []
        self.assertEqual([(st.name, st.value) for st in other], [("MAX_SHORT_UNITS", 0.3)])
        self.s.manifest.raw["hide_engine_settings"] = "VENUE_TICKER_STALE_S"   # not a list
        self.assertEqual(data.hidden_engine_settings(self.s.manifest), frozenset())

    def test_unexposed_input_off_the_form_and_loss_limit_optional(self):
        from atjte import custom_types as ct
        m = self.s.manifest
        m.inputs[:] = [i for i in m.inputs if i.name != "MAX_DAILY_LOSS_USD"]   # engine's own
        m.inputs.append(ct.Input("REQUIRE_DAILY_LOSS_LIMIT", "boolean", default=False,
                                 has_default=True, exposed=False))
        names = [st.name for _, items in data.settings_sections(self.s) for st in items]
        self.assertNotIn("REQUIRE_DAILY_LOSS_LIMIT", names)
        st = self.setting("LIVE_TRADING")
        self.assertIn("MAX_DAILY_LOSS_USD", edit.problem(self.s, st, True))
        self.live.write_text(self.live.read_text(encoding="utf-8")
                             + "REQUIRE_DAILY_LOSS_LIMIT = False\n", encoding="utf-8")
        self.assertNotIn("MAX_DAILY_LOSS_USD", edit.problem(self.s, st, True) or "")

    def test_live_needs_the_limits(self):
        st = self.setting("LIVE_TRADING")
        self.assertIn("ORDER_SIZE_UNITS", edit.problem(self.s, st, True))
        self.assertIsNone(edit.problem(self.s, st, False))
        for name, raw in (("ORDER_SIZE_UNITS", "0.01"), ("MAX_POSITION_UNITS", "0.05"),
                          ("MAX_DAILY_LOSS_USD", "100")):
            self.put(name, raw)
        self.put("LIVE_TRADING", True)
        self.assertIs(read_literals(self.live)["LIVE_TRADING"], True)
        fresh = data.strategies(self.ws)[self.s.key]     # what the next refresh reads
        self.assertTrue(data.status(fresh)["live"])

    def test_changed_file_refused(self):
        st = self.setting("HALF_SPREAD_BPS")
        seen = edit.digest(self.s)
        self.live.write_text(self.live.read_text(encoding="utf-8") + "# edited\n",
                             encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed since"):
            edit.save(self.s, st, 12.0, seen)
        self.assertEqual(read_literals(self.live)["HALF_SPREAD_BPS"], 10.0)

    def test_other_literal_keeps_its_kind(self):
        with self.live.open("a", encoding="utf-8") as f:
            f.write("MY_LIMIT = 5\nAPI_SECRET = 'x'\n")
        st = self.setting("MY_LIMIT")
        self.assertEqual(st.kind, "other")
        with self.assertRaisesRegex(ValueError, "was a int"):
            edit.parse(st, "'five'")
        self.put("MY_LIMIT", "7.5")
        self.assertEqual(read_literals(self.live)["MY_LIMIT"], 7.5)
        secret = self.setting("API_SECRET")
        self.assertEqual((secret.kind, secret.shown), ("secret", "•••"))
        self.assertIsNotNone(edit.problem(self.s, secret, "y"))

    def test_strings_without_quotes(self):
        """A string is shown bare (the box, the fixed rows, "saved …"), and a
        bare string typed back is one; typed in quotes, the same string."""
        with self.live.open("a", encoding="utf-8") as f:
            f.write("MY_NOTE = 'abc'\n")
        st = self.setting("MY_NOTE")
        self.assertEqual((st.shown, edit.as_text(st)), ("abc", "abc"))
        self.assertEqual(edit.parse(st, " xyz "), "xyz")
        self.assertEqual(edit.parse(st, "'q r'"), "q r")
        self.assertIsNone(edit.parse(st, ""))
        self.put("MY_NOTE", "hello world")
        self.assertEqual(read_literals(self.live)["MY_NOTE"], "hello world")

    def test_template_only_strategy(self):
        self.live.unlink()                                 # never ran: only the template
        self.put("HALF_SPREAD_BPS", "20")
        self.assertTrue(self.live.is_file())
        self.assertEqual(read_literals(self.live)["HALF_SPREAD_BPS"], 20)
        self.assertEqual(read_literals(self.dest / "strategy_settings_template.py")
                         ["HALF_SPREAD_BPS"], 10.0)        # the template untouched


class WorkspaceListTests(PanelBase):
    """The Settings tab's workspace list (the user's, not a workspace's)."""

    def test_create_by_name(self):
        """A new workspace is a NAME: its folder is made in the root."""
        from atjte.panel import workspaces
        ws, created = workspaces.create("  Research 2 ")
        self.assertTrue(created)
        self.assertEqual(ws.root, (self.ws_root / "Research 2").resolve())
        for d in ("strategies", "data", "gateways", "strategy_types", "env"):
            self.assertTrue((ws.root / d).is_dir(), d)
        again, created = workspaces.create("Research 2")              # opened, not remade
        self.assertFalse(created)
        self.assertEqual(again.root, ws.root)
        (self.ws_root / "notes").mkdir()
        with self.assertRaisesRegex(ValueError, "not a workspace"):
            workspaces.create("notes")
        for bad in ("", "a/b", "..\\x", "C:\\x", ".hidden", "trail.", "con", "x" * 41):
            with self.assertRaises(ValueError, msg=bad):
                workspaces.create(bad)
        self.assertEqual(sorted(p.name for p in self.ws_root.iterdir()),
                         ["Research 2", "notes"])
        self.assertEqual(workspaces.known(), [ws.root])               # in the root: listed

    def test_workspace_option_by_name(self):
        from atjte.panel import workspaces
        ws, _ = workspaces.create("alpha")
        self.assertEqual(workspaces.resolve("alpha").root, ws.root)  # --workspace NAME
        self.assertEqual(workspaces.resolve(str(self.ws.root)).root, self.ws.root)

    def test_remember_current_resolve(self):
        from atjte.panel import workspaces
        os.environ.pop("ATJTE_HOME", None)
        self.assertEqual(workspaces.known(), [])
        other = workspace.ensure(self.tmp / "other")             # both outside the root
        workspaces.remember(self.ws)
        workspaces.remember(other)
        workspaces.remember(self.ws)                     # listed once, made current
        self.assertEqual(workspaces.known(), [self.ws.root, other.root])
        self.assertEqual(workspaces.resolve().root, self.ws.root)
        self.assertEqual(workspaces.resolve(other.root).root, other.root)
        os.environ["ATJTE_HOME"] = str(other.root)       # the environment wins
        self.assertEqual(workspaces.resolve().root, other.root)
        os.environ.pop("ATJTE_HOME")
        with self.assertRaises(workspace.WorkspaceNotFound):
            workspaces.resolve(self.tmp / "pkgs")
        workspaces.forget(self.ws.root)
        self.assertEqual(workspaces.known(), [other.root])
        self.assertIsNone(workspaces.current())


class MetadataTests(PanelBase):
    """The manifest's optional metadata, ``atjte types new``, and the
    Strategies tab showing it."""

    def test_parse(self):
        from atjte import custom_types as ct
        m = ct.parse_metadata({"author": " ATJ ", "version": "1.2.0", "created": "2026-12-09",
                               "tags": ["trend", " "], "requirements": ["a USD account"]})
        self.assertEqual((m.author, m.version, m.created, m.tags, m.requirements),
                         ("ATJ", "1.2.0", "2026-12-09", ("trend",), ("a USD account",)))
        self.assertFalse(ct.parse_metadata(None))
        for bad, why in (({"created": "09/12/2026"}, "YYYY-MM-DD"),
                         ({"tags": "trend"}, "list of strings"),
                         ({"owner": "x"}, "unknown key"),
                         ({"author": 3}, "a string"),
                         ([], "an object")):
            with self.assertRaisesRegex(ct.ManifestError, why):
                ct.parse_metadata(bad)

    def test_new_package_loads_with_its_metadata(self):
        from atjte import custom_types as ct
        for base in ("single_exchange", "cross_exchange"):
            folder = ct.new_package(self.tmp / "new", f"my_{base}", base, author="ATJ",
                                    today="2026-12-09")
            m = ct.load_manifest(folder)
            self.assertEqual((m.metadata.author, m.metadata.version, m.metadata.created),
                             ("ATJ", "0.1.0", "2026-12-09"))
            self.assertTrue((folder / f"my_{base}.py").is_file())
            compile((folder / f"my_{base}.py").read_text(encoding="utf-8"), "x", "exec")
        with self.assertRaisesRegex(ct.ManifestError, "already exists"):
            ct.new_package(self.tmp / "new", "my_single_exchange")
        with self.assertRaises(ct.ManifestError):
            ct.new_package(self.tmp / "new", "Bad Name")


class PackageImportTests(PanelBase):
    """Import: a package from anywhere copied into <workspace>/packages/."""

    def test_folder_zip_same_and_other_code(self):
        from atjte.panel import packages as pi
        dest, m = pi.add_to_workspace(self.ws, self.pkg)
        self.assertEqual(dest, self.ws.root / "packages" / "mid_maker")
        self.assertTrue((dest / "strategy.json").is_file())
        self.assertEqual(pi.add_to_workspace(self.ws, self.pkg)[0], dest)    # same code: kept
        (self.pkg / "mid_maker.py").write_text(
            (self.pkg / "mid_maker.py").read_text(encoding="utf-8") + "\n# v2\n",
            encoding="utf-8")
        with self.assertRaises(pi.Exists):
            pi.add_to_workspace(self.ws, self.pkg)
        pi.add_to_workspace(self.ws, self.pkg, replace=True)
        self.assertIn("# v2", (dest / "mid_maker.py").read_text(encoding="utf-8"))
        # a zip of the folder
        z = shutil.make_archive(str(self.tmp / "mm"), "zip", self.pkg.parent, "mid_maker")
        shutil.rmtree(dest)
        self.assertEqual(pi.add_to_workspace(self.ws, Path(z))[0], dest)
        # not a package
        with self.assertRaises(Exception):
            pi.add_to_workspace(self.ws, self.tmp)


class PresetMoveTests(PanelBase):
    """Step 3: a preset exported and imported as a file; a template and
    its presets as one bundle zip; presets a package ships."""

    def test_export_import_file(self):
        from atjte import presets
        from atjte.panel import packages as pi
        p = presets.Preset("calm", "mid_maker", {"HALF_SPREAD_BPS": 20.0},
                           market={"exchange": "hyperliquid", "symbol": SYMBOL})
        presets.save(self.ws, p)
        f = presets.export(p, presets.exports_dir(self.ws))
        self.assertEqual(f, self.ws.root / "exports" / "calm.json")
        self.assertTrue(presets.is_preset_file(f))
        self.assertFalse(presets.is_preset_file(self.pkg / "strategy.json"))
        # into another workspace: refused until it has the template
        other = workspace.ensure(self.tmp / "ws2")
        with self.assertRaisesRegex(presets.PresetError, "import the template"):
            pi.import_preset(other, f)
        pi.add_to_workspace(other, self.pkg)
        q = pi.import_preset(other, f)
        self.assertEqual((q.name, q.inputs, q.symbol), ("calm", {"HALF_SPREAD_BPS": 20.0},
                                                         SYMBOL))
        with self.assertRaises(presets.PresetExists):
            pi.import_preset(other, f)
        pi.import_preset(other, f, replace=True)

    def test_bundle(self):
        """Export with presets = the template zip with presets/ in it; its
        code hash is the template's own; importing it adds the presets,
        never over a different one of the same name."""
        from atjte import presets
        from atjte.panel import packages as pi
        dest, _m = pi.add_to_workspace(self.ws, self.pkg)
        before = ct.code_hash(dest)
        presets.save(self.ws, presets.Preset("calm", "mid_maker", {"HALF_SPREAD_BPS": 20.0}))
        presets.save(self.ws, presets.Preset("fast", "mid_maker", {"HALF_SPREAD_BPS": 2.0}))
        z, n = presets.bundle(self.ws, dest, presets.exports_dir(self.ws))
        self.assertEqual((z.name, n), ("mid_maker.zip", 2))
        m, digest, root, tmp = ct.inspect_package(z)
        try:
            self.assertEqual(digest, before)                     # presets are not code
            self.assertEqual([x.name for x in presets.shipped(root)], ["calm", "fast"])
        finally:
            tmp.cleanup()
        other = workspace.ensure(self.tmp / "ws2")
        presets.save(other, presets.Preset("fast", "mid_maker", {"HALF_SPREAD_BPS": 9.0}))
        notes = []
        d2, _m = pi.add_to_workspace(other, z, notes=notes)
        self.assertEqual(ct.code_hash(d2), before)
        self.assertEqual(sorted(notes), ["calm: added",
                                         "fast: the workspace has its own strategy of that "
                                         "name — kept"])
        self.assertEqual(presets.find(other, "mid_maker", "fast").inputs,
                         {"HALF_SPREAD_BPS": 9.0})
        # again: the same code, the same presets — nothing to say
        notes = []
        pi.add_to_workspace(other, z, notes=notes)
        self.assertEqual(notes, ["fast: the workspace has its own strategy of that name — kept"])
        # the installed type carries no presets/
        inst = ct.install(d2, other)
        self.assertFalse((inst.path / ct.PRESETS_DIR).exists())


class SectionTests(PanelBase):
    """The Templates tab: TEMPLATES (the code), then PRESETS."""

    def _two(self):
        import json as _json
        root = self.ws.root / "packages"
        shutil.copytree(self.pkg, root / "mid_maker")
        other = root / "old" / "zz_other"                  # a subfolder: still found
        shutil.copytree(self.pkg, other)
        man = other / "strategy.json"
        raw = _json.loads(man.read_text(encoding="utf-8"))
        raw["name"], raw["label"] = "zz_other", "Another one"
        man.write_text(_json.dumps(raw), encoding="utf-8")
        (other / "mid_maker.py").rename(other / "zz_other.py")
        raw["entry"] = "zz_other.py"
        man.write_text(_json.dumps(raw), encoding="utf-8")
        return root, other

    def test_entries(self):
        from atjte.panel.packages import ACTIVE, ARCHIVE, entries
        root, other = self._two()
        rows = entries(self.ws, root)
        self.assertEqual([(e.label, e.section) for e in rows],
                         [("Another one", ARCHIVE), ("Mid maker", ARCHIVE)])
        self.imported()                                    # a project runs mid_maker
        rows = {e.label: e for e in entries(self.ws, root)}
        self.assertEqual(rows["Mid maker"].section, ACTIVE)
        self.assertEqual(rows["Mid maker"].users, 1)
        self.assertEqual(rows["Another one"].section, ARCHIVE)



class ControlTests(PanelBase):
    """Starting / stopping processes, and the gateways' setup and delete."""

    def test_procs(self):
        import sys
        from atjte.panel import procs
        d = self.ws.root / "proc"
        d.mkdir()
        (d / procs.STOP_NAME).write_text("old", encoding="utf-8")
        pid = procs.spawn([sys.executable, "-c", "import time; print('hi'); time.sleep(3)"],
                          d, "t", self.ws.root)
        self.assertGreater(pid, 0)
        self.assertFalse((d / procs.STOP_NAME).exists())     # an old request never stops it
        self.assertTrue(procs.starting(d))
        with self.assertRaises(OSError):
            procs.spawn([sys.executable, "-c", "pass"], d, "t", self.ws.root)
        procs.request_stop(d)
        self.assertTrue(procs.stopping(d))
        self.assertFalse(procs.starting(d))
        self.assertTrue(procs.wait_until(lambda: any(
            "hi" in f.read_text(encoding="utf-8") for f in (d / "logs").glob("t_*.log")), 10))
        # started through the launcher: not this process's child, yet its
        # exit is seen (and its code, on Windows)
        e = self.ws.root / "proc2"
        e.mkdir()
        pid = procs.spawn([sys.executable, "-c", "raise SystemExit(3)"], e, "t", self.ws.root)
        proc = procs._starting[e][0]
        self.assertEqual(proc.pid, pid)
        self.assertTrue(procs.wait_until(lambda: proc.poll() is not None, 20))
        self.assertEqual(proc.poll(), 3 if sys.platform == "win32" else proc.poll())
        self.assertFalse(procs.starting(e))

    def test_gateway_setup_and_delete(self):
        from atjte.panel import data, gateway_ctl as ctl
        term = self.ws.root / "terminal64.exe"
        term.write_text("", encoding="utf-8")
        with self.assertRaises(ctl.SetupError):                  # no terminal there
            ctl.save(self.ws, "mt5", "mt5_a", {"mt5_path": str(self.ws.root / "nope.exe")},
                     create=True)
        self.assertFalse((self.ws.gateways_dir / "mt5" / "mt5_a").exists())   # undone
        folder, written = ctl.save(self.ws, "mt5", "mt5_a",
                                   {"mt5_path": str(term), "mt5_login": "123",
                                    "mt5_password": "pw-secret", "listen_port": "5627"},
                                   create=True)
        raw = json.loads((folder / "gateway.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["listen_port"], 5627)
        self.assertIn("gateway.env: mt5_password", written)
        self.assertNotIn("pw-secret", " ".join(written))         # names only
        env = (folder / "gateway.env").read_text(encoding="utf-8")
        self.assertIn("mt5_gateway_token=", env)
        self.assertIn("mt5_gateway_token=",
                      self.ws.env_file.read_text(encoding="utf-8"))  # what the bots read
        g = next(x for x in data.gateways(self.ws) if x.name == "mt5_a")
        cur = ctl.current(g)
        self.assertNotIn("mt5_password", cur)                    # a secret is never read back
        self.assertTrue(cur["_set"]["mt5_password"])
        self.assertEqual(cur["mt5_login"], "123")
        # an edit with the secret blank keeps it
        ctl.save(self.ws, "mt5", "mt5_a", {"mt5_path": str(term), "mt5_login": "124",
                                           "mt5_password": ""}, create=False)
        env = (folder / "gateway.env").read_text(encoding="utf-8")
        self.assertIn("mt5_password=pw-secret", env)
        self.assertIn("mt5_login=124", env)
        self.assertEqual(ctl.state(g), "stopped")
        self.assertEqual(ctl.missing(g), [])
        # a project using its port blocks the delete
        proj = self.ws.strategies_dir / "uses_it"
        proj.mkdir(parents=True)
        (proj / "project_settings.py").write_text(
            "MT5_CLIENT_OPTIONS = {'gateway_host': '127.0.0.1', 'gateway_port': 5627}\n",
            encoding="utf-8")
        g = next(x for x in data.gateways(self.ws) if x.name == "mt5_a")
        self.assertEqual(ctl.users(self.ws, g), ["uses_it"])
        with self.assertRaises(ctl.SetupError):
            ctl.delete(self.ws, g)
        shutil.rmtree(proj)
        dest = ctl.delete(self.ws, g, now=0)
        self.assertTrue((dest / "gateway.json").is_file())
        self.assertEqual(dest.parent, self.ws.gateways_dir / "_removed" / "mt5")
        self.assertFalse(folder.exists())



class OkxRegionTests(PanelBase):
    """The CCXT connector's Region: OKX's alone (one API host per entity)."""

    def _save(self, name, exchange, region):
        from atjte.panel import gateway_ctl as ctl
        vals = {"exchange": exchange, "api_key": "k", "api_secret": "s", "region": region}
        folder, _ = ctl.save(self.ws, "ccxt", name, vals, create=True)
        return json.loads((folder / "gateway.json").read_text(encoding="utf-8"))

    def test_okx_keeps_its_region_and_loads_on_that_host(self):
        from atjte.gateways.ccxt import config as C
        raw = self._save("OKX EU", "okx", "eea")
        self.assertEqual(raw["region"], "eea")
        cfg = C.load(str(self.ws.gateways_dir / "ccxt" / "OKX EU"))
        self.assertEqual(cfg.region, "eea")

    def test_another_exchange_never_gets_a_region(self):
        raw = self._save("Kraken", "kraken", "eea")
        self.assertNotIn("region", raw)

    def test_the_form_shows_region_for_okx_only(self):
        from atjte.panel import gateway_ctl as ctl
        self.assertTrue(ctl.shows("ccxt", "region", "okx"))
        self.assertFalse(ctl.shows("ccxt", "region", "kraken"))
        self.assertTrue(ctl.shows("ccxt", "order_transport", "kraken"))


class HyperliquidAddressTests(PanelBase):
    """Addresses pasted as Hyperliquid's site copies them (HL:0x…) are kept
    as the plain 0x… the gateway signs with."""

    MAIN = "0x" + "1a" * 20
    SUB = "0x" + "2b" * 20

    def _save(self, name, main, sub):
        from atjte.panel import gateway_ctl as ctl
        vals = {"network": "mainnet", "account_type": "sub", "hyperliquid_private_key": "0x" + "3c" * 32,
                "hyperliquid_wallet_address": main, "sub_account_address": sub, "dexes": "xyz"}
        folder, _ = ctl.save(self.ws, "hyperliquid", name, vals, create=True)
        return folder

    def test_the_hl_prefix_is_accepted_and_dropped(self):
        from atjte.gateways.hyperliquid import config as C
        folder = self._save("hl_sub", "HL:" + self.MAIN, " hl: " + self.SUB)
        cfg = C.load(str(folder))
        self.assertEqual(cfg.wallet_address, self.MAIN)
        self.assertEqual(cfg.account_addresses(), {"sub": self.SUB})
        env = (folder / "gateway.env").read_text(encoding="utf-8")
        self.assertNotIn("HL:", env)
        self.assertNotIn("hl:", env)

    def test_a_bad_address_is_still_refused(self):
        from atjte.panel import gateway_ctl as ctl
        with self.assertRaises(ctl.SetupError) as e:
            self._save("hl_bad", self.MAIN, "HL:0x6a3d")
        self.assertIn("Sub-account address", str(e.exception))
        with self.assertRaises(ctl.SetupError) as e:
            self._save("hl_bad2", "HL:0x12", self.SUB)
        self.assertIn("Main account address", str(e.exception))

    def test_a_hand_written_env_with_the_prefix_loads(self):
        from atjte.gateways.hyperliquid import config as C
        self.assertEqual(C._plain("HL:" + self.SUB), self.SUB)
        self.assertEqual(C._plain(self.SUB), self.SUB)


class FavoriteTests(PanelBase):
    def test_favorites_are_saved_and_ordered(self):
        self.assertEqual(prefs.favorites(self.ws), [])
        prefs.set_favorite(self.ws, "fibo_grid", True)
        prefs.set_favorite(self.ws, "mid_maker", True)
        prefs.set_favorite(self.ws, "fibo_grid", True)          # twice: once
        self.assertEqual(prefs.favorites(self.ws), ["fibo_grid", "mid_maker"])
        prefs.set_favorite(self.ws, "fibo_grid", False)
        self.assertEqual(prefs.favorites(self.ws), ["mid_maker"])
        prefs.set_font_size(self.ws, 14)                         # the other prefs stay
        self.assertEqual(prefs.favorites(self.ws), ["mid_maker"])

    def test_a_favorite_is_listed_first(self):
        root = self.ws.root / "packages"
        for name in ("mid_maker", "spread_band"):
            shutil.copytree(SAMPLES / name, root / name)
        rows = packages.entries(self.ws, root)
        last = rows[-1]
        favs = {last.package.name}
        ordered = packages.favorites_first(rows, favs)
        self.assertEqual(ordered[0].path, last.path)


class GatewayIdentityTests(PanelBase):
    """atjte.gateways.identity: what makes two gateways the same connection."""

    def test_identities_by_kind(self):
        from atjte.gateways import identity as gi
        ib = gi.identities("ibkr", {"host": "localhost", "port": 7496, "client_id": 7,
                                    "listen_port": 5660, "hedge": {"listen_port": 5662}},
                           {"ibkr_account": "U1234567"})
        labels = sorted(ib.values())
        self.assertIn("the TWS API session 127.0.0.1:7496, client id 7", labels)
        self.assertIn("the IBKR account (account main)", labels)
        self.assertIn("hedge port 5662", labels)
        same_session = gi.identities("ibkr", {"host": "127.0.0.1", "port": 7496,
                                              "client_id": 7}, {})
        self.assertTrue(set(same_session) <= set(ib))             # localhost = 127.0.0.1
        cx = gi.identities("ccxt", {"exchange": "binance", "accounts": ["main", "b"]},
                           {"binance_key": "K1", "binance_key_b": "K2"})
        self.assertEqual(sorted(cx.values()), ["the binance API key (account b)",
                                               "the binance API key (account main)"])
        mt = gi.identities("mt5", {}, {"mt5_login": "123", "mt5_server": "Demo"})
        self.assertEqual(list(mt.values()), ["the MT5 login"])
        self.assertEqual(gi.identities("mt5", {}, {}), {})         # nothing set: nothing
        for fps in (ib, cx, mt):
            for fp in fps:                                         # fingerprints only
                self.assertNotIn("U1234567", fp)
                self.assertEqual(len(fp), 64)

    def test_a_suggested_port_is_free_in_every_listed_workspace(self):
        from unittest import mock
        from atjte.panel import gateway_ctl as ctl
        other = workspace.ensure(self.ws_root / "other")
        _gateway(other, "ccxt", "kraken_spot", {"exchange": "kraken", "listen_port": 5650})
        _gateway(self.ws, "ccxt", "cb", {"exchange": "coinbase", "listen_port": 5651})
        with mock.patch.object(ctl, "_port_in_use", return_value=False):
            self.assertEqual(ctl.suggest_port(self.ws, "ccxt"), 5652)
        # a port something on the machine already listens on is skipped too
        with mock.patch.object(ctl, "_port_in_use", side_effect=lambda p: p == 5652):
            self.assertEqual(ctl.suggest_port(self.ws, "ccxt"), 5653)

    def test_instances_skip_removed(self):
        from atjte.gateways import identity as gi
        for sub in ("hyperliquid/hl_a", "_removed/hyperliquid/hl_old"):
            d = self.ws.gateways_dir / sub
            d.mkdir(parents=True)
            (d / "gateway.json").write_text("{}", encoding="utf-8")
        self.assertEqual([(i.kind, i.folder.name) for i in gi.instances(self.ws)],
                         [("hyperliquid", "hl_a")])



class ChartTests(PanelBase):
    """The chart's data: the candle cache, the fills as arrows, PnL by day."""

    def setUp(self) -> None:
        super().setUp()
        dest = self.imported()
        self.s = data.strategies(self.ws)[f"{dest.parent.parent.name}/{dest.name}"]
        self.now = int(time.time() // 3600 * 3600)

    def write_cache(self, hours: int, t: float) -> None:
        rows = [[(self.now - i * 3600) * 1000, 100.0, 101.0, 99.0, 100.5, 1.0]
                for i in range(hours, 0, -1)]
        path = bars.cache_file(self.ws, self.s, "1h")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"t": t, "bars": rows}), encoding="utf-8")

    def test_cache_name_and_staleness(self):
        path = bars.cache_file(self.ws, self.s, "1h")
        self.assertEqual(path.name, "hyperliquid_BTC-USDC-USDC_1h.json")
        self.assertTrue(path.is_relative_to(self.ws.data_dir))
        self.assertTrue(bars.needs_fetch(self.ws, self.s, "1h", 30))          # none yet
        self.write_cache(30 * 24, time.time())
        self.assertFalse(bars.needs_fetch(self.ws, self.s, "1h", 30))
        self.assertTrue(bars.needs_fetch(self.ws, self.s, "1h", 90))          # too short
        self.write_cache(30 * 24, time.time() - bars.STALE_S["1h"] - 1)
        self.assertTrue(bars.needs_fetch(self.ws, self.s, "1h", 30))          # stale

    def test_strategy_lines_reach_the_chart(self):
        """state()["chart_lines"] in the heartbeat: checked, then drawn; an
        old heartbeat's lines are the last run's (not live)."""
        self.assertEqual(bars.payload(self.ws, self.s, "1h", 30)["lines"], [])   # no bot yet
        hb = self.s.dir / data.STATE_NAME
        hb.write_text(json.dumps({"custom": {"chart_lines": [
            {"price": 126196.2, "label": "ATH", "kind": "high"},
            {"price": 96414.0, "label": "0.236", "kind": "level"},
            {"price": "x"}, {"price": -1}, {"price": float("nan")}, "junk",
            {"price": 50000, "label": "?", "kind": "weird"}]}}), encoding="utf-8")
        doc = bars.payload(self.ws, self.s, "1h", 30)
        self.assertEqual([(x["price"], x["label"], x["kind"]) for x in doc["lines"]],
                         [(126196.2, "ATH", "high"), (96414.0, "0.236", "level"),
                          (50000.0, "?", "level")])
        self.assertTrue(doc["lines_live"])
        old = time.time() - bars.LINES_FRESH_S - 10
        os.utime(hb, (old, old))
        doc = bars.payload(self.ws, self.s, "1h", 30)
        self.assertEqual(len(doc["lines"]), 3)
        self.assertFalse(doc["lines_live"])                     # a stopped bot's last lines

    def test_positions_every_market_and_totals(self):
        hb = self.s.dir / data.STATE_NAME
        hb.write_text(json.dumps({
            "pos_units": 0.2, "venue": {"symbol": self.s.symbol, "bid": 99.0, "ask": 101.0},
            "legs": {"perp": {"symbol": "BTC/USD:USD-310404", "pos_units": -0.15,
                              "bid": 98.0, "ask": 100.0}}}), encoding="utf-8")
        p = bars.payload(self.ws, self.s, "1h", 30)["positions"]
        self.assertTrue(p["live"])
        self.assertEqual([(r["leg"], r["side"], r["size"], r["mark"]) for r in p["rows"]],
                         [("main", "long", 0.2, 100.0), ("perp", "short", -0.15, 99.0)])
        self.assertAlmostEqual(p["rows"][0]["value"], 20.0)
        self.assertAlmostEqual(p["totals"]["net_size"], 0.05)            # same coin
        self.assertAlmostEqual(p["totals"]["value"], 20.0 - 14.85)
        self.assertAlmostEqual(p["totals"]["gross"], 20.0 + 14.85)
        old = time.time() - bars.LINES_FRESH_S - 10
        os.utime(hb, (old, old))                                         # the bot stopped
        p = bars.payload(self.ws, self.s, "1h", 30)["positions"]
        self.assertFalse(p["live"])
        self.assertEqual([r["mark"] for r in p["rows"]], [None, None])
        self.assertIsNone(p["totals"]["value"])

    def test_fills_carry_the_fair_value_they_were_booked_with(self):
        """fills_since: the bot's fair value at the fill last (2026-12-17)."""
        rep = reporting.Reporter(self.s.dir, {})
        rec = reporting.fill_record("hyperliquid", trade_id="f1", ts=time.time() - 30,
                                    side="sell", amount=0.01, price=60223.0)
        rec["fair"] = 60203.0
        rep.record_fill(rec)
        f = feed.fills_since(self.s, time.time() - 600)[0]
        self.assertEqual(f[8], 60203.0)

    def test_positions_carry_the_funding_and_since_when(self):
        """The funding payments the bot booked, summed: + received, - paid;
        and the first fill's time, the period of realized / fees / funding
        (2026-12-17)."""
        rep = reporting.Reporter(self.s.dir, {})
        t0 = time.time() - 7200
        rep.record_fill(reporting.fill_record("hyperliquid", trade_id="f1", ts=t0,
                                              side="buy", amount=0.01, price=7000.0))
        for i, usd in enumerate((0.12, -0.05)):
            rep.record_funding(reporting.funding_record("hyperliquid", ts=t0 + 3600 * (i + 1),
                                                        usd=usd, symbol=self.s.symbol,
                                                        id=f"funding:{i}"))
        p = bars.payload(self.ws, self.s, "1h", 30)["positions"]
        self.assertAlmostEqual(p["rows"][0]["funding"], 0.07)
        self.assertAlmostEqual(p["totals"]["funding"], 0.07)
        self.assertAlmostEqual(p["totals"]["since"], t0, places=0)

    def test_avg_entry_when_the_fee_came_off_the_coin(self):
        """A spot buy whose fee the venue took in the coin: the position is a
        little under the fills, and the average entry still shows."""
        rep = reporting.Reporter(self.s.dir, {})
        rep.record_fill(reporting.fill_record("okx", trade_id="t1", ts=time.time() - 30,
                                              side="buy", amount=0.0211707, price=46708.4))
        (self.s.dir / data.STATE_NAME).write_text(json.dumps({
            "pos_units": 0.0211633, "venue": {"symbol": self.s.symbol, "bid": 46700.0,
                                              "ask": 46702.0}}), encoding="utf-8")
        row = bars.payload(self.ws, self.s, "1h", 30)["positions"]["rows"][0]
        self.assertAlmostEqual(row["avg"], 46708.4)
        self.assertAlmostEqual(row["upnl"], (46701.0 - 46708.4) * 0.0211633)
        (self.s.dir / data.STATE_NAME).write_text(json.dumps({                # far off: none
            "pos_units": 0.03, "venue": {"symbol": self.s.symbol, "bid": 46700.0,
                                         "ask": 46702.0}}), encoding="utf-8")
        self.assertIsNone(bars.payload(self.ws, self.s, "1h", 30)["positions"]["rows"][0]["avg"])

    def test_month_and_year_to_date_every_market(self):
        now = time.time()
        for folder, gain in ((self.s.dir, 10.0), (self.s.dir / "legs" / "perp", -3.0)):
            rep = reporting.Reporter(folder, {})
            for i, (side, px) in enumerate((("buy", 100.0), ("sell", 100.0 + gain))):
                rep.record_fill(reporting.fill_record("okx", trade_id=f"{folder.name}{i}",
                                                      ts=now - 60 + i, side=side, amount=1.0,
                                                      price=px))
        p = data.period_pnl(self.s, now)
        self.assertAlmostEqual(p["mtd"], 7.0)
        self.assertAlmostEqual(p["ytd"], 7.0)
        self.assertEqual(data.period_pnl(self.s, now + 400 * 86400), {"mtd": 0.0, "ytd": 0.0})

    def test_symbol_name_and_market_inputs(self):
        m = self.s.manifest
        self.addCleanup(m.raw.pop, "symbol_name", None)
        self.addCleanup(m.raw.pop, "market_inputs", None)
        m.raw["symbol_name"] = "SPOT_SYMBOL"
        m.raw["market_inputs"] = ["HALF_SPREAD_BPS", "NOT_AN_INPUT"]
        secs = dict(data.settings_sections(self.s, self.ws))
        names = [st.name for st in secs["Strategy"]]
        self.assertEqual(names[names.index("SPOT_SYMBOL") + 1], "HALF_SPREAD_BPS")
        self.assertNotIn("HALF_SPREAD_BPS", [st.name for k, v in secs.items() if k != "Strategy"
                                             for st in v])
        s = data.strategies(self.ws)[self.s.key]
        self.assertIn(" + ", s.market)              # both markets in the list

    def test_docs_tab_text(self):
        """The Docs tab: the type's DOCS.md (else its description), then every
        input with this strategy's value."""
        md = data.strategy_docs(self.s, self.ws)
        self.assertIn("## Settings: this strategy's values", md)
        self.assertIn("**HALF_SPREAD_BPS**", md)
        self.assertNotIn("# Own docs", md)
        f = ct.type_dir(self.s.manifest.name, self.ws) / data.DOCS_FILE
        self.addCleanup(f.unlink, missing_ok=True)
        f.write_text("# Own docs\n\nHow it works.", encoding="utf-8")
        md = data.strategy_docs(self.s, self.ws)
        self.assertTrue(md.startswith("# Own docs"))
        self.assertIn("**HALF_SPREAD_BPS**", md)

    def test_orders_and_todays_fills_every_market(self):
        (self.s.dir / data.STATE_NAME).write_text(json.dumps({
            "pos_units": 0.0, "venue": {"symbol": self.s.symbol},
            "orders": [{"side": "buy", "price": 99.0, "size": 0.5, "purpose": "entry", "id": "a"}],
            "legs": {"perp": {"symbol": "BTC/USD:USD-1", "orders": [
                {"side": "sell", "price": 101.0, "size": 0.2, "purpose": "entry", "id": "b"}]}}}),
            encoding="utf-8")
        o = bars.open_orders(self.s)
        self.assertEqual([(r["leg"], r["side"], round(r["value"], 6)) for r in o["rows"]],
                         [("main", "buy", 49.5), ("perp", "sell", 20.2)])
        now = time.time()
        day = int(now // 86400) * 86400
        for folder, rows in ((self.s.dir, [(day - 60, "buy"), (day + 10, "sell")]),
                             (self.s.dir / "legs" / "perp", [(day + 20, "buy")])):
            rep = reporting.Reporter(folder, {})
            for i, (ts, side) in enumerate(rows):
                rep.record_fill(reporting.fill_record("okx", trade_id=f"{folder.name}{i}",
                                                      ts=ts, side=side, amount=0.1, price=100.0))
        f = bars.fills_today(self.s, now)
        self.assertEqual([(r["leg"], r["side"]) for r in f["rows"]],
                         [("perp", "buy"), ("main", "sell")])            # newest first, today only
        self.assertEqual(f["total"], 2)

    def test_markers_one_arrow_per_bar_and_side(self):
        t0 = self.now - 7200
        fills = [{"ts": t0 + 10, "side": "buy", "price": 100.0, "amount": 1},
                 {"ts": t0 + 20, "side": "buy", "price": 102.0, "amount": 3},
                 {"ts": t0 + 30, "side": "sell", "price": 105.0, "amount": 2},
                 {"ts": t0 + 3700, "side": "sell", "price": 106.0, "amount": -1},
                 {"ts": t0 - 99999, "side": "buy", "price": 1.0, "amount": 1},   # before
                 {"ts": t0, "side": "?", "price": 1.0, "amount": 1}]             # no side
        out = bars.markers(fills, 3600, t0 - 3600)
        self.assertEqual([(m["time"], m["side"], m["n"]) for m in out],
                         [(t0, "buy", 2), (t0, "sell", 1), (t0 + 3600, "sell", 1)])
        self.assertAlmostEqual(out[0]["price"], 101.5)        # size-weighted
        self.assertEqual(out[2]["amount"], 1.0)

    def test_payload(self):
        self.write_cache(48, time.time())
        rep = self.s.dir / "report"
        rep.mkdir()
        fills = [{"kind": "fill", "venue": "hyperliquid", "id": str(i), "symbol": SYMBOL,
                  "ts": self.now - 3600 * (10 - i), "side": "buy" if i % 2 else "sell",
                  "amount": 0.1, "price": 100.0 + i}
                 for i in range(6)]
        fills.append(dict(fills[0], id="x", symbol="ETH/USDC:USDC"))    # another market
        (rep / "trades.jsonl").write_text("".join(json.dumps(f) + "\n" for f in fills),
                                          encoding="utf-8")
        doc = bars.payload(self.ws, self.s, "1h", 7)
        self.assertEqual(len(doc["bars"]), 48)
        self.assertEqual(set(doc["bars"][0]), {"time", "open", "high", "low", "close"})
        self.assertEqual(doc["fills"], 6)
        self.assertEqual(len(doc["markers"]), 6)
        self.assertEqual(doc["key"], self.s.key)
        for d in doc["daily"]:
            self.assertEqual(set(d), {"date", "net", "cum"})

    def test_gateway_of_the_project(self):
        self.assertEqual(bars._gateway_of(self.s),
                         {"gateway_port": 5610, "account": "main", "network": "mainnet"})


class PresetTests(PanelBase):
    def test_file_checked(self):
        """A preset file: its own format, a name, a template, inputs of
        literal values; never the machine's routing or the run mode."""
        from atjte import presets
        ok = {"format": presets.FORMAT, "version": 1, "name": "tight",
              "template": {"name": "mid_maker"}, "inputs": {"HALF_SPREAD_BPS": 2.0}}
        p = presets.parse(ok)
        self.assertEqual((p.template, p.market_text), ("mid_maker", "any market"))
        for bad in ({**ok, "format": "x"}, {**ok, "version": 99}, {**ok, "name": "Bad"},
                    {**ok, "template": {}}, {**ok, "inputs": {"LIVE_TRADING": True}},
                    {**ok, "inputs": {"GATEWAY": "hl"}}, {**ok, "inputs": {"X": {"a": 1}}}):
            with self.assertRaises(presets.PresetError, msg=bad):
                presets.parse(bad)
        presets.save(self.ws, p)
        with self.assertRaisesRegex(presets.PresetError, "already has"):
            presets.save(self.ws, p)
        presets.save(self.ws, p, replace=True)
        (presets.presets_dir(self.ws) / "mid_maker" / "junk.json").write_text(
            "{", encoding="utf-8")
        self.assertEqual([x.name for x in presets.list_presets(self.ws)], ["tight"])
        # checked against the template: unknown dropped, invalid refused
        m = ct.load_manifest(self.pkg)
        p.inputs = {"HALF_SPREAD_BPS": 2.0, "GONE": 1, "MAX_DAILY_LOSS_USD": None,
                    "MAX_DAILY_VOLUME_USD": 5000.0}
        values, warns = presets.check_inputs(p, m, data.ENGINE_SPECS)
        self.assertEqual(values, {"HALF_SPREAD_BPS": 2.0, "MAX_DAILY_VOLUME_USD": 5000.0})
        self.assertEqual(len(warns), 1)
        self.assertIn("GONE", warns[0])
        p.inputs = {"HALF_SPREAD_BPS": 0.1}
        with self.assertRaisesRegex(presets.PresetError, "at least 0.5"):
            presets.check_inputs(p, m)
        p.code_hash = "a" * 64
        self.assertIn("older code", presets.code_note(p, "b" * 64))
        self.assertEqual(presets.code_note(p, "a" * 64), "")

    def test_rename_and_remove(self):
        from atjte import presets
        p = presets.Preset("one", "mid_maker", {"HALF_SPREAD_BPS": 2.0})
        presets.save(self.ws, p)
        presets.save(self.ws, presets.Preset("two", "mid_maker", {}))
        with self.assertRaisesRegex(presets.PresetError, "already has"):
            presets.rename(self.ws, "mid_maker", "one", "two")
        q = presets.rename(self.ws, "mid_maker", "one", "uno")
        self.assertEqual(presets.load(q.path).name, "uno")
        self.assertEqual([x.name for x in presets.list_presets(self.ws)], ["two", "uno"])
        gone = presets.remove(self.ws, "mid_maker", "two")
        self.assertTrue(gone.is_file())
        self.assertIn(presets.REMOVED, gone.parts)
        self.assertEqual([x.name for x in presets.list_presets(self.ws)], ["uno"])
        presets.save(self.ws, presets.Preset("two", "mid_maker", {}))
        again = presets.remove(self.ws, "mid_maker", "two")          # a second one kept too
        self.assertNotEqual(again, gone)

    def test_save_and_add(self):
        """Save strategy keeps the settings and the market, never the
        gateway; a strategy added from it is a copy in DRY RUN, placed on
        the ONE gateway free to trade its symbol, else unassigned with the
        symbol as a hint that owns nothing."""
        from atjte import presets, settings_io
        dest = self.imported()                                   # hl_main trades SYMBOL
        proj = dest.parent.parent
        settings_io.write_settings(dest / "strategy_settings.py", {
            "HALF_SPREAD_BPS": "3.5", "ORDER_SIZE_UNITS": "0.01",
            "MAX_POSITION_UNITS": "0.05"})
        settings_io.append_settings(dest / "strategy_settings.py",
                                    {"MAX_DAILY_VOLUME_USD": ("20000.0", "")})
        p = importer.save_preset(self.ws, proj, "btc_tight")
        raw = json.loads(presets.preset_path(self.ws, "mid_maker", "btc_tight")
                         .read_text(encoding="utf-8"))
        self.assertEqual(raw["market"], {"exchange": "hyperliquid", "symbol": SYMBOL,
                                         "market_kind": "swap"})
        self.assertEqual(raw["inputs"]["HALF_SPREAD_BPS"], 3.5)
        self.assertEqual(raw["inputs"]["MAX_DAILY_VOLUME_USD"], 20000.0)
        self.assertNotIn("MAX_DAILY_LOSS_USD", raw["inputs"])      # unset: left out
        self.assertFalse({"ACCOUNT", "VENUE_CLIENT", "LIVE_TRADING"} & set(raw["inputs"]))
        self.assertEqual(raw["metadata"]["from"], proj.name)
        # hl_main is taken (the original trades it): a hint, unassigned
        new, notes = importer.add_preset(self.ws, self.pkg, p)
        p2 = new.parent.parent
        self.assertEqual(p2.name, "btc_tight")
        self.assertIn("no gateway here can take", notes[0])
        lit = read_literals(p2 / "project_settings.py")
        self.assertEqual((lit["SYMBOL_VENUE"], lit["EXCHANGE_ID"], lit["SAVED_STRATEGY"]),
                         (SYMBOL, "hyperliquid", "btc_tight"))
        own = read_literals(new / "strategy_settings.py")
        self.assertEqual((own["HALF_SPREAD_BPS"], own["MAX_DAILY_VOLUME_USD"],
                          own["LIVE_TRADING"]), (3.5, 20000.0, False))
        s = data.strategies(self.ws)[f"btc_tight/{new.name}"]
        self.assertFalse(s.assigned)
        self.assertEqual(importer.project_legs(lit), [])             # a hint owns nothing
        made = {st.name: st.value for _c, items in data.settings_sections(s, self.ws)
                for st in items}
        self.assertEqual((made["SYMBOL"], made["SAVED_STRATEGY"]), (SYMBOL, "btc_tight"))
        # a second gateway: picking it keeps the hint as the market
        _gateway(self.ws, "hyperliquid", "hl_sub", {"listen_port": 5611, "accounts": ["sub"]},
                 markets=[{"symbol": SYMBOL, "kind": "swap"}])
        importer.switch_gateway(self.ws, p2, "hl_sub")
        lit = read_literals(p2 / "project_settings.py")
        self.assertEqual((lit["SYMBOL_VENUE"], lit["ACCOUNT"], lit["UNIT_LABEL"]),
                         (SYMBOL, "sub", "BTC"))
        self.assertTrue(data.strategies(self.ws)[f"btc_tight/{new.name}"].assigned)
        # a third gateway, free: the next one goes straight onto it
        _gateway(self.ws, "hyperliquid", "hl_three", {"listen_port": 5612,
                                                      "accounts": ["three"]},
                 markets=[{"symbol": SYMBOL, "kind": "swap"}])
        new3, notes = importer.add_preset(self.ws, self.pkg, p)
        self.assertEqual(new3.parent.parent.name, "btc_tight_2")
        self.assertIn("through hl_three", notes[0])
        self.assertTrue(data.strategies(self.ws)[f"btc_tight_2/{new3.name}"].assigned)
        # an invalid value refuses the preset, writing nothing
        p.inputs["HALF_SPREAD_BPS"] = 9999
        with self.assertRaisesRegex(ValueError, "at most 500"):
            importer.add_preset(self.ws, self.pkg, p)
        self.assertFalse((self.ws.strategies_dir / "btc_tight_3").exists())


class AddRulesTests(PanelBase):
    def test_switch_gateway(self):
        """The Settings tab's GATEWAY: another gateway that can carry the
        market is written into the project; one that cannot is refused."""
        dest = self.imported()
        _gateway(self.ws, "hyperliquid", "hl_sub", {"listen_port": 5611, "accounts": ["sub"]},
                 markets=[{"symbol": SYMBOL, "kind": "swap"}])
        _gateway(self.ws, "hyperliquid", "hl_eth", {"listen_port": 5612, "accounts": ["x"]},
                 markets=[{"symbol": "ETH/USDC:USDC", "kind": "swap"}])
        proj = dest.parent.parent
        cur, names = importer.gateway_choices(self.ws, proj)
        # every gateway it can trade through, whatever it lists
        self.assertEqual((cur, names), ("hl_main", ["hl_eth", "hl_main", "hl_sub"]))
        s = data.strategies(self.ws)[f"{proj.name}/{dest.name}"]
        st = next(x for _c, items in data.settings_sections(s, self.ws) for x in items
                  if x.name == "GATEWAY")
        edit.save(s, st, "hl_sub", edit.digest(s))
        lit = read_literals(proj / "project_settings.py")
        self.assertEqual(lit["ACCOUNT"], "sub")
        self.assertEqual(lit["VENUE_CLIENT_OPTIONS"]["gateway_port"], 5611)
        self.assertEqual(lit["SYMBOL_VENUE"], SYMBOL)                    # kept: listed there
        # a gateway without its market: the symbol is cleared, then picked
        importer.switch_gateway(self.ws, proj, "hl_eth")
        lit = read_literals(proj / "project_settings.py")
        self.assertEqual((lit["SYMBOL_VENUE"], lit["ACCOUNT"]), ("", "x"))
        with self.assertRaises(ValueError):
            importer.set_symbol(self.ws, proj, SYMBOL)                    # not listed there
        importer.set_symbol(self.ws, proj, "ETH/USDC:USDC")
        lit = read_literals(proj / "project_settings.py")
        self.assertEqual((lit["SYMBOL_VENUE"], lit["UNIT_LABEL"], lit["MARKET_KIND"]),
                         ("ETH/USDC:USDC", "ETH", "swap"))
        # no gateway again: unassigned
        importer.switch_gateway(self.ws, proj, None)
        s = data.strategies(self.ws)[f"{proj.name}/{dest.name}"]
        self.assertFalse(s.assigned)
        with self.assertRaises(ValueError):
            importer.set_symbol(self.ws, proj, "ETH/USDC:USDC")           # no gateway
        self.assertEqual(importer.unique_name(self.ws, proj.name), proj.name + "_2")

    def test_symbol_taken_and_running(self):
        """One project per market + account: a symbol another project trades
        on that account is not offered, and refused; a running bot's
        gateway / symbol may be changed (it keeps the old ones until restarted)."""
        dest = self.imported()                       # hl_main / main trades SYMBOL
        other = importer.add(self.ws, self.pkg)
        proj = other.parent.parent
        self.assertNotEqual(proj, dest.parent.parent)
        importer.switch_gateway(self.ws, proj, "hl_main")
        ch = importer.symbol_choices(self.ws, proj)["hl_main"]
        self.assertEqual(ch.symbols, [])
        self.assertEqual(ch.taken, {SYMBOL: importer.Owner(dest.parent.parent.name)})
        with self.assertRaises(ValueError):
            importer.set_symbol(self.ws, proj, SYMBOL)
        (dest / data.STATE_NAME).write_text("{}", encoding="utf-8")      # its bot runs
        s = data.strategies(self.ws)[f"{dest.parent.parent.name}/{dest.name}"]
        st = next(x for _c, items in data.settings_sections(s, self.ws) for x in items
                  if x.name == "SYMBOL")
        self.assertIsNone(edit.problem(s, st, None))
        importer.switch_gateway(self.ws, dest.parent.parent, None)      # not refused
        with self.assertRaises(ValueError):                              # renaming still is
            importer.rename_project(self.ws, dest.parent.parent, "renamed")

    def test_spot_type_not_offered_cfds(self):
        """A spot strategy is never offered a gateway listing no spot market
        (an MT5 terminal's CFDs)."""
        import json as _json
        man = self.pkg / "strategy.json"
        raw = _json.loads(man.read_text(encoding="utf-8"))
        raw["legs"]["venue"]["market_kind"] = "spot"
        man.write_text(_json.dumps(raw), encoding="utf-8")
        d = _gateway(self.ws, "mt5", "term", {"listen_port": 5626})
        (d / "symbols.json").write_text(_json.dumps({"symbols": ["BTCUSD"]}), encoding="utf-8")
        _gateway(self.ws, "ccxt", "kr", {"listen_port": 5650, "exchange": "kraken"})
        dest = importer.add(self.ws, self.pkg)
        cur, names = importer.gateway_choices(self.ws, dest.parent.parent)
        self.assertEqual((cur, names), (None, ["kr"]))
        importer.switch_gateway(self.ws, dest.parent.parent, "kr")
        self.assertIsNone(importer.symbol_choices(self.ws, dest.parent.parent)["kr"].symbols)
        importer.set_symbol(self.ws, dest.parent.parent, "BTC/USD")       # typed: no list
        s = data.strategies(self.ws)[f"{dest.parent.parent.name}/{dest.name}"]
        self.assertTrue(s.assigned)
        self.assertEqual((s.exchange, s.symbol, s.unit_label), ("kraken", "BTC/USD", "BTC"))

    def _manifest(self, **venue):
        import json as _json
        man = self.pkg / "strategy.json"
        raw = _json.loads(man.read_text(encoding="utf-8"))
        raw["legs"]["venue"] = venue
        man.write_text(_json.dumps(raw), encoding="utf-8")

    def test_type_supported_only_on(self):
        """A template may say it runs ONLY on some gateways / symbols: the
        panel offers nothing else, and the bot refuses to start elsewhere."""
        from atjte import runtime
        self._manifest(market_kind="swap", supported={"gateways": ["hl_two"],
                                                      "symbols": ["ETH/USDC:USDC"]})
        self.hl_gateway()
        _gateway(self.ws, "hyperliquid", "hl_two", {"listen_port": 5611, "accounts": ["main"]},
                 markets=[{"symbol": SYMBOL, "kind": "swap"},
                          {"symbol": "ETH/USDC:USDC", "kind": "swap"}])
        proj = importer.add(self.ws, self.pkg).parent.parent
        self.assertEqual(importer.gateway_choices(self.ws, proj), (None, ["hl_two"]))
        with self.assertRaisesRegex(ValueError, "only through hl_two"):
            importer.switch_gateway(self.ws, proj, "hl_main")
        importer.switch_gateway(self.ws, proj, "hl_two")
        self.assertEqual(importer.symbol_choices(self.ws, proj)["hl_two"].symbols,
                         ["ETH/USDC:USDC"])
        with self.assertRaisesRegex(ValueError, "only on ETH"):
            importer.set_symbol(self.ws, proj, SYMBOL)
        importer.set_symbol(self.ws, proj, "ETH/USDC:USDC")
        # the bot's own check: here fine, on another symbol refused
        m = ct.load_manifest(self.pkg)
        sdir = next((proj / "strategies").iterdir())
        workspace.set_current(self.ws)
        self.assertEqual(runtime._custom_market_errors(m, sdir), [])
        from atjte import settings_io
        settings_io.write_settings(proj / "project_settings.py",
                                   {"SYMBOL_VENUE": repr(SYMBOL)})
        errs = runtime._custom_market_errors(m, sdir)
        self.assertEqual(len(errs), 1)
        self.assertIn("runs only on ETH/USDC:USDC", errs[0])
        # a gateway named by its venue id or kind matches too
        leg = m.legs["venue"]
        self.assertFalse(ct.gateway_supported(leg, "hl_main", "hyperliquid", "hyperliquid"))
        self.assertTrue(ct.gateway_supported({"supported": {"gateways": ["hyperliquid"]}},
                                             "hl_main", "hyperliquid", "hyperliquid"))
        with self.assertRaises(ct.ManifestError):
            self._manifest(market_kind="swap", supported={"venues": ["x"]})
            ct.load_manifest(self.pkg)

    def test_hedge_leg_owns_its_symbol(self):
        """One project per symbol per gateway, quote or hedge: an MT5 symbol
        a cross-exchange project hedges on that terminal is not offered."""
        import json as _json
        d = _gateway(self.ws, "mt5", "term", {"listen_port": 5626})
        (d / "symbols.json").write_text(_json.dumps({"symbols": ["BTCUSD", "EURUSD"]}),
                                        encoding="utf-8")
        arb = self.ws.strategies_dir / "arb_btc"
        arb.mkdir(parents=True)
        (arb / "project_settings.py").write_text(
            "ENGINE = 'arb'\nEXCHANGE_ID = 'hyperliquid'\nSYMBOL_VENUE = 'BTC/USDC:USDC'\n"
            "ACCOUNT = 'other'\nSYMBOL_MT5 = 'BTCUSD'\n"
            "MT5_CLIENT = 'atjte.clients.gateway.MT5GatewayClient'\n"
            "MT5_CLIENT_OPTIONS = {'gateway_host': '127.0.0.1', 'gateway_port': 5626}\n",
            encoding="utf-8")
        proj = importer.add(self.ws, self.pkg).parent.parent
        importer.switch_gateway(self.ws, proj, "term")
        ch = importer.symbol_choices(self.ws, proj)["term"]
        self.assertEqual(ch.symbols, ["EURUSD"])
        self.assertEqual(ch.taken, {"BTCUSD": importer.Owner("arb_btc", "hedge")})
        with self.assertRaisesRegex(ValueError, "hedge leg"):
            importer.set_symbol(self.ws, proj, "BTCUSD")
        importer.set_symbol(self.ws, proj, "EURUSD")
        # the other way round: the stock MT5 client without a port is 5620's
        lit = {"SYMBOL_MT5": "XAUUSD", "MT5_CLIENT_OPTIONS": {}}
        self.assertEqual(importer.project_legs(lit),
                         [("hedge", {("port", importer.MT5_DEFAULT_PORT, "XAUUSD")})])
        self.assertEqual(importer.project_legs({**lit, "ENGINE": "single"}), [])

    def test_duplicate(self):
        """Duplicate: the same settings in a new project, unassigned and in
        DRY RUN, with no state of the original."""
        from atjte import settings_io
        dest = self.imported()
        proj = dest.parent.parent
        settings_io.write_settings(dest / "strategy_settings.py", {
            "HALF_SPREAD_BPS": "4.0", "LIVE_TRADING": "True"})
        (dest / data.STATE_NAME).write_text("{}", encoding="utf-8")
        (dest / "report").mkdir()
        new = importer.duplicate_project(self.ws, proj)
        self.assertEqual(new.parent.parent.name, proj.name + "_2")
        own = read_literals(new / "strategy_settings.py")
        self.assertEqual((own["HALF_SPREAD_BPS"], own["LIVE_TRADING"]), (4.0, False))
        lit = read_literals(new.parent.parent / "project_settings.py")
        self.assertEqual((lit["SYMBOL_VENUE"], lit["VENUE_CLIENT"], lit["ACCOUNT"]), ("", "", ""))
        self.assertFalse((new / data.STATE_NAME).exists() or (new / "report").exists())
        s = data.strategies(self.ws)[f"{proj.name}_2/{new.name}"]
        self.assertFalse(s.assigned)
        self.assertEqual(s.manifest.name, "mid_maker")


if __name__ == "__main__":
    unittest.main()


class QuoteCcyTests(unittest.TestCase):
    def test_the_quote_currency_of_a_symbol(self):
        from atjte.panel import webapp as A
        self.assertEqual(A.quote_ccy("XYZ-SP500/USDC:USDC"), "USDC")
        self.assertEqual(A.quote_ccy("XAU/USD:USD-310502"), "USD")
        self.assertEqual(A.quote_ccy("USDC/EUR"), "EUR")
        self.assertEqual((A.quote_ccy(""), A.quote_ccy(None)), ("", ""))
