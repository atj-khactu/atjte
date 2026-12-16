"""The ATJ Feed gateway, offline: the aggregate's math, the upstream's quotes
(no venue socket: updates are fed in), the folder config, the entry point's
dispatch, the panel's kind, and the data-only server over real loopback
sockets with the bot's FeedReference.

    .venv\\Scripts\\python.exe atjte\\tests\\gateways\\test_atjfeed_gateway.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import ccxt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hl_gateway import TOKEN, wait_for  # noqa: E402

from atjte.gateways.atjfeed import config as C  # noqa: E402
from atjte.gateways.atjfeed.aggregate import Aggregator  # noqa: E402
from atjte.gateways.atjfeed.client import FeedReference  # noqa: E402
from atjte.gateways.atjfeed.upstream import FeedUpstream, symbols_for  # noqa: E402
from atjte.gateways.atjfeed.venues import Update  # noqa: E402
from atjte.gateways.databento.gateway import DatabentoGateway  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def U(venue, sym, quote, bid=None, ask=None, vol=None, base="BTC"):
    return Update(venue, base, sym, quote, bid, ask, vol)


def feed(agg_or_up, *, usdc=0.9998):
    """Three venues up: two USDT books, one USD; a USDC rate source."""
    on_u = getattr(agg_or_up, "on_update", None) or agg_or_up._on_update
    on_s = getattr(agg_or_up, "on_state", None) or agg_or_up._on_state
    for v in ("binance", "coinbase", "kraken"):
        on_s(v, True)
    on_u(U("binance", "BTC/USDT", "USDT", 99_990, 100_010, 300))     # mid 100 000
    on_u(U("coinbase", "BTC/USD", "USD", 100_090, 100_110, 100))     # mid 100 100
    on_u(U("kraken", "BTC/USDC", "USDC", 99_980, 100_000, 100))      # mid 99 990
    on_u(U("kraken", "USDC/USD", "RATE", usdc - 0.0001, usdc + 0.0001, 1e9, base="USDC"))


class AggregateTest(unittest.TestCase):
    def test_volume_weighted_usd_mid(self):
        clk = Clock()
        a = Aggregator(["BTC"], min_vol_usd=0, clock=clk)
        feed(a, usdc=0.9998)
        s = a.snapshot("BTC")
        self.assertEqual(s["n_used"], 3)
        # USDT has no live rate here: 1.0; USDC at 0.9998
        want = (300 * 100_000 + 100 * 100_100 + 100 * 99_990 * 0.9998) / 500
        self.assertAlmostEqual(s["price"], want, places=6)
        self.assertAlmostEqual(sum(r["weight"] for r in s["markets"]), 1.0)

    def test_stale_crossed_low_volume_and_outlier_are_left_out(self):
        clk = Clock()
        a = Aggregator(["BTC"], stale_s=30, outlier_bps=100, min_vol_usd=1e6, clock=clk)
        feed(a)
        for v in ("okx", "htx", "gate"):
            a.on_state(v, True)
        a.on_update(U("okx", "BTC/USDT", "USDT", 103_000, 103_010, 500))   # 3 % off
        a.on_update(U("htx", "BTC/USDC", "USDC", 100_000, 100_010, 1))     # $100k notional
        a.on_update(U("gate", "BTC/USDT", "USDT", 100_010, 100_000, 50))   # crossed
        st = {r["venue"]: r["status"] for r in a.snapshot("BTC")["markets"]}
        self.assertEqual((st["okx"], st["htx"], st["gate"]), ("outlier", "low volume", "crossed"))
        clk.t += 31
        a.on_update(U("binance", "BTC/USDT", "USDT", 99_990, 100_010))     # only binance fresh
        st = {r["venue"]: r["status"] for r in a.snapshot("BTC")["markets"]}
        self.assertEqual(st["coinbase"], "stale")
        self.assertEqual(st["binance"], "ok")

    def test_a_dropped_venue_is_not_priced(self):
        a = Aggregator(["BTC"], min_vol_usd=0, clock=Clock())
        feed(a)
        a.on_state("coinbase", False)
        st = {r["venue"]: r["status"] for r in a.snapshot("BTC")["markets"]}
        self.assertEqual(st["coinbase"], "disconnected")


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        self.clk = Clock()
        self.up = FeedUpstream(["BTC", "ETH"], [], min_vol_usd=0, clock=self.clk)
        self.got = []
        self.up.set_quote_handler(lambda s, t: self.got.append((s, t)))

    def test_symbols(self):
        self.assertEqual(sorted(symbols_for(["BTC"])), ["BTC/USD", "BTC/USDC", "BTC/USDT"])
        with self.assertRaises(ccxt.BadSymbol):
            self.up.subscribe_quotes("BTC/EUR")

    def test_usdc_quote_is_the_usd_aggregate_over_the_rate(self):
        feed(self.up, usdc=0.9998)
        self.up.subscribe_quotes("BTC/USDC")
        self.up.subscribe_quotes("BTC/USD")
        out = {t["symbol"]: t for t in self.up.publish_once()}
        usd = out["BTC/USD"]["last"]
        self.assertAlmostEqual(out["BTC/USDC"]["last"], usd / 0.9998, places=6)
        t = out["BTC/USDC"]
        self.assertEqual(t["bid"], t["ask"])                 # a fair value, not a book
        self.assertEqual(t["info"]["n_used"], 3)
        self.assertEqual(self.up.last_quote("BTC/USDC")["last"], t["last"])

    def test_unchanged_quotes_go_out_once_a_second(self):
        feed(self.up)
        self.up.subscribe_quotes("BTC/USD")
        self.assertEqual(len(self.up.publish_once()), 1)
        self.clk.t += 0.2
        self.assertEqual(self.up.publish_once(), [])          # same price, not due
        self.clk.t += 1.0
        self.assertEqual(len(self.up.publish_once()), 1)      # the heartbeat

    def test_no_price_no_quote(self):
        self.up.subscribe_quotes("ETH/USD")
        self.assertEqual(self.up.publish_once(), [])

    def test_status_and_reads(self):
        st = self.up.status()
        self.assertFalse(st["connected"])
        feed(self.up)
        self.up.subscribe_quotes("BTC/USD")
        self.up.publish_once()
        st = self.up.status()
        self.assertTrue(st["connected"] and st["live_alive"])
        self.assertEqual(st["markets_used"], {"BTC": 3})
        self.clk.t += 10
        self.assertFalse(self.up.status()["live_alive"])
        self.assertEqual(self.up.read("snapshot", {"base": "btc"})["base"], "BTC")
        self.assertEqual(len(self.up.read("markets", {})), 6)
        with self.assertRaises(ccxt.NotSupported):
            self.up.read("fetch_balance", {})


class HistoryTest(unittest.TestCase):
    def test_history_of_one_market_against_the_fair_value_with_its_trades(self):
        from atjte.gateways.atjfeed.venues import Trade
        clk = Clock()
        up = FeedUpstream(["BTC"], [], min_vol_usd=0, clock=clk)
        feed(up, usdc=0.9998)
        up.publish_once()                                    # a sample
        up._on_update(Trade("kraken", "BTC", "BTC/USDC", "USDC", 100_000.0, 0.05, "buy"))
        up._on_update(Trade("binance", "BTC", "BTC/USDT", "USDT", 100_001.0, 1.0, "sell"))
        clk.t += 0.1
        up.publish_once()                                    # too soon: no second sample
        clk.t += 0.2
        up.publish_once()
        h = up.read("history", {"venue": "Kraken", "symbol": "BTC/USDC", "since_ms": 0})
        self.assertEqual(len(h["t"]), 2)
        usd = up.read("snapshot", {"base": "BTC"})["price"]
        self.assertAlmostEqual(h["fair"][-1], usd / 0.9998, places=6)   # in USDC
        self.assertEqual((h["bid"][-1], h["ask"][-1]), (99_980, 100_000))
        self.assertEqual([t[1:] for t in h["trades"]], [[100_000.0, 0.05, "buy"]])
        self.assertEqual(h["quote"], "USDC")
        later = up.read("history", {"venue": "kraken", "symbol": "BTC/USDC",
                                    "since_ms": h["t"][-1]})
        self.assertEqual(len(later["t"]), 1)
        with self.assertRaises(ccxt.BadSymbol):
            up.read("history", {"venue": "kraken", "symbol": "ETH/USDC"})


class MinuteHistoryTest(unittest.TestCase):
    def test_one_sample_a_minute_for_24_h_saved_and_reloaded(self):
        clk = Clock()
        clk.t = 1_000_040.0                                  # 20 s into a minute
        up = FeedUpstream(["BTC"], [], min_vol_usd=0, clock=clk)
        feed(up, usdc=0.9998)
        for _ in range(3 * 60 * 5):                          # 3 minutes, 5 samples a second
            feed(up, usdc=0.9998)                            # fresh quotes: the time moves
            up.publish_once()
            clk.t += 0.2
        fine = up.read("history", {"venue": "kraken", "symbol": "BTC/USDC", "since_ms": 0})
        mins = up.read("history", {"venue": "kraken", "symbol": "BTC/USDC", "since_ms": 0,
                                   "minutes": True})
        self.assertEqual(len(mins["t"]), 4)                  # 4 minutes touched
        self.assertGreater(len(fine["t"]), 400)
        self.assertEqual(mins["t"][-1], fine["t"][-1])       # each minute's LAST sample
        doc = json.loads(json.dumps(up.dump_minutes()))
        again = FeedUpstream(["BTC"], [], min_vol_usd=0, clock=clk)
        self.assertEqual(again.load_minutes(doc), 4)
        self.assertEqual(again.read("history", {"venue": "kraken", "symbol": "BTC/USDC",
                                                "minutes": True})["t"], mins["t"])
        clk.t += 86400
        self.assertEqual(FeedUpstream(["BTC"], [], min_vol_usd=0, clock=clk).load_minutes(doc), 0)


class EurTest(unittest.TestCase):
    """EUR (2026-12-15): a market listed as <dollar>/EUR is turned over as it
    arrives, published as EUR/<dollar>, and answered in its own terms."""

    def test_a_usdc_eur_book_is_turned_over_with_its_volume_in_euros(self):
        from atjte.gateways.atjfeed.venues import OKX
        v = OKX(["EUR"])
        self.assertEqual(v.markets["USDC-EUR"], ("EUR", "EUR/USDC", "USDC"))
        self.assertNotIn("EUR-USDT", v.markets)             # no coin-style EUR markets
        u = v.upd("USDC-EUR", 0.9300, 0.9302, 1_000_000)
        self.assertEqual((u.base, u.symbol, u.quote), ("EUR", "EUR/USDC", "USDC"))
        self.assertAlmostEqual(u.bid, 1 / 0.9302)
        self.assertAlmostEqual(u.ask, 1 / 0.9300)
        self.assertAlmostEqual(u.vol, 1_000_000 * 0.9301)   # USDC -> EUR at the mid
        t = v.trade("USDC-EUR", 0.93, 1000, "buy")          # bought USDC = sold EUR
        self.assertEqual(t.side, "sell")
        self.assertAlmostEqual(t.price, 1 / 0.93)
        self.assertAlmostEqual(t.size, 930.0)

    def test_eur_venues(self):
        from atjte.gateways.atjfeed.venues import ALL_VENUES
        eur = {n: sorted(s for b, s, _q in V(["EUR"]).markets.values() if b == "EUR")
               for n, V in ALL_VENUES.items() if V.EUR_MARKETS}
        self.assertEqual(eur, {"binance": ["EUR/USDC", "EUR/USDT"],
                               "okx": ["EUR/USDC", "EUR/USDT"],
                               "coinbase": ["EUR/USDC", "EUR/USDT"],
                               "kraken": ["EUR/USD", "EUR/USDC", "EUR/USDT"],
                               "bitstamp": ["EUR/USD", "EUR/USDC", "EUR/USDT"]})
        self.assertIn("EUR/USDC", symbols_for(["EUR"]))

    def test_history_of_a_usdc_eur_market_in_its_own_terms(self):
        from atjte.gateways.atjfeed.venues import OKX, Trade
        clk = Clock()
        up = FeedUpstream(["EUR"], [], min_vol_usd=0, clock=clk)
        okx = OKX(["EUR"])
        for v in ("okx", "kraken"):
            up._on_state(v, True)
        up._on_update(okx.upd("USDC-EUR", 0.9300, 0.9302, 5e6))
        up._on_update(Update("kraken", "EUR", "EUR/USD", "USD", 1.0749, 1.0751, 5e6))
        up._on_update(Update("kraken", "USDC", "USDC/USD", "RATE", 0.9999, 1.0001, 1e9))
        up.publish_once()
        up._on_update(okx.trade("USDC-EUR", 0.9301, 1000, "buy"))
        h = up.read("history", {"venue": "okx", "symbol": "USDC/EUR", "since_ms": 0})
        self.assertEqual((h["symbol"], h["quote"]), ("USDC/EUR", "EUR"))
        self.assertAlmostEqual(h["bid"][-1], 0.9300)
        self.assertAlmostEqual(h["ask"][-1], 0.9302)
        eur_usdc = up.read("snapshot", {"base": "EUR"})["price"] / 1.0
        self.assertAlmostEqual(h["fair"][-1], 1 / eur_usdc, places=9)
        [[_t, px, sz, side]] = h["trades"]
        self.assertAlmostEqual(px, 0.9301)
        self.assertAlmostEqual(sz, 1000.0)
        self.assertEqual(side, "buy")


class ConfigTest(unittest.TestCase):
    def test_scaffold_load_and_refusals(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict("os.environ", {"ATJTE_GATEWAYS_DIR": d}):
            folder = C.scaffold("ATJ Feed Gateway")
            cfg = C.load("ATJ Feed Gateway")
            self.assertEqual(cfg.name, "ATJ Feed Gateway")
            self.assertEqual((cfg.bases, cfg.listen_port), (["BTC"], 5680))
            self.assertEqual(len(cfg.venues), 9)
            self.assertTrue(cfg.complete)
            raw = json.loads((folder / C.CONFIG_NAME).read_text(encoding="utf-8"))
            raw.update(bases="btc, eth", venues=[])
            (folder / C.CONFIG_NAME).write_text(json.dumps(raw), encoding="utf-8")
            cfg = C.load(str(folder))
            self.assertEqual((cfg.bases, len(cfg.venues)), (["BTC", "ETH"], 10))
            for bad in ({"bases": ["PEPE"]}, {"venues": ["ftx"]}, {"hz": 0},
                        {"surprise": 1}):
                (folder / C.CONFIG_NAME).write_text(json.dumps({**raw, **bad}),
                                                    encoding="utf-8")
                with self.assertRaises(C.ConfigError):
                    C.load(str(folder))

    def test_entry_point_picks_atjfeed_for_its_folder_only(self):
        from atjte.gateways.fix.gateway import _other_venue
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict("os.environ", {"ATJTE_GATEWAYS_DIR": d}):
            folder = C.scaffold("feed")
            self.assertEqual(_other_venue([str(folder)]), "atjfeed")
            self.assertEqual(_other_venue(["--venue", "atjfeed", "x"]), "atjfeed")
            other = Path(d) / "hyperliquid" / "hl"
            other.mkdir(parents=True)
            (other / "gateway.json").write_text(json.dumps({"venue": "hyperliquid"}),
                                                encoding="utf-8")
            self.assertNotEqual(_other_venue([str(other)]), "atjfeed")

    def test_the_panel_knows_the_kind(self):
        from atjte.panel import data, gateway_ctl
        self.assertIn("atjfeed", data.GATEWAY_KINDS)
        k = gateway_ctl.KINDS["atjfeed"]
        self.assertEqual((k.token, k.port), (C.TOKEN_NAME, C.DEFAULT_LISTEN_PORT))


class LoopbackTest(unittest.TestCase):
    def setUp(self):
        self.up = FeedUpstream(["BTC"], [], min_vol_usd=0)
        self.gw = DatabentoGateway(self.up, port=0, token=TOKEN, label="atj feed gateway",
                                   source="ATJ Feed")
        self.gw.start()
        self.refs = []

    def tearDown(self):
        for r in self.refs:
            r.disconnect()
        self.gw.stop()

    def ref(self, sym="BTC/USDC", token=TOKEN):
        r = FeedReference(sym, port=self.gw.port, token=token, client=f"bot{len(self.refs)}")
        self.refs.append(r)
        r.connect()
        return r

    def test_a_bot_reads_the_fair_value(self):
        woke = []
        r = self.ref()
        r._wake = lambda: woke.append(1)
        self.assertTrue(wait_for(lambda: r.lease.connected))
        self.assertIsNone(r.price())
        self.assertIn("no BTC/USDC quote", r.problem())
        feed(self.up, usdc=0.9998)
        self.assertTrue(wait_for(lambda: "BTC/USDC" in self.up.status()["quote_symbols"]))
        self.up.publish_once()
        self.assertTrue(wait_for(lambda: r.price() is not None))
        usd = self.up.read("snapshot", {"base": "BTC"})["price"]
        self.assertAlmostEqual(r.price(), usd / 0.9998, places=4)
        self.assertTrue(woke)
        self.assertEqual(r.status()["n_used"], 3)
        self.assertIsNone(r.price(max_age_s=-1))              # stale by the bot's own limit

    def test_unknown_symbol_and_bad_token(self):
        r = self.ref("BTC/EUR")
        self.assertTrue(wait_for(lambda: "refused BTC/EUR" in r.problem()))
        bad = self.ref(token="wrong")
        self.assertTrue(wait_for(lambda: "bad token" in (bad.lease.reason or "")))
        self.assertIn("not attached", bad.problem())

    def test_it_trades_nothing(self):
        from atjte.gateways.hyperliquid.client import HlGatewayClient
        c = HlGatewayClient("trader", "BTC/USDC", "main", port=self.gw.port, token=TOKEN)
        c.start(wait_s=0.0)
        try:
            self.assertTrue(wait_for(lambda: "DATA gateway (ATJ Feed)" in (c.reason or "")))
        finally:
            c.stop()


if __name__ == "__main__":
    unittest.main()


class BackfillTest(unittest.TestCase):
    """The day's missed minutes, rebuilt from 1 m candles as the live feed
    would have aggregated them."""

    def test_missing_minutes(self):
        from atjte.gateways.atjfeed.backfill import missing_minutes
        start = 1_800_000_000_000 // 86_400_000 * 86_400_000
        have = [start + 2 * 60_000 + 59_000]               # minute 2 was recorded live
        got = missing_minutes(have, start, start + 4 * 60_000 + 30_000)
        self.assertEqual(got, [start, start + 60_000, start + 3 * 60_000])   # 4 is under way

    def test_build_rows(self):
        from atjte.gateways.atjfeed.backfill import build_rows
        from atjte.gateways.atjfeed.venues import ALL_VENUES
        venues = {"okx": ALL_VENUES["okx"](["EUR"]), "kraken": ALL_VENUES["kraken"](["EUR"])}
        t0 = 1_800_000_000_000 // 60_000 * 60_000
        candles = {
            # OKX lists USDC/EUR (upside down): EUR/USDC = 1 / 0.93
            ("okx", "USDC-EUR"): [[t0, 0, 0, 0, 0.93, 5_000_000], [t0 + 60_000, 0, 0, 0, 0.94, 5_000_000]],
            ("kraken", "EUR/USD"): [[t0, 0, 0, 0, 1.08, 2_000_000]],
            ("kraken", "USDC/USD"): [[t0, 0, 0, 0, 0.9999, 9_000_000]],
        }
        rows = build_rows("EUR", venues, candles, [t0, t0 + 60_000],
                          stale_s=30, outlier_bps=1000, min_vol_usd=0)
        self.assertEqual(len(rows), 2)
        t, usd, rates, books, n = rows[0]
        self.assertEqual(t, t0 + 59_000)
        self.assertAlmostEqual(rates["USDC"], 0.9999, places=6)
        self.assertIn("okx|EUR/USDC", books)
        self.assertAlmostEqual(books["okx|EUR/USDC"][0], 1 / 0.93, places=6)
        self.assertEqual(n, 2)
        lo, hi = sorted((1 / 0.93 * 0.9999, 1.08))
        self.assertTrue(lo <= usd <= hi)
        # minute 2: Kraken's EUR/USD had no trade, its last close stands in
        self.assertEqual(rows[1][4], 2)
        self.assertAlmostEqual(rows[1][3]["okx|EUR/USDC"][0], 1 / 0.94, places=6)


class BackfillGapsTest(unittest.TestCase):
    """Gaps in the day: fetched per span, the latest minutes left to the
    live feed, a minute the candles cannot fill tried a few times only."""

    def test_spans_and_recent(self):
        from atjte.gateways.atjfeed.backfill import missing_minutes, spans
        m = 60_000
        self.assertEqual(spans([0, m, 2 * m, 100 * m, 101 * m]), [[0, m, 2 * m], [100 * m, 101 * m]])
        start = 1_800_000_000_000 // 86_400_000 * 86_400_000
        got = missing_minutes([], start, start + 10 * m + 30_000, recent_ms=120_000)
        self.assertEqual(got[-1], start + 7 * m)              # 8 to 10: the live feed's

    def test_gap_filled_and_retries_bounded(self):
        from collections import deque
        import threading
        from atjte.gateways.atjfeed import backfill as BF
        m = 60_000
        start = 1_800_000_000_000 // 86_400_000 * 86_400_000
        now = (start + 60 * m) / 1000
        gap = set(range(20, 25)) | {56, 57}
        live = [(start + i * m + 59_000, 1.08, {"USD": 1.0}, {}, 3) for i in range(60) if i not in gap]
        up = types.SimpleNamespace(bases=["EUR"], venue_names=["kraken"], _lock=threading.Lock(),
                                   _min={"EUR": deque(live, maxlen=2000)},
                                   agg=types.SimpleNamespace(stale_s=30, outlier_bps=1000, min_vol_usd=0))
        asked = []

        def fake_fetch(venue, natives, since, until, log):
            asked.append((since, until))
            if since > start + 40 * m:                       # the second gap: no candles at all
                return {}
            # minute 22 without a trade: the last close carries
            return {"EUR/USD": [[t, 0, 0, 0, 1.07, 1e6] for t in range(since, until, m)
                                if t != start + 22 * m]}
        tries = {}
        with mock.patch.object(BF, "fetch_candles", fake_fetch):
            self.assertEqual(BF.run(up, lambda *_: None, now=now, tries=tries), 5)
            self.assertEqual(asked, [(start + 20 * m - BF.CARRY_S * 1000, start + 25 * m),
                                     (start + 56 * m - BF.CARRY_S * 1000, start + 58 * m)])
            t = [r[0] // m * m for r in up._min["EUR"]]
            self.assertEqual(t, sorted(t))
            self.assertEqual(len(t), 58)
            for _ in range(5):
                BF.run(up, lambda *_: None, now=now, tries=tries)
            self.assertEqual(len(asked), 2 + BF.TRIES - 1)    # the unfillable gap: TRIES attempts
