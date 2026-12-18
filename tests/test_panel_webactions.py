"""atjte.panel.webactions — what the web panel (/web) changes, in a temporary
workspace with the mid_maker sample imported (test_panel's PanelBase). No bot
or gateway process is ever started here."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel import SYMBOL, PanelBase  # noqa: E402

from atjte.panel import data, edit, webactions, webapp  # noqa: E402
from atjte.panel.webapp import ActionError  # noqa: E402


class StrategyFormTests(PanelBase):
    def setUp(self) -> None:
        super().setUp()
        self.dest = self.imported()
        self.key = f"{self.dest.parent.parent.name}/{self.dest.name}"
        self.s = data.strategies(self.ws)[self.key]

    def form(self):
        return webactions.strategy_form(self.ws, self.key)

    def row(self, form, name):
        return next(x for sec in form["sections"] for x in sec["settings"] if x["name"] == name)

    def save(self, changes, **kw):
        body = {"what": "strategy", "action": "save", "id": self.key,
                "digest": self.form()["digest"], "changes": changes, **kw}
        return webactions.run(self.ws, body)

    def test_the_form(self):
        f = self.form()
        self.assertEqual(f["key"], self.key)
        self.assertFalse(f["running"])
        size = self.row(f, "ORDER_SIZE_UNITS")
        self.assertTrue(size["editable"])
        self.assertTrue(size["rk"].endswith(":ORDER_SIZE_UNITS"))
        live = self.row(f, "LIVE_TRADING")
        self.assertEqual(live["kind"], "live")
        self.assertIsNotNone(live["choices"])
        self.assertIn("hl_main", f["symbols"])
        json.dumps(f)                                            # all of it goes to the page
        self.assertIsNone(webactions.strategy_form(self.ws, "../../etc"))

    def test_a_save_writes_through_edit(self):
        rk = self.row(self.form(), "ORDER_SIZE_UNITS")["rk"]
        msg = self.save({rk: {"raw": "0.0123"}})
        self.assertIn("ORDER_SIZE_UNITS", msg)
        self.assertEqual(self.row(self.form(), "ORDER_SIZE_UNITS")["value"], 0.0123)

    def test_a_bad_value_saves_nothing(self):
        f = self.form()
        size, mx = self.row(f, "ORDER_SIZE_UNITS"), self.row(f, "MAX_POSITION_UNITS")
        before = self.dest.joinpath("strategy_settings.py").read_text(encoding="utf-8")
        with self.assertRaises(ActionError):
            self.save({size["rk"]: {"raw": "0.5"}, mx["rk"]: {"raw": "abc"}})
        self.assertEqual(self.dest.joinpath("strategy_settings.py").read_text(encoding="utf-8"),
                         before)

    def test_a_stale_page_is_refused(self):
        rk = self.row(self.form(), "ORDER_SIZE_UNITS")["rk"]
        with self.assertRaises(ActionError) as e:
            webactions.run(self.ws, {"what": "strategy", "action": "save", "id": self.key,
                                     "digest": "old", "changes": {rk: {"raw": "1"}}})
        self.assertIn("changed since", str(e.exception))

    def test_live_needs_its_own_confirmation(self):
        rk = self.row(self.form(), "LIVE_TRADING")["rk"]
        with self.assertRaises(ActionError):
            self.save({rk: {"value": True}})
        self.assertFalse(data.strategies(self.ws)[self.key].live_setting)

    def test_not_a_setting_and_not_editable(self):
        with self.assertRaises(ActionError):
            self.save({"x:NOPE": {"raw": "1"}})
        fixed = [x for sec in self.form()["sections"] for x in sec["settings"]
                 if not x["editable"]]
        self.assertTrue(fixed)
        with self.assertRaises(ActionError):
            self.save({fixed[0]["rk"]: {"raw": "x"}})

    def test_duplicate_and_remove(self):
        n = len(data.strategies(self.ws))
        webactions.run(self.ws, {"what": "strategy", "action": "duplicate", "id": self.key})
        self.assertEqual(len(data.strategies(self.ws)), n + 1)
        webactions.run(self.ws, {"what": "strategy", "action": "remove", "id": self.key})
        self.assertNotIn(self.key, data.strategies(self.ws))

    def test_remove_and_rename_need_it_stopped(self):
        with mock.patch.object(data, "status", lambda s: {"running": True}):
            for action, extra in (("remove", {}), ("rename_folder", {"name": "zz"})):
                with self.assertRaises(ActionError):
                    webactions.run(self.ws, {"what": "strategy", "action": action,
                                             "id": self.key, **extra})
        self.assertIn(self.key, data.strategies(self.ws))

    def test_restart_only_a_running_bot_in_its_mode(self):
        with self.assertRaises(ActionError):                     # stopped
            webactions.run(self.ws, {"what": "strategy", "action": "restart", "id": self.key,
                                     "mode": "DRY"})
        with mock.patch.object(webapp, "strategy_state", return_value="running"), \
                mock.patch.object(webactions, "strategy_state", return_value="running"):
            with self.assertRaises(ActionError):                 # it is DRY, not LIVE
                webactions.run(self.ws, {"what": "strategy", "action": "restart",
                                         "id": self.key, "mode": "LIVE"})

    def test_save_preset_and_the_strategies_tab(self):
        msg = webactions.run(self.ws, {"what": "strategy", "action": "save_preset",
                                       "id": self.key, "name": "small"})
        self.assertIn("small", msg)
        page = webapp.strategies_page(self.ws)
        self.assertEqual([p["name"] for p in page["presets"]], ["small"])
        tpl = page["presets"][0]["template"]
        d = webapp.strategies_page(self.ws, template=tpl, name="small")["detail"]
        self.assertEqual(d["kind"], "preset")
        webactions.run(self.ws, {"what": "preset", "action": "rename", "template": tpl,
                                 "name": "small", "new": "smaller"})
        webactions.run(self.ws, {"what": "preset", "action": "delete", "template": tpl,
                                 "name": "smaller"})
        self.assertEqual(webapp.strategies_page(self.ws)["presets"], [])

    def test_docs(self):
        self.assertIsInstance(webapp.strategy_docs(self.ws, self.key), str)
        self.assertIsNone(webapp.strategy_docs(self.ws, "nope/none"))


class TemplateTests(PanelBase):
    def test_a_template_only_from_the_workspaces_list(self):
        with self.assertRaises(ActionError):
            webactions.run(self.ws, {"what": "template", "action": "import",
                                     "path": str(self.pkg), "trust": True, "digest": "x"})

    def test_import_needs_trust_and_the_hash_shown(self):
        from atjte.panel import packages
        root = packages.packages_root(self.ws)
        root.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copytree(self.pkg, root / "mid_maker")
        page = webapp.strategies_page(self.ws)
        path = next(t["path"] for t in page["templates"] if t["path"].endswith("mid_maker"))
        d = webapp.strategies_page(self.ws, path=path)["detail"]
        self.assertEqual(d["kind"], "template")
        base = {"what": "template", "action": "import", "path": path, "name": "mm1"}
        with self.assertRaises(ActionError):
            webactions.run(self.ws, {**base, "digest": d["digest"], "trust": "yes"})
        with self.assertRaises(ActionError):
            webactions.run(self.ws, {**base, "digest": "0" * 64, "trust": True})
        self.assertEqual(data.strategies(self.ws), {})
        webactions.run(self.ws, {**base, "digest": d["digest"], "trust": True})
        self.assertEqual(len(data.strategies(self.ws)), 1)


class TableTests(PanelBase):
    def test_unknown_action(self):
        for body in ({}, {"what": "strategy", "action": "kill"}, {"what": "os", "action": "run"}):
            with self.assertRaises(ActionError):
                webactions.run(self.ws, body)

    def test_ibgw_buttons_are_their_own_actions(self):
        from atjte.panel import ibgw
        with mock.patch.object(ibgw, "control", return_value="stopping") as c, \
                mock.patch.object(ibgw, "set_mode", return_value="paper now") as m:
            webactions.run(self.ws, {"what": "ibgw", "action": "stop"})
            webactions.run(self.ws, {"what": "ibgw", "action": "paper"})
        c.assert_called_once_with("stop")
        m.assert_called_once_with("paper")

    def test_the_audit_keeps_names_never_values(self):
        e = webactions.audit_entry({"what": "notify", "action": "secrets",
                                    "values": {"TELEGRAM_BOT_TOKEN": "s3cret", "X": ""}})
        self.assertEqual(e["fields"], ["TELEGRAM_BOT_TOKEN"])
        self.assertNotIn("s3cret", json.dumps(e))
        e = webactions.audit_entry({"what": "gateway", "action": "save", "id": "ccxt/K",
                                    "values": {"api_secret": "s3cret"}})
        self.assertEqual((e["id"], e["fields"]), ("ccxt/K", ["api_secret"]))
        self.assertNotIn("s3cret", json.dumps(e))
        e = webactions.audit_entry({"what": "gateway", "action": "add_remote",
                                    "text": "atjte-remote://token"})
        self.assertNotIn("token", json.dumps(e))
        e = webactions.audit_entry({"what": "strategy", "action": "save", "id": "p/s",
                                    "changes": {"Risk:MAX_LOSS": {"raw": "5"}}})
        self.assertEqual(e["settings"], ["MAX_LOSS"])
        self.assertNotIn('"5"', json.dumps(e))

    def test_a_new_gateways_form_and_a_secret_never_sent_back(self):
        from atjte.panel import gateway_ctl
        kind = next(iter(gateway_ctl.KINDS))
        f = webactions.gateway_form(self.ws, kind=kind)
        self.assertTrue(f["new"])
        self.assertTrue(f["kinds"])
        self.assertIsNone(webactions.gateway_form(self.ws, kind="nope"))
        self.assertIsNone(webactions.gateway_form(self.ws, gid="ccxt/none"))
        self.hl_gateway()
        gid = webapp.gateway_id(data.gateways(self.ws)[0])
        f = webactions.gateway_form(self.ws, gid=gid)
        for x in f["fields"]:
            if x["kind"] == "secret":
                self.assertEqual(x["value"], "")

    def test_settings_page(self):
        p = webapp.settings_page(self.ws)
        self.assertEqual(p["workspace"], str(self.ws.root))
        self.assertTrue(p["timezones"])
        json.dumps(p)
        if p["notify"]:
            self.assertNotIn("value", json.dumps(p["notify"]["channels"]))
        with self.assertRaises(ActionError):
            webactions.run(self.ws, {"what": "settings", "action": "workspace",
                                     "root": str(self.tmp / "elsewhere")})


class AccountPageTests(PanelBase):
    def test_an_account_on_mains_right_pane(self):
        from test_panel import _gateway
        _gateway(self.ws, "hyperliquid", "hl_main", {"listen_port": 5610, "accounts": ["main"]},
                 accounts=[{"account": "main", "balances": [{"currency": "USDC", "total": 100.0}],
                            "equity": 100.0, "margin": {"used": 10.0, "free": 90.0},
                            "positions": [{"symbol": SYMBOL, "side": "long", "contracts": 0.1,
                                           "swap": -0.5, "magic": 7}],
                            "orders": [{"symbol": SYMBOL, "side": "buy", "type": "limit",
                                        "price": 1.5, "amount": 2.0, "remaining": 2.0,
                                        "owner": "bot", "client": "x"}]}])
        doc = webapp.Snapshots().snapshot(self.ws)
        self.assertIn("tz_label", doc)
        keys = [a["key"] for a in doc["accounts"] if not a["total"]]
        self.assertEqual(len(keys), 1)
        p = webapp.account_page(self.ws, keys[0])
        self.assertEqual((p["margin_used"], p["margin_free"], p["has_margin"]), (10.0, 90.0, True))
        self.assertEqual((p["positions_count"], p["orders_count"]), (1, 1))
        self.assertTrue(p["positions_mt5"])
        self.assertEqual(p["positions"][0]["swap"], -0.5)
        self.assertEqual(p["orders"][0]["owner"], "bot")
        json.dumps(p)
        self.assertIsNone(webapp.account_page(self.ws, "nope/none"))


class PackageImportTests(PanelBase):
    def run_(self, **body):
        return webactions.run(self.ws, {"what": "template", "action": "import_package", **body})

    def test_a_package_from_a_path_on_the_server(self):
        from atjte.panel import packages
        for bad in ("", str(self.tmp / "nowhere")):
            with self.assertRaises(ActionError):
                self.run_(path=bad)
        self.run_(path=str(self.pkg))
        dest = packages.packages_root(self.ws) / "mid_maker"
        self.assertTrue((dest / "strategy.json").is_file())
        page = webapp.strategies_page(self.ws)
        self.assertTrue(any(t["path"].endswith("mid_maker") for t in page["templates"]))
        self.assertEqual(data.strategies(self.ws), {})           # copied, never imported or run
        # other code under the same name: only with Replace
        py = next(self.pkg.rglob("*.py"))
        py.write_text(py.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        with self.assertRaises(ActionError) as e:
            self.run_(path=str(self.pkg))
        self.assertIn("Replace", str(e.exception))
        self.run_(path=str(self.pkg), replace=True)
        self.assertIn("# changed", next(dest.rglob(py.name)).read_text(encoding="utf-8"))


class FontSizeTests(PanelBase):
    def test_the_font_size(self):
        from atjte.panel import prefs
        self.assertEqual(webapp.settings_page(self.ws)["font_size"], prefs.DEFAULT_FONT_SIZE)
        webactions.run(self.ws, {"what": "settings", "action": "font_size", "size": 18})
        self.assertEqual(prefs.font_size(self.ws), 18)
        for bad in (17, "x", None):
            with self.assertRaises(ActionError):
                webactions.run(self.ws, {"what": "settings", "action": "font_size", "size": bad})
        self.assertEqual(webapp.settings_page(self.ws)["font_size"], 18)


class BaseCurrencyTests(PanelBase):
    def test_the_base_currency(self):
        from atjte.panel import prefs
        page = webapp.settings_page(self.ws)
        self.assertEqual((page["base_ccy"], page["base_ccys"]), ("USD", ["USD", "EUR"]))
        webactions.run(self.ws, {"what": "settings", "action": "base_ccy", "ccy": "eur"})
        self.assertEqual(prefs.base_currency(self.ws), "EUR")
        for bad in ("JPY", "", None):
            with self.assertRaises(ActionError):
                webactions.run(self.ws, {"what": "settings", "action": "base_ccy", "ccy": bad})
        self.assertEqual(webapp.settings_page(self.ws)["base_ccy"], "EUR")
        doc = webapp.Snapshots().snapshot(self.ws)
        self.assertEqual(doc["base"]["ccy"], "EUR")


class AddressMaskTests(PanelBase):
    MAIN = "0x0d9ffA4dd9e79e8c33F73716A6BE333f6fF6584E"
    SUB = "0x6a3ded3667cecc80b6c961c77881d72fae13ebad"

    def setUp(self) -> None:
        super().setUp()
        from test_panel import _gateway
        d = _gateway(self.ws, "hyperliquid", "hl_sub", {"listen_port": 5611, "accounts": ["sub"]})
        (d / "gateway.env").write_text(
            f"hyperliquid_private_key=0x{'1' * 64}\nhyperliquid_wallet_address={self.MAIN}\n"
            f"hyperliquid_sub_account_sub={self.SUB}\n", encoding="utf-8")
        self.dir = d
        self.gid = webapp.gateway_id(data.gateways(self.ws)[0])

    def form(self):
        f = webactions.gateway_form(self.ws, gid=self.gid)
        return f, {x["key"]: x["value"] for x in f["fields"]}

    def save(self, vals):
        return webactions.run(self.ws, {"what": "gateway", "action": "save", "id": self.gid,
                                        "values": vals})

    def env(self):
        return self.dir.joinpath("gateway.env").read_text(encoding="utf-8")

    def test_an_address_only_by_its_last_characters(self):
        f, vals = self.form()
        self.assertEqual(vals["hyperliquid_wallet_address"], "*" * 37 + "6584E")
        self.assertEqual(vals["sub_account_address"], "*" * 37 + "3ebad")
        self.assertNotIn(self.MAIN, json.dumps(f))
        self.assertNotIn(self.SUB, json.dumps(f))
        # saved as it came: the addresses kept
        self.save(vals)
        self.assertIn(self.MAIN, self.env())
        self.assertIn(self.SUB, self.env())
        # a new one pasted whole replaces it; a half-edited one is refused
        new = "0x" + "ab" * 20
        self.save({**vals, "sub_account_address": new})
        self.assertIn(new, self.env())
        _, vals = self.form()
        with self.assertRaises(ActionError):
            self.save({**vals, "hyperliquid_wallet_address": "*" * 30 + "0x12"})
        self.assertIn(self.MAIN, self.env())
