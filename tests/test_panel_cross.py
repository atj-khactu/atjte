"""Cross-Exchange strategies on the Strategy Panel (2026-12-18): the
futures_grid sample (XYZ-SP500 on Hyperliquid, hedged in MES on an IBKR
gateway's hedge side) imported, its four picks made on Settings, checked by
the bot itself, and its arb heartbeat shown as the panel shows a single
engine's (status, open orders, POSITIONS with the hedge row and the implied
rate)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

from atjte import workspace
from atjte.literals import read_literals
from atjte.panel import bars, data, edit, importer, webactions
from atjte.panel.webactions import ActionError

from tests.test_panel import SAMPLES, PanelBase, _gateway

PERP = "XYZ-SP500/USDC:USDC"
MES = "MES202703"


class CrossExchangeTests(PanelBase):
    def setUp(self):
        super().setUp()
        self.pkg = self.tmp / "pkgs" / "futures_grid"
        shutil.copytree(SAMPLES / "futures_grid", self.pkg)
        _gateway(self.ws, "hyperliquid", "hl_main", {"listen_port": 5610, "accounts": ["main"]},
                 markets=[{"symbol": PERP, "kind": "swap"}])
        _gateway(self.ws, "ibkr", "ib_live", {
            "network": "live", "listen_port": 5661, "accounts": ["main"],
            "hedge": {"listen_port": 5662, "account": "main",
                      "symbols": [{"sec_type": "FUT", "symbol": "MES", "exchange": "CME",
                                   "expiry": "202703"}]}})

    def imported(self) -> data.Strategy:
        chk = importer.check(self.ws, self.pkg)
        self.assertTrue(chk.cross and chk.importable and chk.ok)
        dest = importer.run(self.ws, self.pkg, chk.code_hash, "sp500_mes")
        return data.strategies(self.ws)[f"sp500_mes/{dest.name}"]

    def form_rows(self, s):
        return {f"{cat}:{x.name}": x for cat, items in data.settings_sections(s, self.ws)
                for x in items}

    def assign(self, s, hedge_symbol=MES) -> data.Strategy:
        rows = self.form_rows(s)
        rk = {x.kind: k for k, x in rows.items()
              if x.kind in ("gateway", "symbol", "hedge_gateway", "hedge_symbol")}
        msg = webactions.strategy_save(self.ws, {
            "id": s.key, "digest": edit.digest(s), "changes": {
                rk["gateway"]: {"value": "hl_main"}, rk["symbol"]: {"raw": PERP},
                rk["hedge_gateway"]: {"value": "ib_live"},
                rk["hedge_symbol"]: {"raw": hedge_symbol}}})
        self.assertIn("HEDGE_SYMBOL", msg)
        return data.strategies(self.ws)[s.key]

    def test_imported_unassigned_on_the_arb_engine(self):
        s = self.imported()
        self.assertEqual(s.engine, "arb")
        self.assertTrue(s.cross)
        self.assertFalse(s.assigned)
        lit = read_literals(s.project_dir / "project_settings.py")
        self.assertEqual(lit["ENGINE"], "arb")
        self.assertEqual((lit["SYMBOL_MT5"], lit["MT5_CLIENT"], lit["SIZE_UNIT"]), ("", "", "units"))
        self.assertGreaterEqual(lit["MT5_MAGIC"], importer.MT5_MAGIC_BASE)
        self.assertIn("pick its QUOTE_GATEWAY, QUOTE_SYMBOL, HEDGE_GATEWAY and HEDGE_SYMBOL",
                      edit.live_problem(s))

    def test_the_two_legs_are_the_quote_and_the_hedge(self):
        """A pair trade's Settings name its legs: QUOTE_GATEWAY / QUOTE_SYMBOL
        (the venue it quotes on) and HEDGE_GATEWAY / HEDGE_SYMBOL."""
        s = self.imported()
        legs = {x.kind: x.name for x in self.form_rows(s).values()
                if x.kind in ("gateway", "symbol", "hedge_gateway", "hedge_symbol")}
        self.assertEqual(legs, {"gateway": "QUOTE_GATEWAY", "symbol": "QUOTE_SYMBOL",
                                "hedge_gateway": "HEDGE_GATEWAY", "hedge_symbol": "HEDGE_SYMBOL"})
        with self.assertRaises(ActionError) as e:      # a symbol before its gateway
            webactions.strategy_save(self.ws, {"id": s.key, "digest": edit.digest(s),
                                               "changes": {"Quote Asset:QUOTE_SYMBOL": {"raw": PERP}}})
        self.assertIn("pick a QUOTE_GATEWAY first", str(e.exception))
        s = self.assign(s)
        self.assertTrue(s.assigned)
        # each leg in its own section, right below the strategy's own
        secs = [(cat, [x.name for x in items]) for cat, items in data.settings_sections(s, self.ws)]
        self.assertEqual([c for c, _ in secs[:3]], ["Strategy", "Quote Asset", "Hedge Asset"])
        self.assertEqual(secs[0][1], ["NAME", "STRATEGY_TYPE", "LIVE_TRADING", "CLOSE_ONLY"])
        self.assertEqual(secs[1][1], ["QUOTE_GATEWAY", "QUOTE_SYMBOL", "EXCHANGE_ID", "MARKET_KIND",
                                      "ACCOUNT", "UNIT_LABEL", "gateway port", "network"])
        self.assertEqual(secs[2][1], ["HEDGE_GATEWAY", "HEDGE_SYMBOL", "hedge port"])
        self.assertEqual(dict(secs)["Risk Settings"], ["MAX_DAILY_LOSS_USD", "MAX_DAILY_VOLUME_USD"])
        self.assertNotIn("MAX_DAILY_VOLUME_USD", dict(secs).get(data.ENGINE_SECTION, []))
        self.assertEqual({x.name: x.value for x in self.form_rows(s).values()
                          if x.name in ("QUOTE_GATEWAY", "QUOTE_SYMBOL")},
                         {"QUOTE_GATEWAY": "hl_main", "QUOTE_SYMBOL": PERP})

    def test_settings_pick_the_hedge_gateway_and_symbol(self):
        s = self.imported()
        rows = self.form_rows(s)
        hg = next(x for x in rows.values() if x.kind == "hedge_gateway")
        self.assertEqual(hg.spec.choices, ("ib_live",))
        hs = next(x for x in rows.values() if x.kind == "hedge_symbol")
        self.assertEqual(hs.options["ib_live"].symbols, [MES])
        # the engine rows are the arb engine's own settings only
        arb = data.engine_defaults("arb")
        self.assertTrue(all(x.name in arb for x in rows.values() if x.kind == "engine"))
        form = webactions.strategy_form(self.ws, s.key)
        self.assertEqual(form["hedge_symbols"]["ib_live"]["symbols"], [MES])
        self.assertTrue(form["cross"])

        s = self.assign(s)
        self.assertTrue(s.assigned)
        self.assertEqual(s.hedge_symbol, MES)
        self.assertEqual(s.hedge_port, 5662)
        self.assertTrue(s.market.startswith(f"{PERP} · Hyperliquid"))
        self.assertTrue(s.market.endswith(f" vs {MES}"))
        lit = read_literals(s.project_dir / "project_settings.py")
        self.assertEqual(lit["MT5_CLIENT"], "atjte.clients.gateway.IbkrHedgeGatewayClient")
        self.assertEqual(lit["MT5_CLIENT_OPTIONS"]["gateway_port"], 5662)
        self.assertEqual(lit["SYMBOL_VENUE"], PERP)
        # one project per hedge book: a second import cannot take MES there
        dest2 = importer.run(self.ws, self.pkg, importer.check(self.ws, self.pkg).code_hash,
                             "sp500_mes_2")
        s2 = data.strategies(self.ws)[f"sp500_mes_2/{dest2.name}"]
        self.assertEqual(importer.hedge_symbol_choices(self.ws, s2.project_dir)["ib_live"].symbols,
                         [])
        with self.assertRaises(ValueError):
            importer.switch_hedge(self.ws, s2.project_dir, "ib_live")
            importer.set_hedge_symbol(self.ws, s2.project_dir, MES)

    def test_a_symbol_the_hedge_gateway_lacks_is_refused(self):
        s = self.imported()
        with self.assertRaises(ActionError) as cm:
            self.assign(s, hedge_symbol="MESH7")
        self.assertIn("not a hedge symbol of ib_live", str(cm.exception))

    def test_the_bot_accepts_the_project(self):
        s = self.assign(self.imported())
        from atjte import settings_io
        settings_io.write_settings(s.dir / "strategy_settings.py", {
            "GRID_LEVEL_UNITS": "5.0", "MAX_POSITION_UNITS": "10.0", "MAX_SHORT_UNITS": "10.0"})
        env = {**os.environ, workspace.ENV_HOME: str(self.ws.root)}
        r = subprocess.run([sys.executable, "-m", "atjte", "bot", str(s.dir), "--check"],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        rep = json.loads(r.stdout[r.stdout.index("{"):])
        self.assertEqual(rep["SYMBOL_MT5"], MES)
        self.assertEqual(rep["custom"]["base"], "cross_exchange")

    def test_the_arb_heartbeat_on_main(self):
        s = self.assign(self.imported())
        (s.dir / data.STATE_NAME).write_text(json.dumps({
            "alive": True, "pid": 1, "live_trading": False, "session_open": True,
            "pos_units": 5.0, "venue": {"symbol": PERP, "bid": 7183.6, "ask": 7183.7},
            "mt5": {"symbol": MES, "bid": 7252.5, "ask": 7252.75, "mid": 7252.625},
            "mt5_net_units": -5.0, "hedge_ok": True, "hedge_enabled": True,
            "quotes": {"exit-sell-1": {"order_id": "o1", "side": "sell", "purpose": "exit",
                                       "price": 7186.0, "amount": 5.0}},
            "intents_dry_run": None, "risk": {"pnl": 1.5, "day": "2026-12-18"},
            "custom": {"centre": -67.0}}), encoding="utf-8")
        st = data.status(s)
        self.assertTrue(st["running"])
        self.assertTrue(st["quoting"])
        self.assertEqual(st["position"], 5.0)
        orders = bars.open_orders(s)["rows"]
        self.assertEqual([(o["side"], o["price"], o["size"]) for o in orders],
                         [("sell", 7186.0, 5.0)])
        p = bars.positions(s)
        rows = {r["leg"]: r for r in p["rows"]}
        self.assertEqual((rows["hedge"]["symbol"], rows["hedge"]["size"]), (MES, -5.0))
        self.assertAlmostEqual(rows["hedge"]["mark"], 7252.625)
        self.assertEqual(p["totals"]["net_size"], 0.0)          # hedged: flat net
        imp = rows["main"]["implied"]
        self.assertEqual((imp["symbol"], imp["expiry"]), (MES, "2027-03-19"))
        # Hyperliquid offline here: against the perp's own mid, and said so
        self.assertEqual((imp["spot"], imp["spot_source"]), (7183.65, "the perp's mid"))
        # a gate shut: not quoting, said why
        doc = json.loads((s.dir / data.STATE_NAME).read_text(encoding="utf-8"))
        doc.update(session_open=False, hedge_ok=False)
        (s.dir / data.STATE_NAME).write_text(json.dumps(doc), encoding="utf-8")
        st = data.status(s)
        self.assertFalse(st["quoting"])
        self.assertEqual(st["message"], "session closed; hedge not OK")

    def test_duplicate_takes_a_hedge_book_of_its_own(self):
        s = self.assign(self.imported())
        old = read_literals(s.project_dir / "project_settings.py")["MT5_MAGIC"]
        dest = importer.duplicate_project(self.ws, s.project_dir)
        lit = read_literals(dest.parent.parent / "project_settings.py")
        self.assertEqual((lit["SYMBOL_MT5"], lit["MT5_CLIENT"], lit["MT5_CLIENT_OPTIONS"]),
                         ("", "", {}))
        self.assertGreater(lit["MT5_MAGIC"], old)

    def test_a_saved_strategy_keeps_the_arb_engines_settings(self):
        s = self.assign(self.imported())
        vals = importer.preset_values(s)
        self.assertIn("CARRY_ANNUAL_PCT", vals)
        arb = data.engine_defaults("arb")
        names = {sp.name for sp in data.ENGINE_SPECS}
        self.assertTrue(all(k in arb for k in vals if k in names and k not in
                            {i.name for i in s.manifest.inputs}))

    def test_library_arb_projects_stay_off_main(self):
        """An arb project of the library's own types has no manifest: not listed."""
        proj = self.ws.strategies_dir / "old_arb"
        (proj / "strategies" / "grid_bot").mkdir(parents=True)
        from atjte import templates
        shutil.copyfile(templates.project_settings_template("arb"), proj / "project_settings.py")
        (proj / "strategies" / "grid_bot" / "strategy_settings.py").write_text(
            "STRATEGY_TYPE = 'grid'\nLIVE_TRADING = False\n", encoding="utf-8")
        self.assertFalse(any(k.startswith("old_arb/") for k in data.strategies(self.ws)))
        self.assertTrue(time.time())
