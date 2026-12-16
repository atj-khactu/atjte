"""The Chart tab's ASSETS pane (a type whose manifest has ``"panel": {"holdings": "assets"}``): the
strategy's two currencies from its gateway's published account, valued in
the quote currency at the bot's mid.

    .venv\\Scripts\\python.exe -m unittest atjte.tests.test_panel_assets
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from atjte.panel import bars, data

NOW = 1_800_000_000.0


def strategy(holdings="assets"):
    return SimpleNamespace(symbol="USDC/EUR", exchange="okx", gateway_port=5651, account="main",
                           manifest=SimpleNamespace(raw={"panel": {"holdings": holdings}}), dir=None)


def gateway(t=NOW - 10):
    return SimpleNamespace(name="OKX", port=5651, serves=lambda host, port: port == 5651,
                           accounts_doc={"t": t, "accounts": [{
        "account": "main", "balances": [
            {"currency": "EUR", "total": 162743.59, "free": 139468.59, "used": 23275.0},
            {"currency": "USDC", "total": 66796.33, "free": 41796.33, "used": 25000.0},
            {"currency": "BTC", "total": 0.5, "free": 0.5, "used": 0.0}]}]})


class AssetsTest(unittest.TestCase):
    def run_assets(self, hb_age=1.0, gw=None):
        hb = {"venue": {"bid": 0.93100, "ask": 0.93102}}
        with mock.patch.object(data, "heartbeat", return_value=(hb_age, hb)), \
                mock.patch.object(data, "for_venue", side_effect=lambda gws, ex: gws):
            return bars.assets(None, strategy(), gws=[gw or gateway()], now=NOW)

    def test_the_two_currencies_valued_in_the_quote(self):
        a = self.run_assets()
        self.assertEqual([r["ccy"] for r in a["rows"]], ["USDC", "EUR"])   # base, then quote
        usdc, eur = a["rows"]
        self.assertAlmostEqual(a["mark"], 0.93101)
        self.assertAlmostEqual(usdc["value"], 66796.33 * 0.93101)
        self.assertEqual((usdc["used"], usdc["free"]), (25000.0, 41796.33))
        self.assertAlmostEqual(eur["value"], 162743.59)
        self.assertAlmostEqual(a["totals"]["value"], 66796.33 * 0.93101 + 162743.59)
        self.assertAlmostEqual(usdc["share"] + eur["share"], 1.0)
        self.assertEqual((a["quote"], a["live"], a["gateway"], a["account"]),
                         ("EUR", True, "OKX", "main"))

    def test_a_stopped_bot_has_no_mark_and_old_balances_are_not_live(self):
        a = self.run_assets(hb_age=3600.0, gw=gateway(t=NOW - 600))
        self.assertIsNone(a["mark"])
        self.assertIsNone(a["rows"][0]["value"])
        self.assertIsNone(a["totals"]["value"])
        self.assertFalse(a["live"])

    def test_only_types_that_ask_for_it(self):
        self.assertTrue(bars.holds_assets(strategy()))
        self.assertFalse(bars.holds_assets(strategy("positions")))
        self.assertFalse(bars.holds_assets(SimpleNamespace(manifest=None)))

    def test_the_pnl_tabs_days_from_the_nav(self):
        a = {"nav_day": {"day": "2026-12-16", "nav0": 101_300.0, "nav": 101_350.0,
                         "flows_net": 0.0, "pnl": 50.0, "midnight": True, "since": 1.0,
                         "currency": "USD", "usd_per": {"EUR": 1.08}},
             "nav_history": [{"day": "2026-12-15", "nav0": 100_000.0, "nav_close": 101_300.0,
                              "flows_net": 1000.0, "pnl": 300.0, "midnight": False,
                              "since": 2.0, "usd_per": {"EUR": 1.07}},
                             {"day": "2026-11-01", "nav0": 1.0, "nav_close": 1.0,
                              "flows_net": 0.0, "pnl": 0.0}]}             # before the window
        since = 1_797_206_400 - 86400                                     # 2026-12-14
        out = bars.nav_days(a, since)
        self.assertEqual(out["currency"], "USD")
        self.assertEqual([d["date"] for d in out["days"]], ["2026-12-15", "2026-12-16"])
        y, t = out["days"]
        self.assertEqual((y["pnl"], y["nav0"], y["nav_close"], y["live"]), (300.0, 100_000.0, 101_300.0, False))
        self.assertEqual((t["pnl"], t["nav_close"], t["live"], t["usd_per_eur"]), (50.0, 101_350.0, True, 1.08))
        # no rate kept: the USDC mark in EUR
        a["nav_day"]["usd_per"] = {}
        a.update(mark=0.929, quote="EUR", rows=[{"ccy": "USDC"}, {"ccy": "EUR"}])
        self.assertAlmostEqual(bars.nav_days(a, since)["days"][-1]["usd_per_eur"], 1 / 0.929)
        self.assertIsNone(bars.nav_days({"nav_day": None}, since))
        self.assertIsNone(bars.nav_days(None, since))

    def test_no_published_account_no_pane(self):
        gw = SimpleNamespace(name="OKX", port=5651, serves=lambda h, p: True, accounts_doc=None)
        self.assertIsNone(self.run_assets(gw=gw))


if __name__ == "__main__":
    unittest.main()
