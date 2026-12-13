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
            self.assertEqual((cfg.bases, len(cfg.venues)), (["BTC", "ETH"], 9))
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
