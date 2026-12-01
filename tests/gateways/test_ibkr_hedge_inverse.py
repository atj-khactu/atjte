"""IbkrHedgeInverseGatewayClient: a future quoted the other way round from
the venue (CME's yen futures, dollars per yen, against Hyperliquid's
USDJPY-style xyz:JPY) presented to the engine as a synthetic 1/price
instrument (2026-11-30).

Run: python atjte/tests/gateways/test_ibkr_hedge_inverse.py (or pytest).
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
from atjte.clients.gateway.ibkr_hedge_inverse_gateway import (  # noqa: E402
    IbkrHedgeInverseGatewayClient,
)
from atjte.clients.gateway.mt5_gateway import MT5GatewayClient  # noqa: E402

MJY = "MJYH7"
P_BID, P_ASK = 0.0064900, 0.0064910      # USD per JPY: USDJPY ~154.06
MULT = 1_250_000.0


class _Base:
    """What the IBKR hedge side answers for the real future."""

    def __init__(self):
        self.sent = []

    def get_ticker(self, _self, symbol):
        if symbol == MJY:
            return Ticker("ibkr", MJY, P_BID, P_ASK, last=P_ASK)
        return Ticker("ibkr", symbol, 1.1, 1.2)

    def get_symbol_specs(self, _self, symbol):
        return {"contract_size": MULT if symbol == MJY else 100.0, "volume_min": 1.0,
                "volume_step": 1.0, "volume_max": 100.0, "digits": 7, "point": 1e-7,
                "raw": {"currency_profit": "USD"}}

    def get_positions(self, _self, symbol=None):
        return [Position("ibkr", MJY, PositionSide.LONG, 2.0, P_BID, current_price=P_ASK,
                         raw={"magic": 77025}),
                Position("ibkr", "GLD", PositionSide.LONG, 5.0, 400.0)]

    def place_order(self, _self, symbol, side, amount, *a, **kw):
        self.sent.append((symbol, side, amount))
        return Order("ibkr", "o1", symbol, side, OrderType.MARKET, amount, filled=amount,
                     status=OrderStatus.FILLED, raw={"price": P_ASK})

    def history_deals(self, _self, frm, to, symbol=None):
        return [{"symbol": MJY, "type": 0, "price": P_ASK, "volume": 1.0},
                {"symbol": "GLD", "type": 0, "price": 400.0}]

    def rates(self, _self, symbol, frm, to, tf="M1"):
        return [{"open": 0.0065, "high": 0.0066, "low": 0.0064, "close": 0.00655}]


class InverseClientTest(unittest.TestCase):
    def setUp(self):
        self.base = _Base()
        names = ("get_ticker", "get_symbol_specs", "get_positions", "place_order",
                 "history_deals", "rates")
        self.patches = [mock.patch.object(MT5GatewayClient, n,
                                          lambda s, *a, _n=n, **k: getattr(self.base, _n)(s, *a, **k))
                        for n in names]
        for p in self.patches:
            p.start()
        self.c = IbkrHedgeInverseGatewayClient.__new__(IbkrHedgeInverseGatewayClient)
        self.c.inverse = {MJY}

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_the_price_is_inverted_with_bid_and_ask_swapped(self):
        t = self.c.get_ticker(MJY)
        self.assertAlmostEqual(t.bid, 1 / P_ASK)
        self.assertAlmostEqual(t.ask, 1 / P_BID)
        self.assertLess(t.bid, t.ask)
        self.assertEqual(self.c.get_ticker("GLD").bid, 1.1)     # not inverse: as it is

    def test_one_contract_hedges_multiplier_times_price_squared(self):
        p = (P_BID + P_ASK) / 2
        self.assertAlmostEqual(self.c.units_per_lot(MJY), MULT * p * p)   # ~52.7
        self.assertIsNone(self.c.units_per_lot("GLD"))
        specs = self.c.get_symbol_specs(MJY)
        self.assertAlmostEqual(specs["contract_size"], MULT * p * p)
        self.assertEqual(specs["raw"]["inverse_of_contract_size"], MULT)
        self.assertEqual((specs["volume_min"], specs["volume_step"]), (1.0, 1.0))

    def test_a_synthetic_sell_buys_the_future_and_reports_back_inverted(self):
        o = self.c.place_order(MJY, OrderSide.SELL, 1.0, OrderType.MARKET)
        self.assertEqual(self.base.sent, [(MJY, OrderSide.BUY, 1.0)])
        self.assertEqual(o.side, OrderSide.SELL)
        self.assertAlmostEqual(o.raw["price"], 1 / P_ASK)
        self.assertEqual(o.filled, 1.0)                           # lots = contracts

    def test_a_long_future_is_a_short_synthetic_position(self):
        mjy, gld = self.c.get_positions()
        self.assertEqual((mjy.side, mjy.size), (PositionSide.SHORT, 2.0))
        self.assertAlmostEqual(mjy.entry_price, 1 / P_BID)
        self.assertEqual(mjy.raw["magic"], 77025)
        self.assertEqual(gld.side, PositionSide.LONG)            # untouched

    def test_deals_and_bars_are_inverted(self):
        mjy, gld = self.c.history_deals(0, 1)
        self.assertEqual(mjy["type"], 1)                          # a bought future = a sold synthetic
        self.assertAlmostEqual(mjy["price"], 1 / P_ASK)
        self.assertEqual((gld["type"], gld["price"]), (0, 400.0))
        bar = self.c.rates(MJY, 0, 1)[0]
        self.assertAlmostEqual(bar["high"], 1 / 0.0064)           # high = 1 / the low
        self.assertAlmostEqual(bar["low"], 1 / 0.0066)
        self.assertAlmostEqual(bar["close"], 1 / 0.00655)


if __name__ == "__main__":
    unittest.main()
