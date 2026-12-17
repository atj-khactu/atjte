"""The Strategy Panel's fair value charts and VWAP rows: bars.vwap_row /
feed_of, and feed.FeedReader against a fake lease (no gateway, no network).

    .venv\\Scripts\\python.exe atjte\\tests\\test_panel_feed.py
"""
from __future__ import annotations

import tempfile
import unittest
from unittest import mock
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
                         {"port": 5681, "symbol": "BTC/USDC", "host": "127.0.0.1"})
        self.assertEqual(bars.feed_of(self.strategy("X = 1\n"))["port"], 5680)

    def test_other_types_are_not_feed_strategies(self):
        other = ct.load_manifest(FEED_MAKER.parent / "mid_maker")
        self.assertIsNone(bars.feed_of(self.strategy("", other)))
        self.assertIsNone(bars.feed_of(NS(manifest=None)))

    def test_an_oracle_maker_is_a_feed_strategy_only_on_the_feed(self):
        om = ct.load_manifest(FEED_MAKER.parent / "oracle_maker")
        self.assertIsNone(bars.feed_of(self.strategy("X = 1\n", om)))      # an OKX index
        self.assertEqual(bars.feed_of(self.strategy(
            "ORACLE_SOURCE = 'atj_feed'\nORACLE_SYMBOL = 'BTC/USD'\n", om)),
            {"port": 5680, "symbol": "BTC/USD", "host": "127.0.0.1"})


    def test_an_oracle_maker_off_its_own_oracle_draws_from_the_bot(self):
        om = ct.load_manifest(FEED_MAKER.parent / "oracle_maker")
        hl = self.strategy("ORACLE_SOURCE = 'hyperliquid'\nORACLE_SYMBOL = 'xyz:SP500'\n", om)
        self.assertEqual(bars.own_model(hl), {"symbol": "xyz:SP500",
                                              "label": "Hyperliquid xyz:SP500 oracle"})
        self.assertEqual(bars.own_model(self.strategy("X = 1\n", om))["label"],
                         "OKX XAU-USD index")                      # the type's default
        self.assertIsNone(bars.own_model(self.strategy("ORACLE_SOURCE = 'atj_feed'\n", om)))
        self.assertIsNone(bars.own_model(self.strategy("", ct.load_manifest(FEED_MAKER))))
        self.assertEqual(bars.panel_options(NS(manifest=om)),
                         {"even_charts": True, "band": "fair"})


class BbLevelsTests(unittest.TestCase):
    def test_the_bots_entry_levels_from_its_state(self):
        s = NS(dir=Path("."))
        with mock.patch.object(feed.data, "heartbeat",
                               return_value=(1.0, {"custom": {"bb_levels": [1.0, 2.0, "x", -1]}})):
            self.assertEqual(feed.bb_levels(s), [1.0, 2.0])
        with mock.patch.object(feed.data, "heartbeat", return_value=(None, {})):
            self.assertEqual(feed.bb_levels(s), [])
        self.assertIn("bb_std_bps", feed.MODEL_KEYS)


class MergeOwnTests(unittest.TestCase):
    def test_the_history_fills_every_stretch_no_page_polled(self):
        """Live samples at 0-2 min and 90-91 min (the page closed between):
        the history's minutes go before, into the gap, and nowhere near a
        live sample."""
        live = [(t * 1000, 1.0, 1.0, 1.0) for t in (0, 60, 120, 5400, 5460)]
        hist = [(m * 60_000 + 30_000, 2.0, 2.0, 2.0) for m in range(-3, 92)]
        out = feed.merge_own(live, hist)
        ts = [r[0] for r in out]
        self.assertEqual(ts, sorted(ts))
        filled = [r[0] // 60_000 for r in out if r[1] == 2.0]
        self.assertIn(-2, filled)                        # before the first
        self.assertIn(45, filled)                        # in the gap
        self.assertNotIn(1, filled)                      # among live samples
        self.assertEqual(feed.merge_own(live, []), live)


class OwnOracleTests(unittest.TestCase):
    """A bot priced off its own oracle (no ATJ Feed): the fair value charts
    from its heartbeat and its minute history."""

    def test_a_sample_from_the_heartbeat(self):
        hb = {"custom": {"oracle": 6931.5, "fair": 6929.4},
              "venue": {"top": {"bid": 6929.0, "ask": 6929.2}}}
        self.assertEqual(feed.own_sample(hb, 5), (5, 6931.5, 6929.0, 6929.2))
        flat = {"custom": hb["custom"], "venue": {"bid": 6929.0, "ask": 6929.2}}
        self.assertEqual(feed.own_sample(flat, 5), (5, 6931.5, 6929.0, 6929.2))  # the engine's
        self.assertIsNone(feed.own_sample({"custom": {"oracle": 1.0}}, 5))   # no book
        self.assertIsNone(feed.own_sample({"venue": hb["venue"]}, 5))        # no oracle

    def test_minute_rows_give_the_mid_from_the_fair_value(self):
        rows = feed.own_rows([(60_000, {"oracle": 6931.5, "fair": 6929.4,
                                        "centre_vs_venue_bps": 0.5}),
                              (120_000, {"oracle": 6931.5})])           # no fair: skipped
        self.assertEqual(len(rows), 1)
        t, ora, bid, ask = rows[0]
        self.assertEqual((t, ora), (60_000, 6931.5))
        self.assertAlmostEqual(bid, 6929.4 / 1.00005)
        self.assertEqual(bid, ask)

    def test_history_from_the_bot_without_a_feed(self):
        import json, os, time as _t
        om = ct.load_manifest(FEED_MAKER.parent / "oracle_maker")
        s = FeedOfTests.strategy(FeedOfTests(), "ORACLE_SOURCE = 'hyperliquid'\n"
                                                "ORACLE_SYMBOL = 'xyz:SP500'\n", om)
        s.symbol, s.exchange = "XYZ-SP500/USDC:USDC", "hyperliquid"
        now = _t.time()
        rep = s.dir / "report"
        rep.mkdir()
        (rep / feed.HISTORY_NAME).write_text(json.dumps(
            {"ts": now - 600, "v": {"oracle": 6930.0, "fair": 6928.0,
                                    "centre_vs_venue_bps": 0.0}}) + "\n", encoding="utf-8")
        (s.dir / "bot_state.json").write_text(json.dumps(
            {"quoting": True, "message": "", "intended": [
                {"side": "buy", "price": 6928.0, "purpose": "entry", "size": 0.1}],
             "custom": {"oracle": 6931.5, "fair": 6929.4, "entry_bps": 2.0, "exit_bps": 1.0},
             "venue": {"top": {"bid": 6929.0, "ask": 6929.2}}}), encoding="utf-8")
        r = feed.FeedReader(lambda *_: self.fail("no feed lease"))
        with mock.patch.object(feed, "fills_since",
                               return_value=[]):
            doc = r.history(NS(env_file=s.dir / ".env"), s, 900)
        self.assertTrue(doc["feed"] and doc["own"])
        self.assertEqual(doc["fair_label"], "Hyperliquid xyz:SP500 oracle")
        self.assertEqual(doc["fair"], [6930.0, 6931.5])          # the minute row, then live
        self.assertEqual((doc["bid"][-1], doc["ask"][-1]), (6929.0, 6929.2))
        self.assertEqual(doc["bid"][0], 6928.0)
        self.assertEqual(doc["levels"]["bands"], {"entry": 2.0, "exit": 1.0})
        self.assertEqual(doc["quote"], "USDC")
        self.assertIsNone(doc["premium"])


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

    def test_a_timeframe_keeps_the_last_sample_of_each_bar(self):
        self.assertEqual(feed._bars([0, 400, 999, 1000, 2500, 2600], 1000), [2, 3, 5])
        lease = FakeLease(n=5000)                               # t = 0..4999 ms
        doc = feed.FeedReader(lambda *_: lease).history(self.ws, self.s, 300, 1)
        self.assertEqual(doc["t"], [999, 1999, 2999, 3999, 4999])
        self.assertEqual(doc["tf"], 1)
        self.assertFalse(lease.asked[-1][1]["minutes"])

    def test_a_long_range_reads_the_minute_history_at_one_minute(self):
        lease = FakeLease()
        doc = feed.FeedReader(lambda *_: lease).history(self.ws, self.s, 86400, 0)
        self.assertTrue(lease.asked[-1][1]["minutes"])
        self.assertEqual(doc["tf"], 60)
        self.assertEqual(doc["window"], 86400)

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

    def test_band_history_from_the_bots_own_history(self):
        """Before what this panel sampled itself, the band comes from the
        bot's state_history.jsonl (a reloaded page draws the whole range)."""
        import json, time as _t
        d = Path(tempfile.mkdtemp())
        s = NS(key="k", dir=d)
        now = _t.time()
        (d / "report").mkdir()
        rows = [{"ts": now - 600 + 60 * i, "v": {"fair": 1.0 + i / 1000, "bb_mean_bps": -0.2,
                                                  "bb_lower_bps": -0.5, "bb_upper_bps": 0.1,
                                                  "pos_units": 3}} for i in range(10)]
        rows.append({"ts": now - 90000, "v": {"fair": 9.0}})       # older than 24 h: left out
        rows.append({"ts": now - 300, "v": {"pos_units": 1}})       # no model figure: left out
        (d / "report" / feed.HISTORY_NAME).write_text(
            "\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        (d / "bot_state.json").write_text(json.dumps({"quoting": True, "intended": [],
            "custom": {"fair": 2.0, "bb_mean_bps": -0.3, "bb_lower_bps": -0.6, "bb_upper_bps": 0.0}}))
        r = feed.FeedReader(lambda *_: FakeLease())
        lv = r.levels(s, int((now - 3600) * 1000), fine=False)
        self.assertEqual(len(lv["t"]), 11)                      # 10 from the file, then the live one
        self.assertEqual(lv["t"], sorted(lv["t"]))
        self.assertEqual(lv["model"]["fair"][0], 1.0)
        self.assertEqual(lv["model"]["fair"][-1], 2.0)
        self.assertEqual(lv["model"]["bb_upper_bps"][:2], [0.1, 0.1])
        self.assertEqual(lv["buy"][:10], [None] * 10)           # no levels in the file
        # a narrower range: only the file rows inside it
        lv = r.levels(s, int((now - 200) * 1000), fine=False)
        self.assertEqual(len(lv["t"]), 4)                       # 3 from the file, the live one

    def test_the_bots_own_premium_per_bar(self):
        """A band bot's 1 s premium samples, meaned per bar; whole minutes
        kept in the panel's file past the samples' hour."""
        import json, time as _t
        d = Path(tempfile.mkdtemp())
        s = NS(key="k", dir=d)
        now = _t.time() // 60 * 60 + 30                  # 30 s into a minute
        samples = [[now - 150 + i, float(i % 3)] for i in range(150)]   # 0,1,2,...
        (d / feed.BAND_SAMPLES_NAME).write_text(json.dumps({"samples": samples}))
        r = feed.FeedReader(lambda *_: FakeLease())
        with mock.patch.object(feed.time, "time", return_value=now):
            p = r.premium(s, int((now - 3600) * 1000), 60_000)
        self.assertEqual(len(p["t"]), 3)                  # 2 whole minutes, the one under way
        for v in p["v"]:
            self.assertAlmostEqual(v, 1.0, delta=0.05)
        kept = json.loads((d / "report" / feed.PREMIUM_1M_NAME).read_text())
        self.assertEqual(len(kept), 2)
        # the samples move on: the kept minutes stay
        (d / feed.BAND_SAMPLES_NAME).write_text(json.dumps({"samples": samples[-20:]}))
        r2 = feed.FeedReader(lambda *_: FakeLease())
        with mock.patch.object(feed.time, "time", return_value=now):
            p2 = r2.premium(s, int((now - 3600) * 1000), 60_000)
        self.assertEqual(len(p2["t"]), 3)
        # 1 s bars: the samples themselves
        with mock.patch.object(feed.time, "time", return_value=now):
            p3 = r.premium(s, int((now - 10) * 1000), 1000)
        self.assertEqual(len(p3["t"]), 10)
        self.assertIsNone(r.premium(NS(key="x", dir=Path(tempfile.mkdtemp())), 0, 60_000))
        # a fill: the sample of its own second plus its distance from its mid
        t_fill = now - 5
        x = dict(samples)[t_fill]
        f = [int(t_fill * 1000), "buy", 1.0001, 10.0, 0.0, "maker", 1.0]
        self.assertAlmostEqual(r.fill_premium(s, f), x + 1.0, places=6)
        self.assertIsNone(r.fill_premium(s, f[:6] + [None]))     # no mid booked with it

    def test_premium_minutes_nobody_watched_from_the_bots_history(self):
        import json, time as _t
        d = Path(tempfile.mkdtemp())
        s = NS(key="k", dir=d)
        now = _t.time() // 60 * 60 + 30
        (d / feed.BAND_SAMPLES_NAME).write_text(json.dumps({"samples": [[now - 5, 1.0]]}))
        (d / "report").mkdir()
        hist = [{"ts": now - 1800 + 60 * i, "v": {"fair": 0.93, "spread": 0.000093}}
                for i in range(5)]                         # 1 bp, half an hour ago
        (d / "report" / feed.HISTORY_NAME).write_text("\n".join(json.dumps(h) for h in hist))
        r = feed.FeedReader(lambda *_: FakeLease())
        with mock.patch.object(feed.time, "time", return_value=now):
            p = r.premium(s, int((now - 3600) * 1000), 60_000)
        self.assertEqual(len(p["t"]), 6)                   # 5 from the history, the live one
        self.assertAlmostEqual(p["v"][0], 1.0)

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
        # [.., mid at the fill, mid 1 s later, the bot's fair value at the fill]
        self.assertEqual(out, [[100500, "buy", 48065.3, 0.001, 0.072, "maker", None, None, None],
                               [101000, "sell", 48094.0, 0.001, None, "", None, None, None]])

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


class FillGapsTest(unittest.TestCase):
    """The band: what the panel saw, the bot's minute history in its gaps."""

    @staticmethod
    def row(t_s, fair=1.0):
        return (t_s * 1000, None, None, {"fair": fair})

    def test_history_fills_a_gap_the_panel_missed(self):
        seen = [self.row(t) for t in (0, 1, 2)] + [self.row(t) for t in (600, 601)]
        hist = [self.row(t, 2.0) for t in range(-300, 660, 60)]
        out = feed.fill_gaps(seen, hist, 602_000)
        ts = [r[0] // 1000 for r in out]
        self.assertEqual(ts[:5], [-300, -240, -180, -120, -60])      # before it opened
        self.assertIn(300, ts)                                       # inside the gap
        self.assertNotIn(60, [t for t in ts if 0 < t < 30])          # none on top of its own
        self.assertFalse(any(r[3] == {} for r in out))               # no break: all covered
        self.assertEqual(ts, sorted(ts))

    def test_an_outage_breaks_the_lines(self):
        seen = [self.row(t) for t in (0, 1)] + [self.row(t) for t in (3600, 3601)]
        out = feed.fill_gaps(seen, [], 3_602_000)
        breaks = [r for r in out if r[3] == {}]
        self.assertEqual(len(breaks), 1)
        self.assertEqual(breaks[0][0], 1001)
        # a few minutes (a restart): drawn across, no break
        seen = [self.row(t) for t in (0, 1)] + [self.row(t) for t in (400, 401)]
        self.assertFalse([r for r in feed.fill_gaps(seen, [], 402_000) if r[3] == {}])

    def test_a_band_without_a_reference_is_kept_in_the_feeds_terms(self):
        m = feed.model_of({"fair": None, "feed": 1.0762, "inverted": True,
                           "bb_mean": -0.00001, "bb_lower": -0.00006, "bb_upper": 0.00004})
        self.assertAlmostEqual(m["fair"], 1 / 1.0762)
        self.assertAlmostEqual(m["bb_mean_bps"], -0.00001 * 1.0762 * 1e4)
        self.assertIsNotNone(m["bb_upper_bps"])
        # the minute history keeps no flag: told by rows with both, else none
        rows = [{"fair": 0.92912, "feed": 1.07628}, {"fair": None, "feed": 1.0763}]
        self.assertTrue(feed.feed_inverted(rows))
        self.assertAlmostEqual(feed.model_of(rows[1], True)["fair"], 1 / 1.0763)
        self.assertIsNone(feed.model_of(rows[1])["fair"])          # not known: none
        self.assertFalse(feed.feed_inverted([{"fair": 1.0761, "feed": 1.0763}]))


if __name__ == "__main__":
    unittest.main()
