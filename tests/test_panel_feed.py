"""The Strategy Panel's fair value charts and VWAP rows: bars.vwap_row /
feed_of, and feed.FeedReader against a fake lease (no gateway, no network).

    .venv\\Scripts\\python.exe atjte\\tests\\test_panel_feed.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from atjte import custom_types as ct
from atjte.panel import bars, feed

FEED_MAKER = Path(ct.__file__).resolve().parent / "samples" / "strategy_types" / "feed_maker"


class VwapTests(unittest.TestCase):
    def test_vwaps_and_nets(self):
        fills = [{"side": "buy", "price": 100.0, "amount": 1.0},
                 {"side": "buy", "price": 102.0, "amount": 3.0},
                 {"side": "sell", "price": 105.0, "amount": -2.0},
                 {"side": "sell", "price": None, "amount": 1.0}]         # unreadable: skipped
        r = bars.vwap_row(fills, "Today")
        self.assertEqual(r["fills"], 3)
        self.assertAlmostEqual(r["buy_vwap"], 101.5)
        self.assertAlmostEqual(r["sell_vwap"], 105.0)
        self.assertAlmostEqual(r["net_size"], 2.0)
        self.assertAlmostEqual(r["net_cash"], 210.0 - 406.0)
        self.assertAlmostEqual(r["spread_bps"], (105.0 / 101.5 - 1) * 1e4)

    def test_no_fills(self):
        r = bars.vwap_row([], "Today")
        self.assertEqual((r["fills"], r["buy_vwap"], r["sell_vwap"], r["spread_bps"]),
                         (0, None, None, None))


class UsdNoteTests(unittest.TestCase):
    def test_notes_by_setting_name(self):
        from atjte.panel.settings_form import usd_note
        px = 48_000.0
        self.assertEqual(usd_note("HALF_SPREAD_BPS", "5", px, "BTC", 0.001),
                         "≈ $24.00 per BTC · $0.024 per 0.001 BTC order")
        self.assertEqual(usd_note("MAX_FAIR_GAP_BPS", 25, px, "BTC", 0.001), "≈ $120.00 per BTC")
        self.assertEqual(usd_note("ORDER_SIZE_UNITS", "0.001", px, "BTC"), "≈ $48.00")
        self.assertEqual(usd_note("MAX_POSITION_UNITS", 0.005, px, "BTC"), "≈ $240.00")
        self.assertEqual(usd_note("SKEW_BPS_PER_UNIT", 2, px, "BTC"),
                         "≈ $9.60 off the fair value per BTC held")
        self.assertEqual(usd_note("ORDER_SIZE_UNITS", "abc", px, "BTC"), "≈ —")
        self.assertIsNone(usd_note("MAX_DAILY_LOSS_USD", 25, px, "BTC"))
        self.assertIsNone(usd_note("HALF_SPREAD_BPS", 5, None, "BTC"))

    def test_rough_price_order(self):
        d = Path(tempfile.mkdtemp())
        s = NS(dir=d, exchange="kraken", symbol="BTC/USDC")
        ws = NS(data_dir=d)
        self.assertEqual(bars.rough_price(ws, s, lambda: 48_000.0), (48_000.0, "ATJ Feed"))
        self.assertIsNone(bars.rough_price(ws, s, lambda: None))
        import json, os
        (d / "bot_state.json").write_text(json.dumps({"venue": {"bid": 99.0, "ask": 101.0}}))
        self.assertEqual(bars.rough_price(ws, s, lambda: 48_000.0), (100.0, "kraken mid"))


class EngineSectionTests(unittest.TestCase):
    def test_a_type_places_and_hides_engine_settings(self):
        from atjte.panel import data
        m = ct.load_manifest(FEED_MAKER)
        self.assertEqual(data.engine_setting_sections(m),
                         {"MAX_DAILY_VOLUME_USD": "Risk Limits", "DAILY_VOLUME_ACTION": "Risk Limits",
                          "MAX_ORDER_ERRORS_IN_A_ROW": "Risk Limits", "RATE_LIMIT_PAUSE_S": "Risk Limits", "RATE_COUNTER_MAX": "Risk Limits", "RATE_COUNTER_DECAY_PER_S": "Risk Limits", "RATE_COUNTER_RESERVE": "Risk Limits",
                          "ORDER_OPS_PER_S": "Order specifications",
                          "AMEND_NONBLOCKING": "Order specifications",
                          "MAX_SHORT_UNITS": "Exposure Settings"})
        self.assertEqual(data.hidden_engine_settings(m), frozenset({"REQUOTE_MIN_MOVE"}))
        bad = NS(raw={"engine_settings_sections": {"NOT_AN_ENGINE_SETTING": "Risk Limits",
                                                    "MAX_SHORT_UNITS": ""}})
        self.assertEqual(data.engine_setting_sections(bad), {})


class FeedOfTests(unittest.TestCase):
    def strategy(self, settings: str, manifest=None):
        d = Path(tempfile.mkdtemp())
        (d / "strategy_settings.py").write_text(settings, encoding="utf-8")
        m = manifest if manifest is not None else ct.load_manifest(FEED_MAKER)
        return NS(manifest=m, settings_file=d / "strategy_settings.py", exchange="kraken",
                  symbol="BTC/USDC", key="t", dir=d)

    def test_feed_strategy_port_from_its_settings_else_the_default(self):
        self.assertEqual(bars.feed_of(self.strategy("FEED_GATEWAY_PORT = 5681\n")),
                         {"port": 5681, "symbol": "BTC/USDC"})
        self.assertEqual(bars.feed_of(self.strategy("X = 1\n"))["port"], 5680)

    def test_other_types_are_not_feed_strategies(self):
        other = ct.load_manifest(FEED_MAKER.parent / "mid_maker")
        self.assertIsNone(bars.feed_of(self.strategy("", other)))
        self.assertIsNone(bars.feed_of(NS(manifest=None)))


class FakeLease:
    def __init__(self, connected=True, n=10):
        self.connected, self.reason, self.n, self.asked = connected, "refused", n, []

    def start(self, wait_s=0.0):
        return self.connected

    def read(self, what, **args):
        self.asked.append((what, args))
        n = self.n
        return {"t": list(range(n)), "fair": [100.0] * n, "bid": [99.0] * n,
                "ask": [101.0] * n, "trades": [[5, 100.0, 0.1, "buy"]], "quote": "USDC",
                "n_used": 17}

    def stop(self):
        pass


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.ws = NS(env_file=Path(tempfile.mkdtemp()) / ".env")
        self.ws.env_file.write_text("atjfeed_gateway_token=tok\n", encoding="utf-8")
        self.s = FeedOfTests.strategy(FeedOfTests(), "FEED_GATEWAY_PORT = 5681\n")

    def test_reads_the_strategys_market_with_one_lease_per_port(self):
        made = []
        r = feed.FeedReader(lambda port, token: made.append((port, token)) or FakeLease())
        doc = r.history(self.ws, self.s, 300)
        r.history(self.ws, self.s, 300)
        self.assertEqual(made, [(5681, "tok")])
        self.assertTrue(doc["feed"])
        self.assertEqual((doc["venue"], doc["symbol"], doc["quote"]), ("kraken", "BTC/USDC", "USDC"))
        self.assertEqual(len(doc["t"]), 10)

    def test_a_long_history_is_thinned_keeping_the_latest(self):
        lease = FakeLease(n=feed.MAX_POINTS * 3 + 2)
        doc = feed.FeedReader(lambda *_: lease).history(self.ws, self.s, 900)
        self.assertLessEqual(len(doc["t"]), feed.MAX_POINTS + 1)
        self.assertEqual(doc["t"][-1], lease.n - 1)
        self.assertEqual(len(doc["t"]), len(doc["fair"]))

    def test_entry_and_exit_levels_from_the_heartbeat(self):
        import json, os, time as _t
        d = Path(tempfile.mkdtemp())
        s = NS(key="k", dir=d)
        hb = d / "bot_state.json"
        r = feed.FeedReader(lambda *_: FakeLease())
        self.assertFalse(r.levels(s, 0)["running"])               # no heartbeat: stopped
        hb.write_text(json.dumps({"quoting": True, "message": "", "intended": [
            {"side": "buy", "price": 99.0, "purpose": "entry"},
            {"side": "sell", "price": 101.0, "purpose": "exit"}]}))
        lv = r.levels(s, 0)
        r.levels(s, 0)                                            # the same heartbeat: one sample
        lv = r.levels(s, 0)
        self.assertTrue(lv["running"] and lv["quoting"])
        self.assertEqual((lv["buy"], lv["buy_purpose"], lv["sell"], lv["sell_purpose"]),
                         ([99.0], ["entry"], [101.0], ["exit"]))
        hb.write_text(json.dumps({"quoting": False, "message": "fills stream down",
                                  "intended": []}))
        later = _t.time() + 1
        os.utime(hb, (later, later))
        lv = r.levels(s, 0, now=later)
        self.assertEqual((lv["buy"], lv["sell"]), ([99.0, None], [101.0, None]))   # a gap
        self.assertEqual((lv["quoting"], lv["message"]), (False, "fills stream down"))
        os.utime(hb, (_t.time() - 60, _t.time() - 60))           # a minute old: stopped
        self.assertFalse(r.levels(s, 0)["running"])

    def test_own_fills_for_the_chart(self):
        from unittest import mock
        rows = [{"kind": "fill", "ts": 100.5, "side": "buy", "price": 48065.3, "amount": 0.001,
                 "fee_usd": 0.072, "taker_or_maker": "maker", "symbol": "BTC/USDC"},
                {"kind": "fill", "ts": 101.0, "side": "sell", "price": 48094.0, "amount": -0.001,
                 "symbol": "BTC/USDC"},
                {"kind": "fill", "ts": 102.0, "side": "buy", "price": 1.0, "amount": 1.0,
                 "symbol": "ETH/USDC"},                                  # another market
                {"kind": "fill", "ts": 103.0, "side": "hold", "price": 1.0, "amount": 1.0}]
        with mock.patch("atjte.reporting.Report") as R:
            R.return_value.fills.return_value = rows
            out = feed.fills_since(self.s, 50.0)
        self.assertEqual(out, [[100500, "buy", 48065.3, 0.001, 0.072, "maker"],
                               [101000, "sell", 48094.0, 0.001, None, ""]])

    def test_a_fills_fair_value_one_second_later_is_fixed(self):
        doc = {"t": [0, 400, 800, 1200, 1600], "fair": [10.0, 11.0, 12.0, 13.0, 14.0]}
        self.assertEqual(feed.fair_at(doc, 1000), 12.0)       # the last sample at or before
        self.assertEqual(feed.fair_at(doc, 1200), 13.0)
        self.assertIsNone(feed.fair_at(doc, -1))              # before the history
        self.assertIsNone(feed.fair_at(doc, 1601))            # not known yet

    def test_the_bands_come_from_the_bots_own_state(self):
        self.assertEqual(feed._bands({"custom": {"entry_bps": 2.0, "exit_bps": 1.0}}),
                         {"entry": 2.0, "exit": 1.0})
        self.assertEqual(feed._bands({"custom": {"half_spread_bps": 5}}), {"entry": 5.0, "exit": 5.0})
        self.assertIsNone(feed._bands({"custom": {}}))
        self.assertIsNone(feed._bands({}))

    def test_a_feed_gateway_down_says_so(self):
        doc = feed.FeedReader(lambda *_: FakeLease(connected=False)).history(self.ws, self.s, 60)
        self.assertIn("not reachable", doc["error"])

    def test_not_a_feed_strategy(self):
        other = FeedOfTests().strategy("", ct.load_manifest(FEED_MAKER.parent / "mid_maker"))
        self.assertEqual(feed.FeedReader(lambda *_: FakeLease()).history(self.ws, other, 60),
                         {"feed": False})


if __name__ == "__main__":
    unittest.main()
