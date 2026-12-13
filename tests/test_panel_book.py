"""atjte.panel.book: the Overview's order book."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from atjte.panel import book as B


class ShapeTests(unittest.TestCase):
    def test_levels_best_first_cut_to_depth(self):
        raw = {"bids": [[100.0, 1.0], [99.5, 2.0, 123], [99.0, 0.0]],
               "asks": [[100.5, 0.5], ["bad", 1]]}
        out = B.shape(raw, depth=2)
        self.assertEqual(out["bids"], [[100.0, 1.0], [99.5, 2.0]])
        self.assertEqual(out["asks"], [[100.5, 0.5]])
        self.assertEqual(B.shape(None), {"bids": [], "asks": []})


class TradesTests(unittest.TestCase):
    def test_newest_first_with_the_takers_side(self):
        raw = [{"timestamp": 1000, "price": 100.0, "amount": 0.5, "side": "buy"},
               {"timestamp": 3000, "price": 101.0, "amount": 0.1, "side": "sell"},
               {"timestamp": 2000, "price": "x", "amount": 1},
               {"timestamp": 2500, "price": 100.5, "amount": 0.2, "side": None}]
        self.assertEqual(B.trades_rows(raw, limit=10),
                         [[3000, 101.0, 0.1, "sell"], [2500, 100.5, 0.2, ""],
                          [1000, 100.0, 0.5, "buy"]])
        self.assertEqual(len(B.trades_rows(raw, limit=1)), 1)


class OursTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = NS(dir=Path(self.tmp.name))

    def write(self, orders, age=0.0):
        f = self.s.dir / "bot_state.json"
        f.write_text(json.dumps({"orders": orders}))
        t = time.time() - age
        import os
        os.utime(f, (t, t))

    def test_the_bots_orders(self):
        self.write([{"key": "buy-entry", "side": "buy", "price": 47950.47, "size": 0.001,
                     "id": "O1", "purpose": "entry"},
                    {"key": "x", "side": "?", "price": 1}])
        self.assertEqual(B.our_orders(self.s), [{"side": "buy", "price": 47950.47, "size": 0.001,
                                                 "key": "buy-entry", "purpose": "entry"}])

    def test_a_stale_heartbeat_shows_none(self):
        self.write([{"key": "b", "side": "buy", "price": 1, "size": 1}], age=60)
        self.assertEqual(B.our_orders(self.s), [])


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.connects = [], []
        self.clock = [0.0]

        def connect(s, gw):
            self.connects.append(gw)
            ex = NS(fetch_order_book=lambda sym, depth: (self.calls.append(sym)
                                                         or {"bids": [[10, 1]], "asks": [[11, 2]]}),
                    fetch_trades=lambda sym, since, limit: (self.calls.append("t") or [
                        {"timestamp": 5000, "price": 10.5, "amount": 0.001, "side": "sell"}]))
            return NS(exchange=ex, disconnect=lambda: None)
        self.r = B.BookReader(connect=connect, clock=lambda: self.clock[0])
        self.s = NS(exchange="kraken", symbol="BTC/USDC", unit_label="BTC", dir=Path("."))
        self.addCleanup(mock.patch.stopall)
        mock.patch("atjte.panel.bars._gateway_of",
                   return_value={"gateway_port": 5650, "account": "main", "network": ""}).start()
        mock.patch.object(B, "our_orders", return_value=[]).start()
        mock.patch.object(B, "our_fills", return_value=[{"t": 5000, "side": "buy",
                                                         "price": 10.5, "amount": 0.001,
                                                         "role": "maker"}]).start()

    def test_one_lease_and_a_short_cache(self):
        a = self.r.book(self.s)
        self.assertEqual(a["bids"], [[10.0, 1.0]])
        self.r.book(self.s)                              # within CACHE_S: no read
        self.assertEqual(len(self.calls), 1)
        self.clock[0] += 1.0
        self.r.book(self.s)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.connects), 1)          # the same lease

    def test_trades_share_the_lease_and_cache_apart_from_the_book(self):
        self.r.book(self.s)
        d = self.r.trades(self.s)
        self.assertEqual(d["trades"], [[5000, 10.5, 0.001, "sell"]])
        self.assertEqual(d["ours"][0]["side"], "buy")
        self.assertEqual(len(self.connects), 1)
        self.r.trades(self.s)
        self.assertEqual(self.calls.count("t"), 1)        # cached

    def test_a_failed_read_reconnects_next_time(self):
        def boom(s, gw):
            raise OSError("gateway down")
        self.r._connect = boom
        out = self.r.book(self.s)
        self.assertIn("gateway down", out["error"])
        self.assertEqual(out["bids"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
