"""MT5InverseGatewayClient: MT5's EURUSD (dollars per euro) presented to the
engine as a synthetic 1/price instrument for OKX's EUR-quoted spot USDC/EUR
(euros per dollar), 2026-12-01. The venue settles in EUR, the pair's BASE
currency, so one lot covers M x p venue units and the synthetic's profit
currency is EUR.

Run: python atjte/tests/gateways/test_mt5_inverse.py (or pytest).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atjte.clients.base import (  # noqa: E402
    Order, OrderSide, OrderStatus, OrderType, Position, PositionSide, Ticker,
)
from atjte.clients.gateway.inverse import _inv_digits  # noqa: E402
from atjte.clients.gateway.mt5_gateway import MT5GatewayClient  # noqa: E402
from atjte.clients.gateway.mt5_inverse_gateway import MT5InverseGatewayClient  # noqa: E402

EU = "EURUSD"
P_BID, P_ASK = 1.16000, 1.16002
LOT = 100_000.0


class _Base:
    def __init__(self):
        self.sent = []

    def get_ticker(self, _self, symbol):
        if symbol == EU:
            return Ticker("mt5", EU, P_BID, P_ASK, last=P_ASK)
        return Ticker("mt5", symbol, 40.0, 40.1)

    def get_symbol_specs(self, _self, symbol):
        return {"contract_size": LOT, "volume_min": 0.01, "volume_step": 0.01,
                "volume_max": 50.0, "digits": 5, "point": 1e-5,
                "raw": {"currency_base": "EUR", "currency_profit": "USD"}}

    def get_positions(self, _self, symbol=None):
        return [Position("mt5", EU, PositionSide.LONG, 0.02, P_BID, current_price=P_ASK,
                         raw={"magic": 77026})]

    def place_order(self, _self, symbol, side, amount, *a, **kw):
        self.sent.append((symbol, side, amount))
        return Order("mt5", "t1", symbol, side, OrderType.MARKET, amount, filled=amount,
                     status=OrderStatus.FILLED, raw={"price": P_ASK})


class MT5InverseTest(unittest.TestCase):
    def setUp(self):
        self.base = _Base()
        names = ("get_ticker", "get_symbol_specs", "get_positions", "place_order")
        self.patches = [mock.patch.object(MT5GatewayClient, n,
                                          lambda s, *a, _n=n, **k: getattr(self.base, _n)(s, *a, **k))
                        for n in names]
        for p in self.patches:
            p.start()
        self.c = MT5InverseGatewayClient.__new__(MT5InverseGatewayClient)
        self.c.inverse = {EU}

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_euros_per_dollar_with_bid_and_ask_swapped(self):
        t = self.c.get_ticker(EU)
        self.assertAlmostEqual(t.bid, 1 / P_ASK)
        self.assertAlmostEqual(t.ask, 1 / P_BID)
        self.assertAlmostEqual(t.mid, 0.862, places=3)

    def test_one_lot_hedges_lot_times_price_venue_units(self):
        p = (P_BID + P_ASK) / 2
        self.assertAlmostEqual(self.c.units_per_lot(EU), LOT * p)          # ~116,001 USDC
        specs = self.c.get_symbol_specs(EU)
        self.assertAlmostEqual(specs["contract_size"], LOT * p)
        self.assertAlmostEqual(0.01 * specs["contract_size"], 1160.01, places=1)

    def test_the_profit_currency_is_the_pairs_base(self):
        raw = self.c.get_symbol_specs(EU)["raw"]
        self.assertEqual(raw["currency_profit"], "EUR")       # = the venue's quote: no FX pair
        self.assertEqual(raw["inverse_of_currency_profit"], "USD")

    def test_digits_follow_the_inverted_point(self):
        self.assertEqual(self.c.get_symbol_specs(EU)["digits"], 6)
        self.assertEqual(_inv_digits(1e-7, 0.0065), (3, 0.001))           # MJY as before

    def test_a_synthetic_sell_buys_eurusd(self):
        # a venue BUY of USDC (sell EUR) is hedged by a synthetic SELL = buy EURUSD
        o = self.c.place_order(EU, OrderSide.SELL, 0.01, OrderType.MARKET)
        self.assertEqual(self.base.sent, [(EU, OrderSide.BUY, 0.01)])
        self.assertEqual(o.side, OrderSide.SELL)
        self.assertAlmostEqual(o.raw["price"], 1 / P_ASK)

    def test_a_long_eurusd_is_a_short_synthetic(self):
        (pos,) = self.c.get_positions()
        self.assertEqual((pos.side, pos.size), (PositionSide.SHORT, 0.02))

    def test_pnl_matches_the_venue_leg(self):
        # long 1,160 USDC at S, hedged by 0.01 lot long EURUSD: a move of S
        # by dS nets ~0 in EUR (first order)
        p0, p1 = 1.16, 1.17
        s0, s1 = 1 / p0, 1 / p1
        units = 0.01 * LOT * p0
        venue_eur = units * (s1 - s0)
        hedge_usd = 0.01 * LOT * (p1 - p0)
        self.assertAlmostEqual(venue_eur + hedge_usd * s1, 0.0, delta=abs(venue_eur) * 0.01)


if __name__ == "__main__":
    unittest.main()
