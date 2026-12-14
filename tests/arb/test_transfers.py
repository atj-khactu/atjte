"""Deposits / withdrawals on a spot account (2026-12-02, USDC/EUR): the
balance watch that finds them, and the replays that move the position by
them without profit or loss."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atjte import accounting  # noqa: E402
from atjte.engines.arb.transfers import (TransferWatch, transfer_record,  # noqa: E402
                                         transfers_as_fills)

KW = dict(base_usd=1.0, quote_usd=1.08, nav_usd=50000.0, mid=0.92,
          venue="okx", symbol="USDC/EUR")


class WatchTest(unittest.TestCase):
    def _watch(self, d=None):
        return TransferWatch("USDC", "EUR", Path(d or tempfile.mkdtemp()) / "ref.json",
                             confirm_s=0.0)

    def test_fills_explain_their_balance_change(self):
        w = self._watch()
        self.assertEqual(w.on_balances(100, 1000.0, 10000.0, **KW), [])
        w.on_fill(110, "buy", 1000.0, 0.92)
        self.assertEqual(w.on_balances(120, 2000.0, 9080.0, **KW), [])
        self.assertEqual(w.on_balances(130, 2000.0, 9080.0, **KW), [])

    def test_a_deposit_is_confirmed_on_the_second_read(self):
        w = self._watch()
        w.on_balances(100, 1000.0, 10000.0, **KW)
        self.assertEqual(w.on_balances(120, 37126.0, 10000.0, **KW), [])   # seen once
        recs = w.on_balances(130, 37126.0, 10000.0, **KW)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r["kind"], r["asset"], r["amount"], r["ts"], r["price"]),
                         ("transfer", "USDC", 36126.0, 120.0, 0.92))
        self.assertEqual(w.on_balances(140, 37126.0, 10000.0, **KW), [])  # not twice

    def test_a_fill_across_a_read_is_not_a_transfer(self):
        w = self._watch()
        w.on_balances(100, 1000.0, 10000.0, **KW)
        # the balance shows a 30k buy the bot books only after this read
        self.assertEqual(w.on_balances(120, 31000.0, -17600.0, **KW), [])
        w.on_fill(121, "buy", 30000.0, 0.92)
        self.assertEqual(w.on_balances(130, 31000.0, -17600.0, **KW), [])

    def test_a_withdrawal_and_a_quote_deposit(self):
        w = self._watch()
        w.on_balances(100, 5000.0, 10000.0, **KW)
        w.on_balances(120, 1000.0, 20000.0, **KW)
        recs = w.on_balances(130, 1000.0, 20000.0, **KW)
        got = {r["asset"]: r["amount"] for r in recs}
        self.assertEqual(got, {"USDC": -4000.0, "EUR": 10000.0})

    def test_a_deposit_while_stopped_is_found_at_the_next_start(self):
        d = tempfile.mkdtemp()
        w = self._watch(d)
        w.on_balances(100, 1000.0, 10000.0, **KW)
        w2 = self._watch(d)                      # the restart: the saved reference
        w2.seed_fills([{"ts": 150, "side": "buy", "amount": 500.0, "price": 0.92},
                       {"ts": 90, "side": "buy", "amount": 999.0, "price": 0.92}])
        w2.on_balances(200, 21500.0, 10000.0 - 460.0, **KW)
        recs = w2.on_balances(210, 21500.0, 10000.0 - 460.0, **KW)
        self.assertEqual([(r["asset"], r["amount"]) for r in recs], [("USDC", 20000.0)])

    def test_a_fill_booked_seconds_late_is_not_a_transfer(self):
        w = TransferWatch("USDC", "EUR", Path(tempfile.mkdtemp()) / "ref.json")
        w.on_balances(100, 1000.0, 10000.0, **KW)
        # two reads show a 10k buy the bot books only 6 s after the first
        self.assertEqual(w.on_balances(102, 11000.0, 800.0, **KW), [])
        self.assertEqual(w.on_balances(104, 11000.0, 800.0, **KW), [])
        w.on_fill(108, "buy", 10000.0, 0.92)
        self.assertEqual(w.on_balances(110, 11000.0, 800.0, **KW), [])
        self.assertEqual(w.on_balances(200, 11000.0, 800.0, **KW), [])

    def test_a_real_deposit_waits_out_the_confirm_time(self):
        w = TransferWatch("USDC", "EUR", Path(tempfile.mkdtemp()) / "ref.json")
        w.on_balances(100, 1000.0, 10000.0, **KW)
        self.assertEqual(w.on_balances(102, 21000.0, 10000.0, **KW), [])
        self.assertEqual(w.on_balances(130, 21000.0, 10000.0, **KW), [])
        recs = w.on_balances(170, 21000.0, 10000.0, **KW)
        self.assertEqual([(r["asset"], r["amount"], r["ts"]) for r in recs],
                         [("USDC", 20000.0, 102.0)])

    def test_small_drift_is_not_a_transfer(self):
        w = self._watch()
        w.on_balances(100, 1000.0, 10000.0, **KW)
        w.on_balances(120, 1000.0, 10000.5, **KW)            # a fee, a rebate
        self.assertEqual(w.on_balances(130, 1000.0, 10000.5, **KW), [])


class ReplayTest(unittest.TestCase):
    def test_a_deposit_moves_the_position_without_pnl(self):
        fills = [{"ts": 1, "side": "buy", "amount": 1000.0, "price": 0.90},
                 {"ts": 3, "side": "sell", "amount": 2000.0, "price": 0.95}]
        xfer = transfers_as_fills([transfer_record("okx", "USDC/EUR", ts=2, asset="USDC",
                                                   amount=1000.0, price=0.92, usd=1000.0)],
                                  "USDC/EUR")
        acc = accounting.avg_cost(sorted(fills + xfer, key=lambda f: f["ts"]))
        self.assertAlmostEqual(acc["pos"], 0.0)
        # sold 2000 at 0.95 against an average of 0.91: +80, all trading
        self.assertAlmostEqual(acc["realized"], 2000 * (0.95 - 0.91))
        without = accounting.avg_cost(fills)
        self.assertAlmostEqual(without["pos"], -1000.0)     # the phantom short

    def test_a_withdrawal_realizes_nothing(self):
        fills = [{"ts": 1, "side": "buy", "amount": 1000.0, "price": 0.90},
                 {"ts": 2, "side": "sell", "amount": 400.0, "price": 0.99, "transfer": True}]
        acc = accounting.avg_cost(fills)
        self.assertEqual((acc["pos"], acc["avg_price"], acc["realized"]), (600.0, 0.90, 0.0))

    def test_a_quote_transfer_moves_no_position(self):
        recs = [transfer_record("okx", "USDC/EUR", ts=2, asset="EUR", amount=500.0,
                                price=None, usd=540.0)]
        self.assertEqual(transfers_as_fills(recs, "USDC/EUR"), [])

    def test_daily_pnl_in_usd(self):
        fills = [{"ts": 86400 * 3, "side": "buy", "amount": 1000.0, "price": 0.90},
                 {"ts": 86400 * 3 + 60, "side": "sell", "amount": 1000.0, "price": 0.91}]
        out = accounting.daily_pnl(fills, [], None, quote_rate=1.08)
        self.assertAlmostEqual(out["days"][0]["kr_realized"], 10.0 * 1.08)
        plain = accounting.daily_pnl(fills, [], None)
        self.assertAlmostEqual(plain["days"][0]["kr_realized"], 10.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
