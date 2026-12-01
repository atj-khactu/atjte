"""DatabentoRefFeed (PRICE_REFERENCE = 'databento', 2026-12-01): one
contract streamed from a Databento gateway's read-only lease, shaped like
the engine's reference feed, optionally inverted (CME's 6E in USD per EUR
for OKX's EUR-per-USD USDC/EUR).

Run: python atjte/tests/arb/test_ref_feed.py (or pytest).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atjte.engines.arb.ref_feed import DatabentoRefFeed  # noqa: E402


class _Quotes:
    """A stand-in for exante.quotes.DatabentoQuotes."""

    def __init__(self):
        self.handler = None
        self.subscribed, self.started, self.stopped = [], False, False
        self.why = ""

    def set_handler(self, fn):
        self.handler = fn

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def subscribe(self, sym):
        self.subscribed.append(sym)

    def problem(self, _sym):
        return self.why

    def push(self, sym, bid, ask):
        self.handler(sym, {"symbol": sym, "bid": bid, "ask": ask})


class DatabentoRefFeedTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.q = _Quotes()
        self.woke = []
        self.f = DatabentoRefFeed("6EH7", inverse=True, quotes=self.q,
                                  on_ticker=lambda: self.woke.append(1),
                                  clock=lambda: self.now[0])

    def test_connect_subscribes_the_one_contract(self):
        self.f.connect()
        self.assertTrue(self.q.started)
        self.assertEqual(self.q.subscribed, ["6EH7"])
        self.f.disconnect()
        self.assertTrue(self.q.stopped)

    def test_inverted_with_bid_and_ask_swapped(self):
        self.assertIsNone(self.f.get_ticker())
        self.q.push("6EH7", 1.1700, 1.1701)
        t = self.f.get_ticker()
        self.assertAlmostEqual(t.bid, 1 / 1.1701)
        self.assertAlmostEqual(t.ask, 1 / 1.1700)
        self.assertLess(t.bid, t.ask)
        self.assertEqual(self.woke, [1])
        self.assertEqual(self.f.counters["tickers"], 1)

    def test_other_symbols_and_bad_quotes_are_ignored(self):
        self.q.push("6EZ6", 1.1600, 1.1601)
        self.q.push("6EH7", 0.0, 1.17)
        self.assertIsNone(self.f.get_ticker())

    def test_age_is_how_long_the_quote_has_not_changed(self):
        self.assertEqual(self.f.ticker_age_s, float("inf"))
        self.q.push("6EH7", 1.17, 1.1701)
        self.now[0] += 20
        self.q.push("6EH7", 1.17, 1.1701)                  # same quote: still aging
        self.assertAlmostEqual(self.f.ticker_age_s, 20.0)
        self.q.push("6EH7", 1.1701, 1.1702)
        self.assertAlmostEqual(self.f.ticker_age_s, 0.0)

    def test_health_is_the_lease_and_the_session(self):
        self.assertTrue(self.f.public_ok)
        self.q.why = "the Databento live session is silent or down"
        self.assertFalse(self.f.public_ok)
        self.assertIn("silent", self.f.public_reason)

    def test_not_inverted_passes_the_quote_through(self):
        f = DatabentoRefFeed("GCG7", quotes=_Quotes())
        f.quotes.push("GCG7", 4200.0, 4200.1)
        self.assertEqual((f.get_ticker().bid, f.get_ticker().ask), (4200.0, 4200.1))


if __name__ == "__main__":
    unittest.main()
