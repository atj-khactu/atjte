"""The Strategy Panel as a web page (atjte.panel.webapp: /web, /m, /api/overview,
/api/strategy): read-only figures, picked field by field, behind the panel's own
origin rules."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from unittest import mock

from atjte import workspace as _workspace
from atjte.panel import gateway_ctl
from atjte.panel import webapp as mobile

ROOT = Path(__file__).resolve().parents[1]


class FigureTests(unittest.TestCase):
    def test_totals_per_currency_the_usd_stable_coins_as_usd(self):
        rows = [{"ccy": "USDC", "today": 1.5, "mtd": 10.0, "ytd": None},
                {"ccy": "USD", "today": -0.5, "mtd": None, "ytd": 3.0},
                {"ccy": "EUR", "today": None, "mtd": None, "ytd": None},
                {"ccy": "JPY", "today": 100.0, "mtd": 200.0, "ytd": 300.0}]
        self.assertEqual(mobile.pnl_totals(rows), [
            {"ccy": "JPY", "today": 100.0, "mtd": 200.0, "ytd": 300.0},
            {"ccy": "USD", "today": 1.0, "mtd": 10.0, "ytd": 3.0}])

    def test_quote_currency(self):
        self.assertEqual(mobile.quote_ccy("XYZ-SP500/USDC:USDC"), "USDC")
        self.assertEqual(mobile.quote_ccy("XAU/USD:USD-310502"), "USD")
        self.assertEqual(mobile.quote_ccy("SPX"), "")

    def test_an_account_carries_figures_only(self):
        now = time.time()
        row = {"name": "OKX · main", "gateway": "OKX", "kind": "ccxt", "ccy": "USDT",
               "t": now - 300, "equity": 1000.0, "used": 600.0, "free": 400.0, "upnl": -2.0,
               "positions": 1, "orders": 0, "foreign": 0, "spot": False, "unpriced": [],
               "errors": [],
               "raw": {"account": "main", "api_key": "never-shown",
                       "margin": {"used": 600, "free": 400, "level": 166.7, "leverage": 5},
                       "balances": [{"currency": "USDT", "total": 1000, "free": 400}],
                       "positions": [{"symbol": "BTC/USDT:USDT", "side": "long", "size": 0.1,
                                      "entry": 60000, "mark": 59980, "upnl": -2, "liq": 41000,
                                      "client": "mm", "secret": "x"}]}}
        a = mobile._account(row, now)
        self.assertTrue(a["stale"])                         # 300 s > ACCOUNT_STALE_S
        self.assertEqual((a["level"], a["leverage"]), (166.7, 5.0))
        self.assertEqual(a["positions"][0]["liq"], 41000.0)
        self.assertNotIn("never-shown", repr(a))
        self.assertNotIn("secret", repr(a))
        self.assertNotIn("raw", a)


class RouteTests(unittest.TestCase):
    """The page and its data on the panel's server: answered on its own
    address, refused to another site's page."""

    def test_the_page_and_the_overview(self):
        try:
            from aiohttp.test_utils import TestClient, TestServer
            from atjte.panel import web as pweb
        except ImportError:
            self.skipTest("the panel's browser extras are not installed")
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace.from_root(Path(tmp), source="test")
            for d in (ws.strategies_dir, ws.gateways_dir):
                d.mkdir(parents=True, exist_ok=True)
            server = pweb.PanelServer(ws=ws, host="127.0.0.1", port=0)
            server._workspace_named = lambda raw: ws         # never the registry's
            current = pweb.workspaces.current
            pweb.workspaces.current = lambda: ws

            async def script():
                app = await server._make_app()
                ts = TestServer(app, host="127.0.0.1")
                async with TestClient(ts) as c:
                    server.port = ts.port                    # the "local port" is this one
                    for path in ("/", "/web", "/m"):
                        page = await c.get(path)
                        self.assertEqual(page.status, 200)
                        text = await page.text()
                        self.assertIn("panel_web.js", text)
                        # the strategy chart, from its own markup (_chart.html)
                        self.assertIn('id="ch-pos-table"', text)
                        self.assertIn("panel_chart.js", text)
                    r = await c.get("/api/overview")
                    self.assertEqual(r.status, 200)
                    doc = await r.json()
                    self.assertEqual((doc["strategies"], doc["accounts"]), ([], []))
                    bad = await c.get("/api/overview", headers={"Origin": "https://evil.example"})
                    self.assertEqual(bad.status, 403)
                    for f in ("panel_web.js", "panel_web.css", "atj.css", "panel_chart.css",
                              "panel_chart.js", "panel_feed.js", "panel_book.js"):
                        self.assertEqual((await c.get("/panel-static/" + f)).status, 200)
                    r = await c.get("/api/gateways")
                    self.assertEqual(r.status, 200)
                    self.assertEqual((await r.json())["gateways"], [])
                    # start / stop: the page's own address, its token, JSON
                    url, tok = "/api/action", server._action_token
                    body = {"what": "strategy", "id": "p/s", "action": "stop"}
                    own = f"http://127.0.0.1:{ts.port}"
                    self.assertIn(tok, await (await c.get("/web")).text())
                    # /mobile: the read-only phone page, with no action token on it
                    page = await c.get("/mobile")
                    self.assertEqual(page.status, 200)
                    text = await page.text()
                    self.assertIn("panel_mobile.js", text)
                    self.assertNotIn(tok, text)
                    self.assertNotIn("atj-token", text)
                    for f in ("panel_mobile.js", "panel_mobile.css"):
                        self.assertEqual((await c.get("/panel-static/" + f)).status, 200)
                    self.assertEqual((await c.get(url)).status, 405)
                    for headers in ({"X-ATJ-Token": tok},                     # no Origin
                                    {"X-ATJ-Token": tok, "Origin": "https://evil.example"},
                                    {"X-ATJ-Token": "wrong", "Origin": own},
                                    {"Origin": own}):
                        r = await c.post(url, json=body, headers=headers)
                        self.assertEqual(r.status, 403, headers)
                    r = await c.post(url, data="x", headers={"X-ATJ-Token": tok, "Origin": own})
                    self.assertEqual(r.status, 415)
                    with mock.patch.object(mobile, "strategy_action",
                                           return_value="Stopping BTC MM.") as sa:
                        r = await c.post(url, json=body, headers={"X-ATJ-Token": tok, "Origin": own})
                        self.assertEqual((r.status, (await r.json())["ok"]), (200, True))
                        sa.assert_called_once()
                    with mock.patch.object(mobile, "strategy_action",
                                           side_effect=mobile.ActionError("BTC MM is stopped")):
                        r = await c.post(url, json=body, headers={"X-ATJ-Token": tok, "Origin": own})
                        self.assertEqual(r.status, 409)
                    lines = (ws.data_dir / mobile.AUDIT_NAME).read_text(encoding="utf-8").splitlines()
                    self.assertEqual([json.loads(x)["ok"] for x in lines][:2], [True, False])
                    self.assertEqual(json.loads(lines[0])["who"], "this machine")
                    # a strategy is looked up by key, never read as a path
                    for key in ("nope/none", "../../etc"):
                        r = await c.get("/api/strategy", params={"key": key})
                        self.assertEqual(r.status, 404)
                    # the other tabs' reads, and their refusals
                    for path in ("/api/system", "/api/settings", "/api/strategies"):
                        r = await c.get(path)
                        self.assertEqual(r.status, 200, path)
                        self.assertEqual((await c.get(path, headers={
                            "Origin": "https://evil.example"})).status, 403, path)
                    self.assertIn("about", await (await c.get("/api/settings")).json())
                    for path in ("/api/form", "/api/docs", "/api/gwform"):
                        r = await c.get(path, params={"key": "../../etc", "id": "../../etc"})
                        self.assertEqual(r.status, 404, path)
                    # every change goes through the one table, audited by name
                    r = await c.post(url, json={"what": "os", "action": "run"},
                                     headers={"X-ATJ-Token": tok, "Origin": own})
                    self.assertEqual(r.status, 409)
                    r = await c.post(url, data="{" + " " * (600 * 1024) + "}",
                                     headers={"X-ATJ-Token": tok, "Origin": own,
                                              "Content-Type": "application/json"})
                    self.assertIn(r.status, (400, 413))
            try:
                asyncio.run(script())
            finally:
                pweb.workspaces.current = current


class GatewayPageTests(unittest.TestCase):
    """The Gateways page: read-only, a secret never shown."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = _workspace.from_root(Path(self._tmp.name), source="test")
        self.ws.strategies_dir.mkdir(parents=True, exist_ok=True)
        self.dir = self.ws.gateways_dir / "ccxt" / "Kx"
        self.dir.mkdir(parents=True)
        (self.dir / "gateway.json").write_text(json.dumps({
            "name": "Kx", "exchange": "kraken", "listen_port": 5650,
            "api_secret": "never-shown", "venue": "ccxt"}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def running(self):
        (self.dir / "gateway_state.json").write_text(
            json.dumps({"t": time.time(), "pid": 4242, "clients": ["a"]}), encoding="utf-8")

    def test_the_list_and_a_gateways_page(self):
        self.running()
        doc = mobile.gateways_page(self.ws, "ccxt/Kx")
        row = doc["gateways"][0]
        self.assertEqual((row["id"], row["state"], row["pid"], row["clients"]),
                         ("ccxt/Kx", "running", 4242, 1))
        d = doc["detail"]
        self.assertEqual(dict(d["config"])["api_secret"], "•••")
        self.assertNotIn("never-shown", json.dumps(doc))
        self.assertIsNone(mobile.gateways_page(self.ws, "../../etc")["detail"])

    def test_a_stop_request_is_read_never_cleared(self):
        """gateway_ctl.state() clears a stale stop request; the page must not."""
        self.running()
        (self.dir / "stop.signal").write_text("", encoding="utf-8")
        self.assertEqual(mobile.gateways_page(self.ws)["gateways"][0]["state"], "stopping")
        (self.dir / "gateway_state.json").unlink()              # stopped, the request left
        self.assertEqual(mobile.gateways_page(self.ws)["gateways"][0]["state"], "stopped")
        self.assertTrue((self.dir / "stop.signal").is_file())

    def test_only_the_public_key(self):
        key = {"algorithm": "ed25519", "name": "K", "public": "PUBLIC", "error": "",
               "private": "PRIVATE"}
        with mock.patch.object(gateway_ctl, "keypair_of", return_value=key):
            d = mobile.gateways_page(self.ws, "ccxt/Kx")["detail"]
        self.assertEqual(d["keypair"], {"algorithm": "ed25519", "public": "PUBLIC", "error": ""})
        self.assertNotIn("PRIVATE", json.dumps(d))


class ActionTests(unittest.TestCase):
    """Start and stop: the panel's own paths, refused when the state or
    the mode is not what the page showed. No process is ever started here."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = _workspace.from_root(Path(self._tmp.name), source="test")
        d = Path(self._tmp.name) / "s"
        d.mkdir()
        from types import SimpleNamespace as NS
        self.s = NS(key="p/s", label="BTC MM", dir=d, project="p", assigned=True,
                    live_setting=True)
        self.status = {"running": False}
        self.patches = [
            mock.patch.object(mobile.data, "strategies", lambda ws: {"p/s": self.s}),
            mock.patch.object(mobile.data, "status", lambda s: dict(self.status)),
        ]
        for pt in self.patches:
            pt.start()

    def tearDown(self):
        for pt in self.patches:
            pt.stop()
        self._tmp.cleanup()

    def test_a_start_names_the_mode_it_was_confirmed_in(self):
        from atjte.panel import procs
        with mock.patch.object(procs, "spawn", return_value=777) as spawn:
            with self.assertRaises(mobile.ActionError):
                mobile.strategy_action(self.ws, "p/s", "start", "DRY")      # it is LIVE now
            spawn.assert_not_called()
            msg = mobile.strategy_action(self.ws, "p/s", "start", "LIVE")
        cmd = spawn.call_args[0][0]
        self.assertEqual(cmd[1:], ["-m", "atjte", "bot", str(self.s.dir)])
        self.assertIn("pid 777", msg)
        self.assertIn("LIVE", msg)

    def test_refused_unless_stopped_and_assigned(self):
        from atjte.panel import procs
        with mock.patch.object(procs, "spawn") as spawn:
            self.status = {"running": True}
            with self.assertRaises(mobile.ActionError):
                mobile.strategy_action(self.ws, "p/s", "start", "LIVE")
            self.status = {"running": False}
            self.s.assigned = False
            with self.assertRaises(mobile.ActionError):
                mobile.strategy_action(self.ws, "p/s", "start", "LIVE")
            with self.assertRaises(mobile.ActionError):
                mobile.strategy_action(self.ws, "nope", "start", "LIVE")
            with self.assertRaises(mobile.ActionError):
                mobile.strategy_action(self.ws, "p/s", "kill", "")
            spawn.assert_not_called()

    def test_a_stop_is_the_bots_own_clean_way(self):
        from atjte.panel import procs
        with self.assertRaises(mobile.ActionError):
            mobile.strategy_action(self.ws, "p/s", "stop")             # stopped already
        self.status = {"running": True}
        mobile.strategy_action(self.ws, "p/s", "stop")
        self.assertTrue((self.s.dir / procs.STOP_NAME).is_file())

    def test_a_gateway_through_gateway_ctl(self):
        from types import SimpleNamespace as NS
        g = NS(name="Kx", kind="ccxt", dir=Path(self._tmp.name), remote=None)
        with mock.patch.object(mobile.data, "gateways", lambda ws: [g]), \
                mock.patch.object(gateway_ctl, "start", return_value="started Kx (pid 9)") as st, \
                mock.patch.object(gateway_ctl, "stop",
                                  side_effect=gateway_ctl.SetupError("Kx is stopped")):
            self.assertEqual(mobile.gateway_action(self.ws, "ccxt/" + g.dir.name, "start"),
                             "Started Kx (pid 9).")
            st.assert_called_once()
            with self.assertRaises(mobile.ActionError):
                mobile.gateway_action(self.ws, "ccxt/" + g.dir.name, "stop")
            with self.assertRaises(mobile.ActionError):
                mobile.gateway_action(self.ws, "ccxt/other", "start")


class ChartMarkupTests(unittest.TestCase):
    def test_the_page_draws_the_chart_from_its_markup(self):
        """The chart's markup is a file of its own (_chart.html), included by
        the page, so the chart scripts find their elements."""
        tpl = ROOT / "src" / "atjte" / "panel" / "web_templates"
        text = (tpl / "web.html").read_text(encoding="utf-8")
        self.assertIn('{% include "_chart.html" %}', text)
        self.assertIn("panel_chart.css", text)
        self.assertNotIn('<div id="ch"', text)
        self.assertIn('<div id="ch" hidden>', (tpl / "_chart.html").read_text(encoding="utf-8"))
        self.assertFalse((tpl / "app_index.html").exists())           # the Textual page is gone

    def test_the_chart_is_the_pages_own(self):
        js = (ROOT / "src" / "atjte" / "panel" / "web_static" / "panel_chart.js").read_text(
            encoding="utf-8")
        self.assertIn("window.atjChart", js)
        for gone in ("terminal", "window.open"):                     # no Textual bridge
            self.assertNotIn(gone, js)


class StyleTests(unittest.TestCase):
    def test_the_panels_stylesheet_is_the_research_pages_one(self):
        """web_static/atj.css (served by the panel) and private/research/_shared/
        atj.css (linked by the research pages) are one stylesheet: change both."""
        research = ROOT / "private" / "research" / "_shared" / "atj.css"
        if not research.is_file():
            self.skipTest("no private/research checkout here")
        panel = ROOT / "src" / "atjte" / "panel" / "web_static" / "atj.css"
        self.assertEqual(panel.read_bytes(), research.read_bytes())


if __name__ == "__main__":
    unittest.main()


class GatewayRoleTests(unittest.TestCase):
    def test_feed_execution_or_both(self):
        from types import SimpleNamespace

        def gw(kind, **cfg):
            return SimpleNamespace(kind=kind, config=cfg)
        self.assertEqual(mobile.gateway_roles(gw("databento")), ["feed"])
        self.assertEqual(mobile.gateway_roles(gw("atjfeed")), ["feed"])
        self.assertEqual(mobile.gateway_roles(gw("hyperliquid")), ["execution", "feed"])
        self.assertEqual(mobile.gateway_roles(gw("ccxt", roles=["execution"])), ["execution"])
        self.assertEqual(mobile.gateway_roles(gw("ccxt", roles=["nonsense"])), ["execution", "feed"])
