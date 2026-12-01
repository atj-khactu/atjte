"""The PAPER gateway (``atjte.gateways.sim``): the fill model, the
accounting, the markets it builds, and the IBKR gateway running over it end
to end — a lease places, the Databento quote moves through the order, the
fill is pushed to that lease only."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import ccxt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hl_gateway import TOKEN, wait_for  # noqa: E402

from atjte.gateways.hyperliquid import cloid as CL  # noqa: E402
from atjte.gateways.ibkr.client import IbkrGatewayClient as Lease  # noqa: E402
from atjte.gateways.ibkr.gateway import IbkrGateway  # noqa: E402
from atjte.gateways.sim import config as SC  # noqa: E402
from atjte.gateways.sim.book import Refused, SimBook  # noqa: E402
from atjte.gateways.sim.upstream import SimUpstream, build_markets  # noqa: E402

FUT = "GC/USD:USD-270224"
CALL = "GC/USD:USD-270126-3600-C"
SPECS = [{"kind": "future", "symbol": FUT, "base": "GC", "databento": "GCG7",
          "contract_size": 100.0, "tick": 0.1, "expiry": "2027-02-24",
          "contract_month": "202702", "first_delivery": "2027-02-01"},
         {"kind": "options", "base": "GC", "underlying": FUT, "databento_root": "OGG7",
          "expiry": "2027-01-26", "contract_size": 100.0, "tick": 0.1,
          "strike_min": 3550, "strike_max": 3650, "strike_step": 50}]


def _book(markets, cash=100000.0, margin=36000.0):
    return SimBook(spec=lambda s: (markets[s]["contractSize"],
                                   "option" if markets[s].get("option") else "future"),
                   fee=lambda s: 2.5 if markets[s].get("option") else 2.4,
                   start_cash={"main": cash}, future_margin=margin, clock=lambda: 1000.0)


class FakeQuotes:
    def __init__(self):
        self.fn = None
        self.subs = []

    def set_handler(self, fn):
        self.fn = fn

    def start(self):
        pass

    def stop(self):
        pass

    def subscribe(self, s):
        self.subs.append(s)

    def ok(self, _s):
        return True

    def status(self):
        return {}

    def push(self, db, bid, ask):
        self.fn(db, {"bid": bid, "ask": ask, "bidVolume": 3, "askVolume": 4})


class BookTest(unittest.TestCase):
    def setUp(self):
        self.mk, _ = build_markets(SPECS)
        self.b = _book(self.mk)

    def test_a_crossing_order_takes_the_touch(self):
        o, fills = self.b.place("main", FUT, "buy", 1, 3601.0, bid=3599.5, ask=3600.0)
        self.assertEqual((o.status, fills[0]["price"], fills[0]["takerOrMaker"]),
                         ("closed", 3600.0, "taker"))
        self.assertEqual(self.b.position("main", FUT).qty, 1.0)

    def test_a_resting_order_fills_at_its_price_once_the_other_side_reaches_it(self):
        o, fills = self.b.place("main", FUT, "buy", 1, 3598.0, bid=3599.5, ask=3600.0)
        self.assertEqual((fills, o.status), ([], "open"))
        self.assertEqual(self.b.on_quote(FUT, 3598.0, 3599.0), [])      # our side only
        f = self.b.on_quote(FUT, 3597.5, 3598.0)
        self.assertEqual((f[0]["price"], f[0]["takerOrMaker"], o.status),
                         (3598.0, "maker", "closed"))

    def test_post_only_and_reduce_only(self):
        with self.assertRaises(Refused) as cm:
            self.b.place("main", FUT, "buy", 1, 3600.0, post_only=True, bid=3599.5, ask=3600.0)
        self.assertIn("postWouldExecute", str(cm.exception))
        with self.assertRaises(Refused):
            self.b.place("main", FUT, "sell", 1, 3605.0, reduce_only=True, bid=3599.5,
                         ask=3600.0)
        with self.assertRaises(Refused):                 # no quote: nothing fills
            self.b.place("main", FUT, "buy", 1, 3600.0)

    def test_accounting_future_and_option(self):
        self.b.place("main", FUT, "buy", 2, 3600.0, bid=3599.5, ask=3600.0)
        self.b.place("main", CALL, "buy", 1, 170.0, bid=165.0, ask=166.0)   # at 166
        cash = 100000.0 - 2 * 3600.0 * 100 - 4.8 - 166.0 * 100 - 2.5
        self.assertAlmostEqual(self.b.cash["main"], cash)
        eq = self.b.equity("main", {FUT: 3610.0, CALL: 170.0})
        self.assertAlmostEqual(eq, 100000.0 - 7.3 + 2 * 10 * 100 + 4 * 100)
        self.assertEqual(self.b.margin("main"), 72000.0)            # the futures only
        self.assertIsNone(self.b.equity("main", {FUT: 3610.0}))     # an unmarked leg
        self.b.place("main", FUT, "sell", 2, 3590.0, bid=3612.0, ask=3612.5)
        self.assertAlmostEqual(self.b.realized["main"], 2 * 12.0 * 100)
        self.assertEqual(self.b.position("main", FUT).qty, 0.0)

    def test_state_round_trips_without_open_orders(self):
        self.b.place("main", FUT, "sell", 1, 3600.0, bid=3600.0, ask=3600.5)
        self.b.place("main", FUT, "buy", 1, 3590.0, bid=3600.0, ask=3600.5)   # rests
        again = _book(self.mk)
        again.restore(json.loads(json.dumps(self.b.state())))
        self.assertEqual(again.position("main", FUT).qty, -1.0)
        self.assertEqual(again.open_orders(), [])
        self.assertEqual(again.cash, self.b.cash)


class MarketsTest(unittest.TestCase):
    def test_the_chain_and_its_databento_symbols(self):
        mk, db = build_markets(SPECS)
        self.assertEqual(len(mk), 1 + 3 * 2)
        self.assertEqual(db[FUT], "GCG7")
        self.assertEqual(db[CALL], "OGG7 C3600")
        self.assertEqual(db["GC/USD:USD-270126-3550-P"], "OGG7 P3550")
        m = mk[CALL]
        self.assertEqual((m["option"], m["strike"], m["optionType"], m["underlying"]),
                         (True, 3600.0, "call", FUT))
        self.assertEqual(mk[FUT]["info"]["contractMonth"], "202702")

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sim_gc"
            d.mkdir()
            base = {"name": "sim_gc", "venue": "sim", "network": "paper", "markets": SPECS,
                    "quote_source": {"gateway": "databento_cme"}}
            (d / "gateway.json").write_text(json.dumps(base), encoding="utf-8")
            (d / "gateway.env").write_text("ib_gateway_token=t\ndb_gateway_token=u\n",
                                           encoding="utf-8")
            cfg = SC.load(str(d))
            self.assertEqual((cfg.listen_port, cfg.token, cfg.quote_token), (5664, "t", "u"))
            for bad in ({"network": "live"}, {"markets": []},
                        {"markets": [dict(SPECS[1], expiry="26-01-2027")]},
                        {"markets": [dict(SPECS[1], strike_step=0.01)]}):
                (d / "gateway.json").write_text(json.dumps({**base, **bad}), encoding="utf-8")
                with self.assertRaises(SC.ConfigError, msg=bad):
                    SC.load(str(d))


class GatewayTest(unittest.TestCase):
    """The IBKR gateway over the simulated venue, over loopback."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        mk, db = build_markets(SPECS)
        self.q = FakeQuotes()
        self.up = SimUpstream(accounts=["main"], markets=mk, db_of=db, quotes=self.q,
                              book=_book(mk), state_dir=self.dir)
        self.up.book.spec = self.up.spec
        self.up.start()
        self.gw = IbkrGateway(self.up, port=0, token=TOKEN,
                              slots=CL.SlotRegistry(self.dir / "slots.json"), network="paper")
        self.gw.start()
        self.leases = []

    def tearDown(self):
        for c in self.leases:
            c.stop()
        self.gw.stop()
        self.up.stop()
        self._td.cleanup()

    def lease(self, name, symbol, fills):
        c = Lease(name, symbol, "main", port=self.gw.port, token=TOKEN, dms_s=60.0,
                  request_timeout_s=3.0, network="paper", on_fill=fills.append)
        self.leases.append(c)
        self.assertTrue(c.start(wait_s=3.0), c.reason)
        return c

    def test_a_resting_option_order_fills_when_the_quote_comes_through(self):
        got, other = [], []
        c = self.lease("gamma_call", CALL, got)
        self.lease("gamma_fut", FUT, other)
        self.assertTrue(wait_for(lambda: "OGG7 C3600" in self.q.subs))
        self.q.push("OGG7 C3600", 165.0, 166.0)
        self.q.push("GCG7", 3600.0, 3600.5)
        self.assertTrue(wait_for(lambda: c.ready))
        o = c.place("buy", 1, 165.5, post_only=False)
        self.assertEqual(o["status"], "open")
        self.q.push("OGG7 C3600", 165.0, 165.5)                  # the ask comes down to us
        self.assertTrue(wait_for(lambda: got))
        self.assertEqual((got[0]["symbol"], got[0]["price"], got[0]["amount"]),
                         (CALL, 165.5, 1.0))
        self.assertEqual(other, [])                              # only the option's lease
        pos = c.read("fetch_positions", symbols=None)
        self.assertEqual([(p["symbol"], p["contracts"], p["side"]) for p in pos],
                         [(CALL, 1.0, "long")])
        s = c.read("account_summary")
        self.assertEqual(s["initialMargin"], 0.0)                # a bought option
        self.assertTrue((self.dir / "sim_state.json").is_file())
        self.assertIn(CALL, (self.dir / "sim_fills.jsonl").read_text(encoding="utf-8"))

    def test_a_crossing_post_only_quote_is_refused(self):
        c = self.lease("fut_grid", FUT, [])
        self.q.push("GCG7", 3600.0, 3600.5)
        self.assertTrue(wait_for(lambda: c.ready))
        with self.assertRaises(ccxt.InvalidOrder):
            c.place("buy", 1, 3600.5, post_only=True)


class FakeRef:
    """The read-only price lease: XAUUSD at 3566.9 / 3567.1."""
    ready = True

    def __init__(self):
        self.bid, self.ask = 3566.9, 3567.1

    def connect(self):
        pass

    def disconnect(self):
        pass

    def get_ticker(self, symbol):
        from atjte.clients.base import Ticker
        return Ticker("mt5", symbol, self.bid, self.ask)

    def get_symbol_specs(self, symbol):
        return {"contract_size": 100.0, "volume_min": 0.01, "volume_step": 0.01,
                "volume_max": 100.0}


class SimHedgeTest(unittest.TestCase):
    """The simulated hedge account (``sim/hedge.py``) behind the MT5 wire."""

    def setUp(self):
        from atjte.gateways.sim.hedge import SimHedgeBackend
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.ref = FakeRef()
        self.b = SimHedgeBackend(self.ref, start_cash_usd=100000.0, margin_pct=5.0,
                                 state_dir=self.dir)

    def tearDown(self):
        self._td.cleanup()

    def test_market_orders_fill_at_the_touch_and_close_by_ticket(self):
        from atjte.clients.base import OrderSide
        o = self.b.place_order("XAUUSD", OrderSide.SELL, 0.52, magic=77100)
        self.assertEqual((o.filled, o.raw["price"]), (0.52, 3566.9))
        p = self.b.get_positions("XAUUSD")
        self.assertEqual((len(p), p[0].side.value, p[0].raw["magic"]), (1, "short", 77100))
        self.assertAlmostEqual(self.b.get_margin().used, 0.52 * 100 * 3567.0 * 0.05)
        self.ref.bid, self.ref.ask = 3556.9, 3557.1
        self.b.place_order("XAUUSD", OrderSide.BUY, 0.52, magic=77100,
                           position=p[0].position_id)
        self.assertEqual(self.b.get_positions(), [])
        self.assertAlmostEqual(self.b.cash, 100000.0 + (3566.9 - 3557.1) * 52)
        self.assertEqual(self.b.get_account().raw["margin_mode"], 2)      # hedging
        again = type(self.b)(self.ref, state_dir=self.dir)
        self.assertAlmostEqual(again.cash, self.b.cash)
        self.assertEqual(len(again.history_deals(0, 1e12)), 2)

    def test_the_bot_hedges_through_the_mt5_gateway(self):
        """The gamma bot's own client, on a real MT5Gateway over the backend:
        a sell opens a ticket; the buy back closes THAT ticket (the gateway
        closes the caller's opposite tickets first on a hedging account)."""
        from atjte.clients.base import OrderSide, OrderType
        from atjte.clients.gateway import MT5GatewayClient
        from atjte.gateways.mt5.gateway import MT5Gateway
        gw = MT5Gateway(self.b, port=0, token=TOKEN)
        gw.start()
        c = MT5GatewayClient(magic=77100, gateway_port=gw.port, gateway_token=TOKEN,
                             client_name="gamma_hedge")
        try:
            c.connect()
            self.assertTrue(wait_for(lambda: c.ready, 5.0))
            self.assertEqual(c.get_symbol_specs("XAUUSD")["contract_size"], 100.0)
            o = c.place_order("XAUUSD", OrderSide.SELL, 0.5, OrderType.MARKET, magic=1)
            self.assertEqual(float(o.filled), 0.5)
            pos = c.get_positions("XAUUSD")
            self.assertEqual([(p.side.value, p.size, p.raw["magic"]) for p in pos],
                             [("short", 0.5, 77100)])               # the caller's magic
            c.place_order("XAUUSD", OrderSide.BUY, 0.5, OrderType.MARKET)
            self.assertEqual(c.get_positions("XAUUSD"), [])
        finally:
            c.disconnect()
            gw.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
