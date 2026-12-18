"""PARITY of the two hedge gateways (2026-12-18): the IBKR gateway's hedge
side answers a bot exactly as the MT5 gateway does, for everything the arb
engine relies on.

One contract (:class:`HedgeContract`), run against both stacks, each the
REAL gateway with the REAL bot client over loopback:

- **MT5**: :class:`~atjte.gateways.mt5.gateway.MT5Gateway` over a fake
  terminal that books tickets as a hedging account does (one per fill, the
  order's magic; a ``position=`` order closes that ticket), with
  :class:`~atjte.clients.gateway.mt5_gateway.MT5GatewayClient`;
- **IBKR**: :class:`~atjte.gateways.ibkr.hedge.IbkrHedgeGateway` over the
  real upstream and journal and a fake ``IB`` (MES March 2027, $5 a point),
  with :class:`~atjte.clients.gateway.ibkr_hedge_gateway.IbkrHedgeGatewayClient`.

What the engine calls (``self.mt5.*`` in the arb engine): ``connect``,
``health``, ``get_symbol_specs``, ``get_ticker``, ``get_account`` /
``get_margin``, ``place_order`` (MARKET, its deviation and comment),
``get_positions`` (its book = the positions whose ``raw["magic"]`` is its
MT5_MAGIC), ``close_by``, ``bar_open`` / ``rates``. Each test states the
behaviour once and asserts it on both.

The differences BY DESIGN are tested as such, at the end
(:class:`KnownDifferencesTest`): IBKR nets each magic's book, so a reduce
shrinks it instead of closing a ticket, and ``close_by`` always says False
(the engine then leaves the pair alone; IBKR never makes one); an IBKR
hedge not filled in ``fill_timeout_s`` is cancelled and returned with what
did fill (MT5 market orders fill or are refused).

    .venv\\Scripts\\python.exe -m pytest tests/gateways/test_hedge_parity.py
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ccxt

from atjte.clients.base import (Account, Margin, Order, OrderSide, OrderStatus, OrderType,
                                Position, PositionSide, Ticker)
from atjte.clients.gateway.ibkr_hedge_gateway import IbkrHedgeGatewayClient
from atjte.clients.gateway.mt5_gateway import MT5GatewayClient
from atjte.engines.common import hedge_orders as HO
from atjte.gateways.ibkr import config as CFG
from atjte.gateways.ibkr import hedge as H
from atjte.gateways.mt5 import gateway as G

from tests.gateways.test_ibkr_hedge import TOKEN, Rig, _cd
from tests.gateways.test_mt5_gateway import FakeTerminal

MAGIC_A, MAGIC_B = 77011, 77012
MES_CON = 730283085


# ── the MT5 stack ────────────────────────────────────────────────────────────
class HedgingTerminal(FakeTerminal):
    """The fake terminal as a HEDGING account books fills: every market
    order opens a ticket with its magic at the touch, a ``position=`` order
    closes (part of) that ticket; ``reject`` refuses as MetaTrader does."""

    reject = None                       # a retcode to refuse with

    def __init__(self):
        super().__init__()
        self.bid, self.ask = 7252.50, 7252.75
        self._n = 0

    def get_symbol_specs(self, symbol):
        return {"contract_size": 1.0, "volume_min": 0.1, "volume_step": 0.1,
                "volume_max": 100.0,
                "raw": {"currency_profit": "USD", "currency_base": "USD", "digits": 2}}

    def place_order(self, symbol, side, amount, order_type=OrderType.MARKET, price=None,
                    **kwargs):
        if self.reject:
            raise RuntimeError(f"order rejected: retcode={self.reject} 'No money'")
        o = super().place_order(symbol, side, amount, order_type, price, **kwargs)
        if kwargs.get("position") is None:
            with self._lock:
                self._n += 1
                self.positions.append(Position(
                    exchange="mt5", symbol=symbol,
                    side=PositionSide.LONG if side is OrderSide.BUY else PositionSide.SHORT,
                    size=amount, entry_price=self.ask if side is OrderSide.BUY else self.bid,
                    position_id=str(1000 + self._n), raw={"magic": kwargs.get("magic")}))
        o.raw["price"] = self.ask if side is OrderSide.BUY else self.bid
        return o

    def close_by(self, position_id, opposite_id):
        with self._lock:
            a = next(p for p in self.positions if p.position_id == str(position_id))
            b = next(p for p in self.positions if p.position_id == str(opposite_id))
            n = min(a.size, b.size)
            for p in (a, b):
                p.size = round(p.size - n, 8)
            self.positions = [p for p in self.positions if p.size > 1e-9]
        return True


class Mt5Stack:
    name = "MT5"
    symbol = "US500"
    lot = 0.1                           # the smallest hedge

    def __init__(self):
        self.term = HedgingTerminal()
        self.gw = G.MT5Gateway(self.term, port=0, token=TOKEN, tick_poll_s=0.01)
        self.gw.start()
        self.gw._backend("get_account")
        self.clients = []

    def client(self, magic, name):
        c = MT5GatewayClient(magic=magic, gateway_port=self.gw.port, gateway_token=TOKEN,
                             client_name=name, dms_s=60.0, request_timeout_s=3.0)
        self.clients.append(c)
        c.connect()
        return c

    def quote(self, bid, ask):
        self.term.bid, self.term.ask, self.term.t_ms = bid, ask, self.term.t_ms + 1

    def refuse(self, on: bool):
        self.term.reject = 10019 if on else None

    def close(self):
        for c in self.clients:
            c.disconnect()
        self.gw.stop()


# ── the IBKR stack ───────────────────────────────────────────────────────────
def mes_cd():
    from ib_async import Future
    c = Future("MES", "20270319", "CME", currency="USD", conId=MES_CON, multiplier="5",
               localSymbol="MESH7")
    return _cd(c, 0.25, name="Micro E-mini S&P 500")


class IbkrStack:
    name = "IBKR"
    symbol = "MES202703"
    lot = 1.0                           # one contract

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rig = Rig(Path(self.tmp.name), timeout=0.5)
        self.rig.ib.details[("FUT", "MES")] = [mes_cd()]
        self.rig.ib.fill_px = 7252.75
        cfg = CFG.HedgeConfig(listen_port=0, account="main", fill_timeout_s=0.5, symbols=[
            CFG.parse_hedge_symbol({"sec_type": "FUT", "symbol": "MES", "exchange": "CME",
                                    "expiry": "202703"})])
        self.rig.be = H.IbkrHedgeBackend(self.rig.up, cfg, quote_wait_s=0.5)
        self.rig.be.connect()
        self.quote(7252.50, 7252.75)
        self.gw = H.IbkrHedgeGateway(self.rig.be, port=0, token=TOKEN, tick_poll_s=0.01)
        self.gw.start()
        self.clients = []

    def client(self, magic, name):
        c = IbkrHedgeGatewayClient(magic=magic, client_name=name, gateway_port=self.gw.port,
                                   gateway_token=TOKEN, request_timeout_s=3.0)
        self.clients.append(c)
        c.connect()
        return c

    def quote(self, bid, ask):
        self.rig.quote(self.symbol, bid, ask)
        self.rig.ib.fill_px = ask

    def refuse(self, on: bool):
        self.rig.ib.mode = "reject" if on else "fill"

    def close(self):
        for c in self.clients:
            c.disconnect()
        self.gw.stop()
        self.tmp.cleanup()


# ── the contract ─────────────────────────────────────────────────────────────
def book(c, symbol, magic) -> float:
    """The engine's hedge book (``_book_position``): the signed lots of the
    positions carrying its magic."""
    lots = 0.0
    for p in c.get_positions(symbol):
        if (p.raw or {}).get("magic") == magic:
            lots += p.size if p.side is PositionSide.LONG else -p.size
    return round(lots, 8)


class HedgeContract:
    """What the arb engine needs of a hedge gateway; a subclass names the stack."""

    STACK: type = None

    def setUp(self):
        self.s = self.STACK()
        self.addCleanup(self.s.close)
        self.a = self.s.client(MAGIC_A, "sp500_grid")
        self.sym, self.lot = self.s.symbol, self.s.lot

    def hedge(self, side, lots, c=None, **kw):
        return (c or self.a).place_order(self.sym, side, lots, OrderType.MARKET,
                                         deviation=20, comment="hedge sp500", **kw)

    # the session
    def test_health_says_ok(self):
        h = self.a.health()
        self.assertTrue(h.get("ok"), h)
        self.assertIsInstance(h.get("reasons", []), list)

    def test_specs_size_the_hedge(self):
        sp = self.a.get_symbol_specs(self.sym)
        for k in ("contract_size", "volume_min", "volume_step"):
            self.assertGreater(float(sp[k]), 0, k)
        self.assertGreaterEqual(float(sp.get("volume_max") or 0), float(sp["volume_min"]))
        self.assertEqual(sp["raw"]["currency_profit"], "USD")

    def test_the_quote(self):
        self.s.quote(7260.00, 7260.25)
        t = None
        for _ in range(100):
            t = self.a.get_ticker(self.sym)
            if t.bid == 7260.00:
                break
            threading.Event().wait(0.02)
        self.assertIsInstance(t, Ticker)
        self.assertEqual((t.bid, t.ask), (7260.00, 7260.25))

    def test_account_and_margin(self):
        self.assertIsInstance(self.a.get_account(), Account)
        self.assertIsInstance(self.a.get_margin(), Margin)

    # hedges
    def test_a_market_hedge_fills_on_the_callers_book(self):
        o = self.hedge(OrderSide.BUY, self.lot, magic=1)        # a stray magic is overruled
        self.assertIsInstance(o, Order)
        self.assertIs(o.status, OrderStatus.FILLED)
        self.assertAlmostEqual(o.filled, self.lot)
        self.assertGreater(float(o.raw["price"]), 0)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), self.lot)
        self.assertTrue(all(isinstance(p, Position) for p in self.a.get_positions(self.sym)))

    def test_a_reducing_hedge_takes_the_book_back(self):
        self.hedge(OrderSide.BUY, 2 * self.lot)
        self.hedge(OrderSide.SELL, self.lot)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), self.lot)
        self.hedge(OrderSide.SELL, self.lot)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), 0.0)

    def test_a_flip_through_zero(self):
        self.hedge(OrderSide.BUY, self.lot)
        self.hedge(OrderSide.SELL, 3 * self.lot)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), round(-2 * self.lot, 8))

    def test_two_bots_keep_two_books(self):
        b = self.s.client(MAGIC_B, "other_bot")
        self.hedge(OrderSide.BUY, 2 * self.lot)
        self.hedge(OrderSide.SELL, self.lot, c=b)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), 2 * self.lot)
        self.assertEqual(book(b, self.sym, MAGIC_B), -self.lot)
        self.assertEqual(book(b, self.sym, MAGIC_A), 2 * self.lot)  # both see the account

    def test_a_pending_order_is_refused_and_never_sent(self):
        with self.assertRaises(Exception) as e:
            self.a.place_order(self.sym, OrderSide.BUY, self.lot, OrderType.LIMIT, price=7000.0)
        self.assertIsInstance(e.exception, (ccxt.InvalidOrder, ValueError))
        self.assertEqual(book(self.a, self.sym, MAGIC_A), 0.0)

    def test_a_broker_refusal_is_a_confirmed_reject(self):
        """The engine tells a refusal (certainly not executed: the reconciler
        resends) from an unknown outcome; both refusals must read as one."""
        self.s.refuse(True)
        with self.assertRaises(Exception) as e:
            self.hedge(OrderSide.BUY, self.lot)
        self.assertTrue(HO.confirmed_reject(e.exception), repr(e.exception))
        self.assertEqual(book(self.a, self.sym, MAGIC_A), 0.0)
        self.s.refuse(False)
        self.hedge(OrderSide.BUY, self.lot)
        self.assertEqual(book(self.a, self.sym, MAGIC_A), self.lot)

    def test_close_by_checks_the_positions_are_the_callers(self):
        b = self.s.client(MAGIC_B, "other_bot")
        self.hedge(OrderSide.BUY, self.lot, c=b)
        theirs = next(p for p in b.get_positions(self.sym) if p.raw.get("magic") == MAGIC_B)
        self.hedge(OrderSide.BUY, self.lot)
        mine = next(p for p in self.a.get_positions(self.sym) if p.raw.get("magic") == MAGIC_A)
        with self.assertRaises(ccxt.InvalidOrder):
            self.a.close_by(mine.position_id, theirs.position_id)   # another magic's
        with self.assertRaises(ccxt.OrderNotFound):
            self.a.close_by(mine.position_id, "999999")             # not open

    def test_bars(self):
        bo = self.a.bar_open(self.sym, "H1")
        self.assertTrue(bo is None or float(bo) > 0)
        now = datetime.now(timezone.utc)
        rows = self.a.rates(self.sym, now - timedelta(hours=1), now, "M1")
        self.assertIsInstance(rows, list)
        for r in rows:
            self.assertTrue({"time", "open", "high", "low", "close"} <= set(r), r)


class Mt5HedgeContractTest(HedgeContract, unittest.TestCase):
    STACK = Mt5Stack


class IbkrHedgeContractTest(HedgeContract, unittest.TestCase):
    STACK = IbkrStack


# ── the differences by design ────────────────────────────────────────────────
class KnownDifferencesTest(unittest.TestCase):
    def test_mt5_keeps_tickets_ibkr_nets_the_book(self):
        m, i = Mt5Stack(), IbkrStack()
        self.addCleanup(m.close)
        self.addCleanup(i.close)
        cm, ci = m.client(MAGIC_A, "a"), i.client(MAGIC_A, "a")
        for c, s in ((cm, m), (ci, i)):
            for _ in range(2):
                c.place_order(s.symbol, OrderSide.BUY, s.lot, OrderType.MARKET)
        own = lambda c, s: [p for p in c.get_positions(s.symbol)  # noqa: E731
                            if (p.raw or {}).get("magic") == MAGIC_A]
        self.assertEqual(len(own(cm, m)), 2)                     # two tickets
        self.assertEqual(len(own(ci, i)), 1)                     # one netted book
        self.assertEqual(book(cm, m.symbol, MAGIC_A), 2 * m.lot)
        self.assertEqual(book(ci, i.symbol, MAGIC_A), 2 * i.lot)

    def test_close_by_collects_on_mt5_and_says_false_on_ibkr(self):
        """MT5 (hedging): a long and a short ticket of one magic collect.
        IBKR: a magic's book is one netted position, there is never a pair;
        asked anyway, it says False and the engine leaves it."""
        m, i = Mt5Stack(), IbkrStack()
        self.addCleanup(m.close)
        self.addCleanup(i.close)
        cm, ci = m.client(MAGIC_A, "a"), i.client(MAGIC_A, "a")
        m.term.positions = [
            Position(exchange="mt5", symbol=m.symbol, side=side, size=0.1, entry_price=7252.0,
                     position_id=pid, raw={"magic": MAGIC_A})
            for pid, side in (("1", PositionSide.LONG), ("2", PositionSide.SHORT))]
        self.assertIs(cm.close_by("1", "2"), True)
        self.assertEqual(book(cm, m.symbol, MAGIC_A), 0.0)
        ci.place_order(i.symbol, OrderSide.BUY, 1.0, OrderType.MARKET)
        p = next(p for p in ci.get_positions(i.symbol) if p.raw.get("magic") == MAGIC_A)
        self.assertIs(ci.close_by(p.position_id, p.position_id), False)
        self.assertEqual(book(ci, i.symbol, MAGIC_A), 1.0)

    def test_ibkr_returns_a_part_filled_hedge_cancelled(self):
        i = IbkrStack()
        self.addCleanup(i.close)
        c = i.client(MAGIC_A, "a")
        i.rig.ib.mode = "partial"
        o = c.place_order(i.symbol, OrderSide.BUY, 2.0, OrderType.MARKET)
        self.assertAlmostEqual(o.filled, 1.0)                    # what filled, the rest cancelled
        self.assertEqual(book(c, i.symbol, MAGIC_A), 1.0)


if __name__ == "__main__":
    unittest.main()
