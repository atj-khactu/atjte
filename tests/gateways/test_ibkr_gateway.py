"""The IBKR gateway, offline: the gateway core (the Hyperliquid gateway's,
with IB's differences — emulated post-only and reduce-only, amends in
place, no account switch, ownership by order reference) against a fake
venue over real loopback sockets; the ib_async-facing upstream against real
ib_async objects and a fake ``IB``; the folder config; and the bot's
connector, the math instance and ``Venue`` end to end.

    .venv\\Scripts\\python.exe atjte\\tests\\gateways\\test_ibkr_gateway.py
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import ccxt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hl_gateway import TOKEN, wait_for  # noqa: E402

from atjte.clients.base import OrderSide, OrderType  # noqa: E402
from atjte.clients.gateway.ibkr_gateway import IbkrExchange, IbkrGatewayClient  # noqa: E402
from atjte.gateways.hyperliquid import cloid as CL  # noqa: E402
from atjte.gateways.ibkr import config as CFG  # noqa: E402
from atjte.gateways.ibkr import upstream as U  # noqa: E402
from atjte.gateways.ibkr.client import GatewayDown  # noqa: E402
from atjte.gateways.ibkr.client import IbkrGatewayClient as Lease  # noqa: E402
from atjte.gateways.ibkr.gateway import IbkrGateway  # noqa: E402

MGC = "MGC/USD:USD-261229"
MARKET = {"symbol": MGC, "id": "551601561", "base": "MGC", "quote": "USD", "settle": "USD",
          "type": "future", "future": True, "swap": False, "spot": False, "contract": True,
          "linear": True, "active": True, "contractSize": 10.0,
          "precision": {"amount": 1.0, "price": 0.1},
          "limits": {"amount": {"min": 1.0}, "leverage": {"min": None, "max": 20.0}},
          "info": {"localSymbol": "MGCZ6", "multiplier": "10"}}
ACCOUNT_ID = "DU9876543"


def now_ms() -> int:
    return int(time.time() * 1000)


def flat(text: str) -> str:
    """The engine's punctuation-free match (``_classify_order_error``)."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


class FakeIbkr:
    """The venue side as the gateway sees it: TWS keeps the order id on a
    modify, lists our reference with the open orders, has no cancel-all."""

    def __init__(self, accounts=("main",), resting=None, positions=None):
        self._accounts = list(accounts)
        self.resting = dict(resting or {})     # account -> [orders]
        self.positions = dict(positions or {})  # account -> [positions]
        self.calls, self.reads, self.dms = [], [], []
        self.h = {}
        self._oid = 100

    def set_handlers(self, **h):
        self.h = h

    def accounts(self):
        return list(self._accounts)

    public_ok = True

    def private_ok(self, _a):
        return True

    def status(self):
        return {"public_ok": True, "accounts": {a: True for a in self._accounts},
                "connected": True}

    def subscribe_ticker(self, symbol):
        self.calls.append(("subscribe", symbol))

    def place(self, account, symbol, side, amount, price, *, post_only, reduce_only, cloid):
        self._oid += 1
        self.calls.append(("place", account, symbol, side, amount, price, cloid))
        return {"id": str(self._oid), "clientOrderId": cloid, "status": "open",
                "symbol": symbol, "side": side, "amount": amount, "price": price}

    def amend(self, account, symbol, order_id, side, price, amount, *, cloid,
              post_only, reduce_only):
        self.calls.append(("amend", account, order_id, price, amount))
        return {"id": str(order_id), "status": "open", "symbol": symbol, "side": side,
                "price": price, "amount": amount}

    def cancel(self, account, symbol, ids):
        self.calls.append(("cancel", account, symbol, tuple(ids)))
        return [{"id": i, "status": "canceled"} for i in ids]

    def read(self, account, what, args):
        self.reads.append((account, what, dict(args)))
        if what == "fetch_open_orders":
            return list(self.resting.get(account, []))
        if what == "fetch_positions":
            return list(self.positions.get(account, []))
        if what == "account_summary":
            return {"availableMargin": 40000.0, "initialMargin": 2600.0,
                    "maintenanceMargin": 2400.0, "marginEquity": 50000.0,
                    "portfolioValue": 50000.0, "totalUnrealized": 120.0, "pnl": 30.0,
                    "currency": args.get("currency") or "USD", "baseCurrency": "USD",
                    "fxRate": 1.0}
        if what == "fetch_balance":
            return {"free": {"USD": 40000.0}, "used": {"USD": 2600.0},
                    "total": {"USD": 50000.0}}
        if what == "fetch_ohlcv":
            return [[1_800_000_000_000, 1.0, 2.0, 0.5, 1.5, 0.0]]
        return []

    def markets(self, symbol=""):
        return {"markets": {MGC: MARKET}, "currencies": {}}

    def schedule_cancel(self, account, when_ms):
        self.dms.append((account, when_ms))
        raise AssertionError("IB has no cancel-all: never asked")

    def push_ticker(self, bid, ask, age_s=0.0):
        self.h["on_ticker"](MGC, {"symbol": MGC, "bid": bid, "ask": ask, "last": bid,
                                  "timestamp": now_ms() - int(age_s * 1000), "info": {}})


class GatewayCase(unittest.TestCase):
    RESTING: dict = {}

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.slots = CL.SlotRegistry(Path(self._td.name) / "slots.json")
        self.up = FakeIbkr(resting=self.resting_for(self.slots))
        self.gw = IbkrGateway(self.up, port=0, token=TOKEN, slots=self.slots)
        self.gw.start()
        self.leases = []

    def resting_for(self, _slots):
        return {}

    def tearDown(self):
        for c in self.leases:
            c.stop()
        self.gw.stop()
        self._td.cleanup()

    def lease(self, name="mgc_grid", symbol=MGC, account="main"):
        c = Lease(name, symbol, account, port=self.gw.port, token=TOKEN, dms_s=60.0,
                  request_timeout_s=3.0, network="paper")
        self.leases.append(c)
        self.assertTrue(c.start(wait_s=3.0), c.reason)
        return c


class GatewayTest(GatewayCase):
    def test_a_quote_that_would_cross_is_refused_before_it_is_sent(self):
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2)
        for side, px in (("buy", 2650.2), ("buy", 2651.0), ("sell", 2650.0), ("sell", 2649.0)):
            with self.assertRaises(ccxt.InvalidOrder) as cm:
                c.place(side, 1, px, post_only=True)
            # the wording the engine classifies as post_only (retry, keep the order)
            self.assertIn("postwouldexecute", flat(str(cm.exception)))
        self.assertFalse([x for x in self.up.calls if x[0] == "place"])

    def test_a_resting_quote_is_placed_and_amended_in_place(self):
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2)
        o = c.place("buy", 2, 2649.5, post_only=True)
        self.assertEqual(o["status"], "open")
        self.assertEqual(CL.slot_of(o["clientOrderId"]), self.slots.slot("mgc_grid"))
        a = c.amend(o["id"], "buy", 2649.8, None)
        self.assertEqual(a["id"], o["id"])                  # TWS keeps the id
        self.assertEqual(self.up.calls[-1][:4], ("amend", "main", o["id"], 2649.8))
        self.assertEqual(self.up.calls[-1][4], 2)           # the size it was placed with
        self.assertIn(o["id"], self.gw._owned)
        with self.assertRaises(ccxt.InvalidOrder):          # an amend that would cross
            c.amend(o["id"], "buy", 2650.2, None)

    def test_a_quote_with_no_book_at_all_is_not_sent(self):
        """Refused as UNAVAILABLE (the lease's GatewayDown, what the engine
        treats as the order path being down and retries later) — not as an
        invalid order, which it is not."""
        c = self.lease()
        with self.assertRaises(GatewayDown) as cm:
            c.place("buy", 1, 2649.0, post_only=True)
        self.assertIn("no book to check against", str(cm.exception))
        self.assertFalse([x for x in self.up.calls if x[0] == "place"])

    def test_a_quiet_book_is_still_the_book(self):
        """MGCG7's Databento book went 26-30 s without a change and the old
        10 s rule refused 69 of 80 entries as "no fresh book" (2026-11-16):
        a book of any age is checked against and the quote is sent; one that
        would cross it is still refused."""
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2, age_s=60.0)
        o = c.place("buy", 1, 2649.0, post_only=True)
        self.assertEqual(o["status"], "open")
        a = c.amend(o["id"], "buy", 2649.5, None)
        self.assertEqual(a["id"], o["id"])
        with self.assertRaises(ccxt.InvalidOrder) as cm:          # crosses the old book
            c.place("buy", 1, 2650.2, post_only=True)
        self.assertIn("60s old", str(cm.exception))

    def test_a_taker_order_skips_the_post_only_check(self):
        c = self.lease()
        o = c.place("buy", 1, 2700.0, post_only=False)
        self.assertEqual(o["status"], "open")

    def test_reduce_only_larger_than_the_position_is_refused(self):
        self.up.positions["main"] = [{"symbol": MGC, "contracts": 2.0, "side": "long"}]
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2)
        with self.assertRaises(ccxt.InvalidOrder) as cm:
            c.place("sell", 3, 2651.0, post_only=True, reduce_only=True)
        self.assertIn("would open or flip", str(cm.exception))
        with self.assertRaises(ccxt.InvalidOrder):          # wrong side entirely
            c.place("buy", 1, 2649.0, post_only=True, reduce_only=True)
        o = c.place("sell", 2, 2651.0, post_only=True, reduce_only=True)
        self.assertEqual(o["status"], "open")

    def test_the_account_snapshot_is_in_usd_and_says_so(self):
        """2026-10-26: the snapshot published a EUR account's figures
        unlabelled and the panel's NAV took them as USD. It asks for USD."""
        acc = self.gw.account_snapshot()["accounts"][0]
        self.assertIn(("main", "account_summary", {"currency": "USD"}), self.up.reads)
        self.assertEqual((acc["currency"], acc["equity"], acc["unrealized"]),
                         ("USD", 50000.0, 120.0))

    def test_no_account_switch_is_ever_armed(self):
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2)
        c.place("buy", 1, 2649.0, post_only=True)
        self.gw.rearm_accounts()
        self.assertEqual(self.up.dms, [])
        self.assertIn("no venue-side cancel-all", self.gw.status()["account_switch"]["main"])

    def test_a_silent_bot_is_reaped_and_its_orders_cancelled(self):
        c = self.lease()
        self.up.push_ticker(2650.0, 2650.2)
        o = c.place("buy", 1, 2649.0, post_only=True)
        c.stop()
        self.assertTrue(wait_for(lambda: any(x[0] == "cancel" and o["id"] in x[3]
                                             for x in self.up.calls)))

    def test_the_network_must_match(self):
        c = Lease("live_bot", MGC, "main", port=self.gw.port, token=TOKEN, dms_s=60.0,
                  request_timeout_s=3.0, network="live")
        self.leases.append(c)
        self.assertFalse(c.start(wait_s=3.0))
        self.assertIn("network mismatch", c.reason)


class AdoptionTest(GatewayCase):
    """A restarted gateway re-owns the book from the order references."""

    def resting_for(self, slots):
        mine = CL.make(slots.slot("mgc_grid"), 123456, 1)
        return {"main": [
            {"id": "77", "clientOrderId": mine, "symbol": MGC, "side": "buy",
             "amount": 1.0, "remaining": 1.0, "status": "open"},
            {"id": "78", "clientOrderId": "", "symbol": MGC, "side": "sell", "status": "open"}]}

    def test_our_order_is_adopted_and_a_hand_placed_one_left_alone(self):
        self.assertEqual(self.gw.counters["adopted"], 1)
        self.assertTrue(self.gw._owned["77"].post_only)     # every quote of ours is
        c = self.lease()
        c.cancel_all()
        cancels = [x for x in self.up.calls if x[0] == "cancel"]
        self.assertEqual(cancels[-1][3], ("77",))


# ── the upstream against real ib_async objects ──────────────────────────────
def _details(last="20261229", mult="10", tick=0.1, con_id=551601561):
    from ib_async import ContractDetails, Future
    c = Future(symbol="MGC", exchange="COMEX", currency="USD", conId=con_id,
               lastTradeDateOrContractMonth=last, multiplier=mult, localSymbol="MGCZ6",
               tradingClass="MGC")
    return ContractDetails(contract=c, minTick=tick, longName="E-micro Gold")


class FakeIB:
    """The slice of ib_async.IB the upstream uses, synchronous state."""

    def __init__(self):
        self._trades, self._fills, self._positions, self.calls = [], [], [], []
        self.connected = True
        self.reject_next = ""
        self.summary = []
        self.errors = {}

    def isConnected(self):
        return self.connected

    def placeOrder(self, contract, order):
        from ib_async import OrderStatus, Trade
        self.calls.append(("placeOrder", contract.conId, order.action, order.totalQuantity,
                           order.lmtPrice, order.orderRef, order.account, order.tif))
        existing = next((t for t in self._trades if t.order is order), None)
        if existing is not None:
            return existing
        order.orderId = order.orderId or 500 + len(self._trades)
        status = "Cancelled" if self.reject_next else "Submitted"
        t = Trade(contract, order, OrderStatus(orderId=order.orderId, status=status,
                                               remaining=order.totalQuantity), [], [])
        if self.reject_next:
            self.errors[order.orderId] = self.reject_next
            self.reject_next = ""
        self._trades.append(t)
        return t

    def cancelOrder(self, order, manualCancelOrderTime=""):
        self.calls.append(("cancelOrder", order.orderId))
        t = next(t for t in self._trades if t.order is order)
        t.orderStatus.status = "Cancelled"
        return t

    def openTrades(self):
        from ib_async import OrderStatus
        return [t for t in self._trades if t.orderStatus.status in OrderStatus.ActiveStates]

    def trades(self):
        return list(self._trades)

    def fills(self):
        return list(self._fills)

    def positions(self, account=""):
        return list(self._positions)

    def portfolio(self, account=""):
        return []

    async def accountSummaryAsync(self, account=""):
        return list(self.summary)

    hist_bars: list = []

    async def reqHistoricalDataAsync(self, contract, endDateTime, durationStr, barSizeSetting,
                                     whatToShow, useRTH, formatDate=1, keepUpToDate=False,
                                     chartOptions=(), timeout=60):
        self.calls.append(("hist", contract.conId, endDateTime, durationStr, barSizeSetting,
                           whatToShow, useRTH, formatDate))
        return list(self.hist_bars)


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        self.up = U.IbkrUpstream({"main": ACCOUNT_ID}, [CFG.ContractSpec("MGC", "COMEX")],
                                 network="paper")
        self.ib = FakeIB()
        self.up.ib = self.ib
        self.up._call = lambda coro, _t: asyncio.run(coro)
        cd = _details()
        m = U.market_from_details(cd, self.up._specs[0])
        self.up._markets[m["symbol"]] = m
        self.up._contracts[m["symbol"]] = cd.contract
        self.up._sym_of[cd.contract.conId] = m["symbol"]
        self.pushed = []
        self.up.set_handlers(on_ticker=lambda s, t: self.pushed.append(("ticker", s, t)),
                             on_fill=lambda a, t: self.pushed.append(("fill", a, t)),
                             on_order=lambda a, o: self.pushed.append(("order", a, o)),
                             on_event=lambda k: self.pushed.append(("event", k)))

    # ── fetch_ohlcv: one reqHistoricalData of midpoint bars ─────────────────
    def _bars(self, start_s: int, n: int, step_s: int = 3600):
        from types import SimpleNamespace as NS
        return [NS(date=datetime.fromtimestamp(start_s + k * step_s, tz=timezone.utc),
                   open=1.0 + k, high=2.0 + k, low=0.5 + k, close=1.5 + k, volume=-1)
                for k in range(n)]

    def test_ohlcv_is_one_midpoint_request_from_since(self):
        t0 = int(time.time()) // 3600 * 3600 - 100 * 3600
        self.ib.hist_bars = self._bars(t0 - 2 * 3600, 6)    # IB pads before since
        rows = self.up.read("main", "fetch_ohlcv",
                            {"symbol": MGC, "timeframe": "1h", "since": t0 * 1000,
                             "limit": 3})
        self.assertEqual([r[0] for r in rows], [(t0 + k * 3600) * 1000 for k in range(3)])
        self.assertEqual(rows[0], [t0 * 1000, 3.0, 4.0, 2.5, 3.5, 0.0])
        call = self.ib.calls[-1]
        self.assertEqual(call[0], "hist")
        # the window: since + 3 bars, as an end time and a duration
        self.assertEqual(call[2], datetime.fromtimestamp(t0 + 3 * 3600, tz=timezone.utc))
        self.assertEqual(call[3:8], ("10800 S", "1 hour", "MIDPOINT", False, 2))

    def test_ohlcv_without_since_is_the_latest_window(self):
        t0 = int(time.time()) // 60 * 60 - 10 * 60
        self.ib.hist_bars = self._bars(t0, 10, 60)
        rows = self.up.read("main", "fetch_ohlcv", {"symbol": MGC, "timeframe": "1m",
                                                     "limit": 4})
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[-1][0], (t0 + 9 * 60) * 1000)
        self.assertEqual(self.ib.calls[-1][2], "")          # "" = up to now

    def test_daily_bars_are_dates(self):
        import datetime as dt
        from types import SimpleNamespace as NS
        self.ib.hist_bars = [NS(date=dt.date(2026, 10, 1), open=1, high=1, low=1, close=4100.0,
                                volume=10)]
        rows = self.up.read("main", "fetch_ohlcv", {"symbol": MGC, "timeframe": "1d"})
        self.assertEqual(rows[0][0], int(datetime(2026, 10, 1, tzinfo=timezone.utc)
                                         .timestamp() * 1000))

    def test_ohlcv_refuses_what_it_cannot_serve(self):
        with self.assertRaises(ccxt.BadSymbol):
            self.up.read("main", "fetch_ohlcv", {"symbol": "GC/USD:USD-200101",
                                                 "timeframe": "1h"})
        with self.assertRaises(ccxt.BadRequest):
            self.up.read("main", "fetch_ohlcv", {"symbol": MGC, "timeframe": "2h"})

    def test_an_unanswered_request_is_a_timeout_not_an_empty_window(self):
        # ib_async answers a timeout with an empty list: a pager told "empty"
        # would skip the window
        from types import SimpleNamespace as NS
        self.ib.hist_bars = []
        since = int(time.time() - 86400) * 1000

        def upstream_clock(*ticks):
            # the upstream's own view of ``time`` (asyncio keeps the real one)
            it = iter(ticks)
            return NS(time=time.time, monotonic=lambda: next(it))
        with mock.patch.object(U, "time", upstream_clock(0.0, U.HIST_TIMEOUT_S)):
            with self.assertRaises(ccxt.RequestTimeout):
                self.up.read("main", "fetch_ohlcv", {"symbol": MGC, "timeframe": "1h",
                                                     "since": since})
        with mock.patch.object(U, "time", upstream_clock(0.0, 0.2)):   # quick: a closed market
            self.assertEqual(self.up.read("main", "fetch_ohlcv", {
                "symbol": MGC, "timeframe": "1h", "since": since}), [])

    def test_a_caller_may_let_the_gateway_wait_longer_up_to_the_cap(self):
        self.ib.hist_bars = self._bars(int(time.time()) // 3600 * 3600 - 3600, 1)
        waits = []
        orig = self.ib.reqHistoricalDataAsync

        async def spy(*a, timeout=60, **kw):
            waits.append(timeout)
            return await orig(*a, timeout=timeout, **kw)
        self.ib.reqHistoricalDataAsync = spy
        for asked in (None, 40, 600):
            self.up.read("main", "fetch_ohlcv", {"symbol": MGC, "timeframe": "1h", "limit": 1,
                                                 "params": {"timeout_s": asked}})
        self.assertEqual(waits, [U.HIST_TIMEOUT_S, 40.0, U.HIST_TIMEOUT_MAX_S])

    def test_durations_are_what_ib_accepts(self):
        self.assertEqual(U.IbkrUpstream._duration(3600), "3600 S")
        self.assertEqual(U.IbkrUpstream._duration(86400), "86400 S")
        self.assertEqual(U.IbkrUpstream._duration(2.5 * 86400), "3 D")
        self.assertEqual(U.IbkrUpstream._duration(1000 * 86400), "3 Y")
        # every window holds a full 1,000-bar page
        for size, bar_s, window_s in U.BAR_SIZES.values():
            self.assertGreaterEqual(window_s // bar_s, 1000, size)

    def test_a_contract_becomes_a_ccxt_shaped_future_market(self):
        m = U.market_from_details(_details(), CFG.ContractSpec("MGC", "COMEX"))
        self.assertEqual(m["symbol"], MGC)
        self.assertEqual((m["base"], m["quote"], m["settle"], m["type"]),
                         ("MGC", "USD", "USD", "future"))
        self.assertTrue(m["future"] and m["contract"] and not m["swap"] and not m["spot"])
        self.assertEqual((m["contractSize"], m["precision"]), (10.0, {"amount": 1.0, "price": 0.1}))
        self.assertEqual(m["id"], "551601561")
        self.assertEqual(m["expiryDatetime"], "2026-12-29T00:00:00Z")
        self.assertEqual(m["info"]["localSymbol"], "MGCZ6")

    def test_one_symbol_two_classes_are_two_markets(self):
        """IB files the 1,000 oz micro silver as symbol SI, class SIL: the
        SI spec lists both sizes, and one name for both would let a bot trade
        5,000 oz thinking it trades 1,000. A class other than the symbol's is
        named by its class; a single-class symbol keeps its name."""
        from ib_async import ContractDetails, Future

        def si(tc, mult, local):
            return ContractDetails(contract=Future(
                symbol="SI", exchange="COMEX", currency="USD", conId=hash(local) & 0xFFFF,
                lastTradeDateOrContractMonth="20270329", multiplier=mult,
                localSymbol=local, tradingClass=tc), minTick=0.005)
        both = {"SI", "SIL"}
        spec = CFG.ContractSpec("SI", "COMEX")
        big = U.market_from_details(si("SI", "5000", "SIH7"), spec,
                                    U.future_base(si("SI", "5000", "SIH7").contract, spec, both))
        micro_cd = si("SIL", "1000", "SILH7")
        micro = U.market_from_details(micro_cd, spec, U.future_base(micro_cd.contract, spec, both))
        self.assertEqual((big["symbol"], big["contractSize"]), ("SI/USD:USD-270329", 5000.0))
        self.assertEqual((micro["symbol"], micro["base"], micro["contractSize"]),
                         ("SIL/USD:USD-270329", "SIL", 1000.0))
        self.assertEqual(U.databento_symbol(micro), "SILH7")
        # the spec naming the class names its markets by it, alone in the listing
        only = CFG.ContractSpec("SI", "COMEX", trading_class="SIL")
        self.assertEqual(U.future_base(micro_cd.contract, only, {"SIL"}), "SIL")
        # one class whose name differs (MGC is MGC; a lone class) keeps the symbol
        self.assertEqual(U.future_base(micro_cd.contract, spec, {"SIL"}), "SI")

    def test_a_future_spec_may_name_its_trading_class(self):
        spec = CFG.parse_contract({"symbol": "si", "exchange": "COMEX", "trading_class": "sil"})
        self.assertEqual((spec.sec_type, spec.trading_class), ("FUT", "SIL"))
        self.assertEqual(spec.as_dict()["trading_class"], "SIL")
        self.assertNotIn("trading_class", CFG.parse_contract(
            {"symbol": "MGC", "exchange": "COMEX"}).as_dict())
        for bad in ({"symbol": "SI", "exchange": "COMEX", "expiries": ["202703"]},
                    {"symbol": "XAUUSD", "exchange": "SMART", "sec_type": "CMDTY",
                     "trading_class": "X"}):
            with self.assertRaises(CFG.ConfigError, msg=bad):
                CFG.parse_contract(bad)

    def test_a_market_carries_its_delivery_month_and_first_delivery_day(self):
        """1OZZ6 is the DECEMBER contract and last trades on 25 Nov: its basis
        follows December, which reaches spot on its first delivery day."""
        cd = _details(last="20261125")
        cd.contractMonth = "202612"
        m = U.market_from_details(cd, CFG.ContractSpec("MGC", "COMEX"))
        self.assertEqual((m["info"]["contractMonth"], m["info"]["firstDeliveryDate"],
                          m["info"]["lastTradeDate"]), ("202612", "20261201", "20261125"))
        self.up._markets = {m["symbol"]: m}
        row = self.up.market_rows()[0]
        self.assertEqual((row["contract_month"], row["delivery"], row["expiry"]),
                         ("202612", "20261201", "20261125"))
        bare = U.market_from_details(_details(), CFG.ContractSpec("MGC", "COMEX"))
        self.assertIsNone(bare["info"]["firstDeliveryDate"])     # TWS sent no month

    def test_the_own_symbol_travels_whole_with_its_margin_rate(self):
        with mock.patch.object(self.up, "_im_rate_of", return_value=0.05):
            payload = self.up.markets(MGC)
        self.assertEqual(payload["markets"][MGC]["limits"]["leverage"]["max"], 20.0)
        self.assertIn("info", payload["markets"][MGC])
        rows = self.up.market_rows()
        self.assertEqual(rows[0]["symbol"], MGC)
        self.assertEqual((rows[0]["contract_size"], rows[0]["venue_name"]), (10.0, "MGCZ6"))

    def test_place_carries_our_reference_and_waits_for_the_ack(self):
        o = self.up.place("main", MGC, "buy", 2, 2649.5, post_only=True, reduce_only=False,
                          cloid="0xa71e0001")
        call = self.ib.calls[-1]
        self.assertEqual(call[:2], ("placeOrder", 551601561))
        self.assertEqual(call[2:], ("BUY", 2.0, 2649.5, "0xa71e0001", ACCOUNT_ID, "GTC"))
        self.assertEqual((o["id"], o["status"], o["side"], o["amount"], o["remaining"]),
                         ("500", "open", "buy", 2.0, 2.0))
        self.assertEqual(o["clientOrderId"], "0xa71e0001")

    def test_a_rejection_surfaces_as_the_refusal_it_is(self):
        self.ib.reject_next = "201: Order rejected - reason: insufficient margin"
        with mock.patch.object(U, "ACK_WAIT_S", 0.2):
            self.up._order_errors = self.ib.errors      # what _on_error would have kept
            with self.assertRaises(ccxt.InvalidOrder) as cm:
                self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True,
                              reduce_only=False, cloid="x")
        self.assertIn("insufficient margin", str(cm.exception))

    TOKEN = ("Order rejected - reason:BEFORE WE CAN ACCEPT YOUR ORDER IN THIS SECURITY, "
             "PLEASE LOGIN TO CLIENT PORTAL AND VERIFY USING THE TOKEN WE <br>EMAILED TO YOU.")

    def test_a_late_rejection_pauses_the_symbols_orders(self):
        """2026-10-09: TWS acknowledged each order, THEN rejected it (201,
        verify a token first); the place had returned, so the bot re-placed
        the vanished order every pass. Now one rejection refuses the
        symbol's new orders for reject_pause_s, cancels still go."""
        o = self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True, reduce_only=False,
                          cloid="c1")
        self.up._on_error(int(o["id"]), 201, self.TOKEN)        # after the ack
        n = len(self.ib.calls)
        with self.assertRaises(ccxt.InvalidOrder) as cm:
            self.up.place("main", MGC, "buy", 1, 2649.4, post_only=True, reduce_only=False,
                          cloid="c2")
        self.assertIn("paused", str(cm.exception))
        self.assertIn("VERIFY USING THE TOKEN WE EMAILED", str(cm.exception))   # no <br>
        with self.assertRaises(ccxt.InvalidOrder):
            self.up.amend("main", MGC, o["id"], "buy", 2649.6, 1, cloid="c1",
                          post_only=True, reduce_only=False)
        self.assertEqual(len(self.ib.calls), n)                  # nothing reached TWS
        self.assertIn(MGC, self.up.status()["orders_paused"])
        self.up.cancel("main", MGC, [o["id"]])                   # cancels are never paused
        self.assertEqual(self.ib.calls[-1][0], "cancelOrder")
        # the pause runs out: orders go again
        until, why = self.up._paused[MGC]
        self.up._paused[MGC] = (time.time() - 1, why)
        self.assertIsNone(self.up.orders_paused(MGC))
        self.up.place("main", MGC, "buy", 1, 2649.4, post_only=True, reduce_only=False,
                      cloid="c3")
        self.assertEqual(self.ib.calls[-1][0], "placeOrder")
        self.assertEqual(self.up.status()["orders_paused"], {})

    MARGIN = ("Order rejected - reason:We are unable to accept your order. Your Available "
              "Funds are in sufficient to cover the change in the <br>account's margin "
              "requirements if this order executes. In order to obtain the desired position "
              "your Equity with<br> Loan Value [50409.13 EUR] must exceed the new total "
              "Initial Margin of  [51302.21 EUR].")

    def _long(self, qty):
        from types import SimpleNamespace as NS
        con_id = self.up._contracts[MGC].conId
        self.ib._positions = [NS(account=ACCOUNT_ID, contract=NS(conId=con_id), position=qty)]

    def test_a_margin_rejection_holds_only_position_adding_orders(self):
        """2026-11-16: a fully margined account; two bots each re-sent an
        entry every 60 s. A margin rejection holds the ACCOUNT's adding
        orders; reducing ones still go (they free margin)."""
        self._long(3)
        o = self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True, reduce_only=False,
                          cloid="c1")
        self.up._on_error(int(o["id"]), 201, self.MARGIN)
        self.assertIsNone(self.up.orders_paused(MGC))              # not the symbol pause
        self.assertIn("main", self.up.status()["margin_hold"])
        n = len(self.ib.calls)
        with self.assertRaises(ccxt.InvalidOrder) as cm:
            self.up.place("main", MGC, "buy", 1, 2649.4, post_only=True, reduce_only=False,
                          cloid="c2")
        self.assertIn("margin", str(cm.exception))
        self.assertNotIn("<br>", str(cm.exception))
        with self.assertRaises(ccxt.InvalidOrder):                 # a flip adds: held
            self.up.place("main", MGC, "sell", 4, 2650.0, post_only=True,
                          reduce_only=False, cloid="c3")
        self.assertEqual(len(self.ib.calls), n)                     # nothing reached TWS
        self.up.place("main", MGC, "sell", 2, 2650.0, post_only=True, reduce_only=False,
                      cloid="c4")                                   # reduces: goes
        self.up.place("main", MGC, "sell", 1, 2650.0, post_only=True, reduce_only=True,
                      cloid="c5")
        self.assertEqual(len(self.ib.calls), n + 2)

    def test_margin_holds_back_off_and_a_fill_lifts_one(self):
        from types import SimpleNamespace as NS
        o = self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True, reduce_only=False,
                          cloid="c1")
        holds = []
        for _ in range(6):
            self.up._on_error(int(o["id"]), 201, self.MARGIN)
            until, level, why = self.up._margin_hold["main"]
            holds.append(round(until - time.time()))
            self.up._on_error(int(o["id"]), 201, self.MARGIN)      # in flight: no longer
            self.assertEqual(self.up._margin_hold["main"][1], level)
            self.up._margin_hold["main"] = (time.time() - 1, level, why)   # it ran out
        self.assertEqual(holds, [60, 120, 240, 480, 900, 900])
        # long quiet after the last one: starts over at 1x
        self.up._margin_hold["main"] = (time.time() - U.MARGIN_HOLD_MAX_S - 5, 6, "x")
        self.up._on_error(int(o["id"]), 201, self.MARGIN)
        self.assertEqual(self.up._margin_hold["main"][1], 1)
        # a fill on the account lifts it at once
        self.up._lift_margin_hold("main")
        self.assertIsNone(self.up.margin_held("main"))
        self.up.place("main", MGC, "buy", 1, 2649.4, post_only=True, reduce_only=False,
                      cloid="c2")
        self.assertEqual(self.ib.calls[-1][0], "placeOrder")
        self.up.reject_pause_s = 0.0                               # off
        self.up._margin_hold.clear()
        self.up._on_error(int(o["id"]), 201, self.MARGIN)
        self.assertEqual(self.up._margin_hold, {})

    def _exec(self, eid, ref, *, side="SLD", when=None, fee=None):
        from ib_async import CommissionReport, Execution, Fill
        when = when or datetime.now(timezone.utc)
        ex = Execution(execId=eid, time=when, acctNumber=ACCOUNT_ID, exchange="COMEX",
                       side=side, shares=1.0, price=4200.0, permId=7, orderId=0,
                       orderRef=ref, lastLiquidity=2)
        rep = (CommissionReport(execId=eid, commission=fee, currency="USD")
               if fee is not None else CommissionReport())
        return Fill(self.up._contracts[MGC], ex, rep, when)

    def test_a_manual_tws_trade_is_pushed_to_the_bot_once_then_with_its_fee(self):
        """2026-11-16: 17 GOL closed by hand in TWS reached no bot (TWS
        pushes an API client only its own orders' executions); the MT5 hedge
        waited for the parity check. reqExecutions returns them: pushed."""
        fills = [self._exec("m.1", "ActivityMonitor"),
                 self._exec("m.2", ""),
                 self._exec("own.1", "0xa71e0001000660660a4e0de8000048ce"),   # ours
                 self._exec("h.1", "acph:77019:x"),                              # a hedge
                 self._exec("old.1", "", when=datetime.now(timezone.utc) - timedelta(hours=1))]
        for f in fills:
            self.up._take_manual_fill(f)
        got = [(a, t["id"], t["info"]["manual"], t["fee"]) for k, a, t in self.pushed
               if k == "fill"]
        self.assertEqual(got, [("main", "m.1", True, None), ("main", "m.2", True, None)])
        for f in fills:                                   # the next poll: nothing again
            self.up._take_manual_fill(f)
        self.assertEqual(len([p for p in self.pushed if p[0] == "fill"]), 2)
        # the fee arrives on a later poll: m.1 pushed once more, with it
        self.up._take_manual_fill(self._exec("m.1", "ActivityMonitor", fee=0.31))
        self.up._take_manual_fill(self._exec("m.1", "ActivityMonitor", fee=0.31))
        last = [t for k, a, t in self.pushed if k == "fill"]
        self.assertEqual(len(last), 3)
        self.assertEqual((last[-1]["id"], last[-1]["fee"]["cost"]), ("m.1", 0.31))
        # a fee later than the bot waits for one: journaled, not pushed
        self.up._take_manual_fill(self._exec("m.4", ""))
        self.up._manual_fee_due["m.4"] -= U.MANUAL_FEE_PUSH_S + 1
        n = len(self.pushed)
        self.up._take_manual_fill(self._exec("m.4", "", fee=0.31))
        self.assertEqual(len(self.pushed), n)
        self.assertNotIn("m.4", self.up._manual_fee_due)
        # a push the session already made (execDetails) is never pushed again
        self.up._on_exec(None, self._exec("m.3", ""))
        n = len(self.pushed)
        self.up._take_manual_fill(self._exec("m.3", ""))
        self.assertEqual(len(self.pushed), n)

    def test_a_manual_fill_lifts_the_margin_hold(self):
        self.up._margin_hold["main"] = (time.time() + 60, 1, "x")
        self.up._take_manual_fill(self._exec("m.9", ""))
        self.assertIsNone(self.up.margin_held("main"))

    def test_the_manual_poll_is_off_at_zero(self):
        up = U.IbkrUpstream({"main": ACCOUNT_ID}, [CFG.ContractSpec("MGC", "COMEX")],
                            network="paper", manual_fills_poll_s=0)
        self.assertEqual(up.manual_fills_poll_s, 0.0)

    def test_no_pause_when_it_is_off_or_for_other_errors(self):
        o = self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True, reduce_only=False,
                          cloid="c1")
        self.up._on_error(int(o["id"]), 202, "Order Canceled - reason:")   # a cancel ack
        self.assertIsNone(self.up.orders_paused(MGC))
        self.up.reject_pause_s = 0.0
        self.up._on_error(int(o["id"]), 201, self.TOKEN)
        self.assertIsNone(self.up.orders_paused(MGC))

    def test_amend_keeps_the_id_and_cancel_uses_the_resting_order(self):
        o = self.up.place("main", MGC, "buy", 1, 2649.5, post_only=True, reduce_only=False,
                          cloid="c1")
        a = self.up.amend("main", MGC, o["id"], "buy", 2649.8, 1, cloid="c2",
                          post_only=True, reduce_only=False)
        self.assertEqual((a["id"], a["price"], a["clientOrderId"]), (o["id"], 2649.8, "c1"))
        self.assertEqual(self.ib.calls[-1][0], "placeOrder")
        out = self.up.cancel("main", MGC, [o["id"]])
        self.assertEqual(out, [{"id": o["id"], "status": "canceled", "clientOrderId": "c1"}])
        self.assertEqual(self.ib.calls[-1], ("cancelOrder", int(o["id"])))
        with self.assertRaises(ccxt.OrderNotFound):
            self.up.cancel("main", MGC, [o["id"]])         # gone: not resting any more
        self.assertEqual(self.up.read("main", "fetch_order", {"id": o["id"]})["status"],
                         "canceled")

    def test_a_fill_is_pushed_as_a_ccxt_own_trade(self):
        from ib_async import CommissionReport, Execution, Fill
        c = self.up._contracts[MGC]
        ex = Execution(execId="0000e1a7.1", time=datetime.now(timezone.utc), acctNumber=ACCOUNT_ID,
                       exchange="COMEX", side="SLD", shares=1.0, price=2650.3, permId=9,
                       orderId=500, orderRef="0xa71e0001", lastLiquidity=1)
        rep = CommissionReport(execId="0000e1a7.1", commission=0.62, currency="USD",
                               realizedPNL=0.0)
        self.up._on_exec(None, Fill(c, ex, rep, datetime.now(timezone.utc)))
        kind, account, t = self.pushed[-1]
        self.assertEqual((kind, account), ("fill", "main"))
        self.assertEqual((t["id"], t["order"], t["symbol"], t["side"], t["amount"], t["price"]),
                         ("0000e1a7.1", "500", MGC, "sell", 1.0, 2650.3))
        self.assertEqual((t["fee"], t["takerOrMaker"]), ({"cost": 0.62, "currency": "USD"}, "maker"))
        self.up._on_exec(None, Fill(c, ex, rep, datetime.now(timezone.utc)))   # replayed
        self.assertEqual(sum(1 for p in self.pushed if p[0] == "fill"), 1)

    def test_the_fee_follows_the_fill_in_a_second_push(self):
        """2026-10-09: ib_async hands every fill an EMPTY CommissionReport
        (0 commission, 0 realized) until TWS's report for that execution
        lands, and those zeros went out as the fill's fee and realized PnL —
        MGC's IBKR leg showed 0 realized, the day −191 USD for +2.50 earned.
        Now the first push has no fee and no realized figure; the report
        pushes the same fill again, once, with the fee."""
        from ib_async import CommissionReport, Execution, Fill
        c = self.up._contracts[MGC]
        ex = Execution(execId="0000e1a7.2", time=datetime.now(timezone.utc), acctNumber=ACCOUNT_ID,
                       exchange="COMEX", side="BOT", shares=1.0, price=4205.8, permId=10,
                       orderId=501, orderRef="0xa71e0002", lastLiquidity=1)
        fill = Fill(c, ex, CommissionReport(), datetime.now(timezone.utc))   # the placeholder
        self.up._on_exec(None, fill)
        _k, _a, first = self.pushed[-1]
        self.assertIsNone(first["fee"])
        self.assertNotIn("realized_pnl", first["info"])
        self.assertIsNone(first["info"]["ib_realized_pnl_net"])
        # TWS's report, written INTO the placeholder as ib_async does;
        # realizedPNL is IB's UNSET on an opening fill
        rep = fill.commissionReport
        rep.execId, rep.commission, rep.currency = "0000e1a7.2", 1.17, "USD"
        rep.realizedPNL = 1.7976931348623157e308
        self.up._on_commission(None, fill, rep)
        _k, account, second = self.pushed[-1]
        self.assertEqual((account, second["id"]), ("main", "0000e1a7.2"))
        self.assertEqual(second["fee"], {"cost": 1.17, "currency": "USD"})
        self.assertIsNone(second["info"]["ib_realized_pnl_net"])       # unset, not 1.8e308
        self.up._on_commission(None, fill, rep)                         # again: nothing
        self.assertEqual(sum(1 for p in self.pushed if p[0] == "fill"), 2)

    def test_a_replayed_fills_commission_is_not_pushed(self):
        from ib_async import CommissionReport, Execution, Fill
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        ex = Execution(execId="0000e1a7.3", time=old, acctNumber=ACCOUNT_ID, side="BOT",
                       shares=1.0, price=4200.0, orderId=502)
        rep = CommissionReport(execId="0000e1a7.3", commission=1.17, currency="USD")
        fill = Fill(self.up._contracts[MGC], ex, rep, old)
        self.up._on_exec(None, fill)
        self.up._on_commission(None, fill, rep)
        self.assertFalse([p for p in self.pushed if p[0] == "fill"])

    def test_a_ticker_needs_both_sides(self):
        from ib_async import Ticker
        c = self.up._contracts[MGC]

        def ticker(**fields):
            # ib_async's Ticker takes its fields by assignment, not by init
            t = Ticker(contract=c)
            for k, v in fields.items():
                setattr(t, k, v)
            return t
        t = ticker(bid=2650.0, ask=2650.2, bidSize=3, askSize=5, last=2650.1,
                   time=datetime.now(timezone.utc), marketDataType=1)
        self.up._on_tickers({t})
        d = self.pushed[-1][2]
        self.assertEqual((d["symbol"], d["bid"], d["ask"], d["bidVolume"]), (MGC, 2650.0, 2650.2, 3.0))
        self.up._on_tickers({ticker(bid=-1, ask=2650.2)})              # one-sided
        self.assertEqual(self.pushed[-1][2], d)

    def test_depth_rows_become_a_book_summed_per_price_best_first(self):
        """TWS's depth rows as the probe saw them on 1OZ (2026-10-08): one
        price on two rows, rows not in price order."""
        from ib_async import DOMLevel, Ticker
        t = Ticker(contract=self.up._contracts[MGC])
        t.domBids = [DOMLevel(4160.75, 25.0, ""), DOMLevel(4160.0, 59.0, ""),
                     DOMLevel(4160.25, 55.0, ""), DOMLevel(4159.75, 45.0, ""),
                     DOMLevel(4159.75, 55.0, ""), DOMLevel(0.0, 0.0, "")]
        t.domAsks = [DOMLevel(4161.75, 59.0, ""), DOMLevel(4161.5, 15.0, "")]
        b = self.up.book_dict(MGC, t)
        self.assertEqual(b["bids"], [[4160.75, 25.0], [4160.25, 55.0], [4160.0, 59.0],
                                     [4159.75, 100.0]])
        self.assertEqual(b["asks"], [[4161.5, 15.0], [4161.75, 59.0]])
        self.up._h["book"] = lambda sym, bk: self.pushed.append(("book", sym, bk))
        t.bid, t.ask = 4160.75, 4161.5                     # the quote update carries it
        self.up._on_tickers({t})
        self.assertEqual([k for k, *_ in self.pushed[-2:]], ["ticker", "book"])
        self.assertEqual(self.pushed[-1][2]["bids"][0], [4160.75, 25.0])

    def test_a_depth_refusal_is_not_a_market_data_refusal(self):
        """No depth subscription: the book falls back to the top of book;
        the symbol's quotes — the bot's market-data verdict — stay up."""
        self.up._symbols.add(MGC)
        self.up._depth_reqs[77] = MGC
        self.up._on_error(77, 2152, "Exchanges - Depth: COMEX", self.up._contracts[MGC])
        self.assertIn(77, self.up._depth_reqs)                 # a notice: kept
        self.up._on_error(77, 10092, "Deep market data is not supported",
                          self.up._contracts[MGC])
        self.assertNotIn(77, self.up._depth_reqs)
        self.assertIn(MGC, self.up.status()["depth"]["unavailable"])
        self.assertTrue(self.up.public_ok_for(MGC))            # quotes untouched
        self.assertEqual(self.up.status()["market_data_refused"], {})

    def test_a_depth_reset_keeps_the_depth_book(self):
        """317 = TWS restarts the book on the same request (2026-10-19 23:02):
        the request stays and the symbol keeps its depth."""
        self.up._symbols.add(MGC)
        self.up._depth_reqs[77] = MGC
        self.up._on_error(77, 317, "Market depth data has been RESET. Please empty "
                          "deep book contents before applying any new entries.",
                          self.up._contracts[MGC])
        self.assertIn(77, self.up._depth_reqs)
        self.assertNotIn(MGC, self.up.status()["depth"]["unavailable"])

    def test_a_market_data_refusal_takes_the_symbol_down(self):
        self.up._symbols.add(MGC)
        self.assertTrue(self.up.public_ok)
        self.up._on_error(1, 10167, "Requested market data is not subscribed",
                          self.up._contracts[MGC])
        self.assertFalse(self.up.public_ok)
        self.assertEqual(self.pushed[-1], ("event", "market_data"))
        self.assertIn(MGC, self.up.status()["market_data_refused"])

    def test_a_refusal_is_per_symbol_and_the_next_client_asks_again(self):
        from types import SimpleNamespace as NS
        other = "GC/USD:USD-261229"
        self.up._symbols.update({MGC, other})
        self.up._md_error[other] = "354: not subscribed"      # GC refused, MGC fine
        self.assertFalse(self.up.public_ok)                   # the gateway: degraded
        self.assertTrue(self.up.public_ok_for(MGC))           # MGC's bot: quotes up
        self.assertFalse(self.up.public_ok_for(other))
        # a subscription bought since: the next attach re-requests the refused one
        self.up._md_error[MGC] = "10168: not subscribed"
        self.up._tickers[MGC] = object()
        sched = []
        self.up._loop = NS(call_soon_threadsafe=lambda f, *a: sched.append((f, a)))
        self.ib.reqMktData = lambda c, *a: ("ticker", c.conId)
        self.ib.cancelMktData = lambda c: self.ib.calls.append(("cancelMktData", c.conId))
        self.up.subscribe_ticker(MGC)
        for f, a in sched:
            f(*a)
        conid = self.up._contracts[MGC].conId
        self.assertEqual(self.ib.calls[-1], ("cancelMktData", conid))
        self.assertEqual(self.up._tickers[MGC], ("ticker", conid))
        self.assertTrue(self.up.public_ok_for(MGC))
        sched.clear()
        self.up.subscribe_ticker(MGC)                        # live: nothing to redo
        self.assertEqual(sched, [])

    def test_the_account_summary_is_the_flex_block(self):
        from ib_async import AccountValue
        def av(account, tag, value, currency):
            return AccountValue(account, tag, value, currency, "")
        self.ib.summary = [av(ACCOUNT_ID, "AvailableFunds", "40000", "USD"),
                           av(ACCOUNT_ID, "NetLiquidation", "50000", "USD"),
                           av(ACCOUNT_ID, "InitMarginReq", "2600", "USD"),
                           av(ACCOUNT_ID, "MaintMarginReq", "2400", "USD"),
                           av(ACCOUNT_ID, "UnrealizedPnL", "120", "BASE"),
                           av(ACCOUNT_ID, "UnrealizedPnL", "-5", "EUR"),
                           av("DU1", "NetLiquidation", "1", "USD")]
        s = self.up.read("main", "account_summary", {})
        self.assertEqual((s["availableMargin"], s["marginEquity"], s["initialMargin"],
                          s["totalUnrealized"]), (40000.0, 50000.0, 2600.0, 120.0))
        b = self.up.read("main", "fetch_balance", {})
        self.assertEqual((b["free"]["USD"], b["used"]["USD"], b["total"]["USD"]),
                         (40000.0, 2600.0, 50000.0))

    def test_a_eur_account_serves_the_bot_its_markets_currency(self):
        """TWS gives the margin figures in the account's BASE currency only.
        The bot asks in its market's quote (USD) and gets them converted at
        TWS's own ExchangeRate; the balance (the overview card) stays EUR."""
        from ib_async import AccountValue
        def av(tag, value, currency):
            return AccountValue(ACCOUNT_ID, tag, value, currency, "")
        self.ib.summary = [av("AvailableFunds", "10670.49", "EUR"),
                           av("NetLiquidation", "10670.49", "EUR"),
                           av("InitMarginReq", "0", "EUR")]
        self.ib.values = [av("ExchangeRate", "1.00", "BASE"), av("ExchangeRate", "1.00", "EUR"),
                          av("ExchangeRate", "0.893917", "USD")]
        self.ib.accountValues = lambda account="": list(self.ib.values)
        s = self.up.read("main", "account_summary", {"currency": "USD"})
        self.assertAlmostEqual(s["availableMargin"], 10670.49 / 0.893917, places=4)
        self.assertEqual((s["currency"], s["baseCurrency"]), ("USD", "EUR"))
        self.assertEqual(self.up.read("main", "account_summary", {})["marginEquity"], 10670.49)
        self.assertEqual(self.up.read("main", "fetch_balance", {})["total"], {"EUR": 10670.49})
        self.ib.values = self.ib.values[:2]                  # no USD rate from TWS yet
        s = self.up.read("main", "account_summary", {"currency": "USD"})
        self.assertIsNone(s["availableMargin"])               # never EUR passed off as USD
        self.assertIsNone(s["marginEquity"])

    def test_unrealized_falls_back_to_the_portfolio(self):
        """2026-10-26: TWS sent no $LEDGER UnrealizedPnL, so the account's
        unrealized was None. The portfolio's own P/L (the contract's USD at
        TWS's rate) stands in — and only while every position has an item."""
        from types import SimpleNamespace as NS
        from ib_async import AccountValue, Position
        def av(tag, value, currency):
            return AccountValue(ACCOUNT_ID, tag, value, currency, "")
        self.ib.summary = [av("NetLiquidation", "68794.02", "EUR")]
        self.ib.values = [av("ExchangeRate", "1.00", "EUR"), av("ExchangeRate", "0.894", "USD")]
        self.ib.accountValues = lambda account="": list(self.ib.values)
        c = self.up._contracts[MGC]
        self.ib._positions = [Position(ACCOUNT_ID, c, 12.0, 40833.36)]
        s = self.up.read("main", "account_summary", {"currency": "USD"})
        self.assertIsNone(s["totalUnrealized"])          # no portfolio item: unknown
        self.ib.portfolio = lambda account="": [NS(contract=c, unrealizedPNL=5379.2,
                                                   marketPrice=4531.6)]
        s = self.up.read("main", "account_summary", {"currency": "USD"})
        self.assertAlmostEqual(s["totalUnrealized"], 5379.2, places=6)
        self.assertAlmostEqual(s["portfolioValue"], 68794.02 / 0.894, places=4)
        s = self.up.read("main", "account_summary", {})
        self.assertAlmostEqual(s["totalUnrealized"], 5379.2 * 0.894, places=6)   # EUR
        self.ib._positions = []
        self.assertEqual(self.up.read("main", "account_summary", {})["totalUnrealized"], 0.0)

    def test_a_multi_account_login_subscribes_the_portfolio(self):
        """ib_async subscribes the portfolio at connect only on a one-account
        login; with several, the upstream asks for its account's itself."""
        asked = []

        async def connect(*_a, **_k):
            return None

        async def updates(account):
            asked.append(account)
        self.ib.connectAsync = connect
        self.ib.reqAccountUpdatesAsync = updates
        self.ib.reqMarketDataType = lambda _t: None
        self.up._backfill_executions = lambda: asyncio.sleep(0)
        for managed, want in (([ACCOUNT_ID], []), ([ACCOUNT_ID, "U999"], [ACCOUNT_ID])):
            asked.clear()
            self.ib.managedAccounts = lambda m=managed: list(m)
            asyncio.run(self.up._connect())
            self.assertEqual(asked, want, managed)

    def test_a_position_of_exactly_one_contract_is_a_position(self):
        """2026-10-09: _num() takes -1 for IB's "unset", so a position of
        exactly ONE contract short read as no position at all — the grid
        re-quoted the level it had just filled, then the reconciler closed
        the MT5 hedge of a short that was still open."""
        from ib_async import Position
        for qty, side in ((-1.0, "short"), (1.0, "long"), (-2.0, "short")):
            self.ib._positions = [Position(ACCOUNT_ID, self.up._contracts[MGC], qty, 42235.0)]
            p = self.up.read("main", "fetch_positions", {"symbols": [MGC]})
            self.assertEqual([(x["side"], x["contracts"]) for x in p], [(side, abs(qty))], qty)
        self.assertEqual(U._qty(-1), -1.0)
        self.assertIsNone(U._qty(1.7976931348623157e308))       # UNSET_DOUBLE
        self.assertIsNone(U._qty(float("nan")))
        self.assertIsNone(U._num(-1))                           # a PRICE of -1 stays unset

    def test_positions_are_in_contracts_with_the_entry_per_unit(self):
        from ib_async import Position
        self.ib._positions = [Position(ACCOUNT_ID, self.up._contracts[MGC], -3.0, 26480.0)]
        p = self.up.read("main", "fetch_positions", {"symbols": [MGC]})[0]
        self.assertEqual((p["symbol"], p["contracts"], p["side"], p["entryPrice"]),
                         (MGC, 3.0, "short", 2648.0))

    def test_the_margin_probe_is_the_whatif_over_the_notional(self):
        from ib_async import OrderState
        self.up._last[MGC] = {"bid": 2650.0, "ask": 2650.2}

        async def what_if(contract, order):
            self.ib.calls.append(("whatIf", order.orderType, order.totalQuantity))
            return OrderState(initMarginChange="1325.05")
        self.ib.whatIfOrderAsync = what_if
        rate = self.up._im_rate_of(MGC)
        self.assertAlmostEqual(rate, 1325.05 / (2650.1 * 10), places=6)
        self.assertEqual(self.ib.calls[-1], ("whatIf", "MKT", 1))

    def test_the_margin_probe_takes_ib_async_2s_list_answer(self):
        from ib_async import OrderState
        self.up._last[MGC] = {"bid": 2650.0, "ask": 2650.2}

        async def what_if(contract, order):
            return [OrderState(initMarginChange="1325.05")]
        self.ib.whatIfOrderAsync = what_if
        self.assertAlmostEqual(self.up._im_rate_of(MGC), 1325.05 / (2650.1 * 10), places=6)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._p = mock.patch.object(CFG, "gateways_dir", lambda: self.root)
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self._td.cleanup()

    def write(self, env: str, name="ib", **raw):
        d = self.root / name
        d.mkdir(exist_ok=True)
        (d / "gateway.json").write_text(json.dumps({"venue": "ibkr", **raw}), encoding="utf-8")
        (d / "gateway.env").write_text(env, encoding="utf-8")
        return d

    def test_complete_and_nothing_secret_in_status(self):
        self.write(f"ibkr_account = {ACCOUNT_ID}\nib_gateway_token = s3cr3t-handshake\n",
                   contracts=["MGC COMEX", {"symbol": "gc", "exchange": "comex"}])
        cfg = CFG.load("ib")
        self.assertTrue(cfg.complete, cfg.missing)
        self.assertEqual((cfg.network, cfg.port, cfg.listen_port, cfg.client_id),
                         ("paper", 7497, 5661, 7))
        self.assertEqual([c.as_dict() for c in cfg.contracts],
                         [{"symbol": "MGC", "exchange": "COMEX", "currency": "USD", "sec_type": "FUT"},
                          {"symbol": "GC", "exchange": "COMEX", "currency": "USD", "sec_type": "FUT"}])
        text = json.dumps(cfg.status())
        for secret in (ACCOUNT_ID, "s3cr3t-handshake"):
            self.assertNotIn(secret, text)

    def test_a_live_account_on_a_paper_gateway_is_named(self):
        self.write("ibkr_account = U1234567\n", contracts=["MGC COMEX"])
        self.assertIn("ibkr_account (a paper account", " ".join(CFG.load("ib").missing))
        self.write(f"ibkr_account = {ACCOUNT_ID}\n", network="live", contracts=["MGC COMEX"])
        cfg = CFG.load("ib")
        self.assertEqual((cfg.port, cfg.listen_port), (7496, 5660))
        self.assertIn("this one is a paper account", " ".join(cfg.missing))

    def test_missing_names_and_bad_contracts(self):
        self.write("", accounts=["main", "sub1"])
        miss = " ".join(CFG.load("ib").missing)
        for name in ("ibkr_account ", "ibkr_account_sub1", "contracts in gateway.json"):
            self.assertIn(name, miss)
        for bad in (["MGC"], [{"symbol": "MGC", "exchange": "COMEX", "sec_type": "FOP"}],
                    [{"symbol": "MGC", "exchange": "COMEX", "foo": 1}]):
            self.write("", contracts=bad)
            with self.assertRaises(CFG.ConfigError):
                CFG.load("ib")

    def test_another_gateways_folder_is_not_an_ibkr_one(self):
        d = self.root / "lt"
        d.mkdir()
        (d / "gateway.json").write_text(json.dumps({"venue": "lighter"}), encoding="utf-8")
        with self.assertRaises(CFG.ConfigError):
            CFG.load("lt")

    def test_scaffold_writes_the_network_and_its_ports(self):
        d = CFG.scaffold("ib_live", "live")
        raw = json.loads((d / "gateway.json").read_text(encoding="utf-8"))
        self.assertEqual((raw["name"], raw["network"], raw["port"], raw["listen_port"]),
                         ("ib_live", "live", 7496, 5660))
        self.assertTrue((d / "run_gateway.py").is_file() and (d / "README.md").is_file())


class ConnectorTest(GatewayCase):
    def setUp(self):
        super().setUp()
        self.fills = []
        self.conn = IbkrGatewayClient(gateway_port=self.gw.port, gateway_token=TOKEN,
                                      account="main", client_name="mgc_grid", symbol=MGC,
                                      dms_s=60.0, network="paper")
        self.conn.connect()
        self.feed = self.conn.make_feed(on_fill=self.fills.append)

    def tearDown(self):
        self.conn.disconnect()
        super().tearDown()

    def test_ibkrs_own_margin_judges_an_entry_never_leverage(self):
        """IB sets the margin per contract and has no leverage call: LEVERAGE
        1 asked an MGC entry for its whole notional (38,740 USD) and blocked
        it live, 2026-11-16 — the engine must take the market's rate."""
        self.assertTrue(IbkrGatewayClient.broker_margin)
        self.assertTrue(self.conn.broker_margin)

    def test_the_math_runs_on_the_gateways_markets_and_reaches_no_network(self):
        x = self.conn.exchange
        self.assertIsInstance(x, IbkrExchange)
        self.assertEqual(x.market(MGC)["contractSize"], 10.0)
        self.assertEqual(x.amount_to_precision(MGC, 2.7), "2")
        self.assertEqual(x.price_to_precision(MGC, 2650.123), "2650.1")
        self.assertTrue(self.conn.signs_elsewhere and self.conn.supports_amend)
        with self.assertRaises(Exception):
            x.fetch_ticker(MGC)             # no endpoint, no network

    def test_the_margin_block_and_a_fill_reach_the_engine(self):
        self.assertEqual(self.conn.flex_account()["availableMargin"], 40000.0)
        self.up.push_ticker(2650.0, 2650.2)
        o = self.conn.place_order(MGC, OrderSide.BUY, 1, OrderType.LIMIT, 2649.0,
                                  params={"postOnly": True})
        self.up.h["on_fill"]("main", {"id": "e1", "order": o.order_id, "symbol": MGC,
                                      "side": "buy", "amount": 1.0, "price": 2649.0,
                                      "timestamp": now_ms(), "fee": {"cost": 0.62, "currency": "USD"},
                                      "takerOrMaker": "maker", "info": {}})
        self.assertTrue(wait_for(lambda: self.fills))
        self.assertEqual((self.fills[0].order_id, self.fills[0].taker_or_maker),
                         (o.order_id, "maker"))
        self.assertTrue(wait_for(lambda: self.feed.get_ticker() is not None))
        self.assertEqual(self.feed.get_ticker().ask, 2650.2)
        with self.assertRaises(ccxt.InvalidOrder):
            self.conn.place_order(MGC, OrderSide.BUY, 1, OrderType.LIMIT, 2650.5,
                                  params={"postOnly": True})

    def test_ohlcv_is_routed_to_the_gateway_by_name(self):
        rows = self.conn.exchange.fetch_ohlcv(MGC, "1h", since=1_799_000_000_000, limit=7)
        self.assertEqual(rows, [[1_800_000_000_000, 1.0, 2.0, 0.5, 1.5, 0.0]])
        what = [r for r in self.up.reads if r[1] == "fetch_ohlcv"][-1]
        self.assertEqual(what[2], {"symbol": MGC, "timeframe": "1h",
                                   "since": 1_799_000_000_000, "limit": 7, "params": {}})
        # a caller that can wait longer says how long the gateway may wait for TWS
        self.conn.exchange.fetch_ohlcv(MGC, "1h", limit=7, params={"timeout_s": 40})
        what = [r for r in self.up.reads if r[1] == "fetch_ohlcv"][-1]
        self.assertEqual(what[2]["params"], {"timeout_s": 40})

    def test_venue_reads_the_contract_as_a_perp_in_base_units(self):
        from atjte.engines.arb.venue import Venue
        # the engine puts the symbol and the client name into the options
        v = Venue("ibkr", MGC, client_path="atjte.clients.gateway.IbkrGatewayClient",
                  client_options={"gateway_port": self.gw.port, "gateway_token": TOKEN,
                                  "account": "main", "client_name": "venue_probe",
                                  "symbol": MGC, "network": "paper", "readonly": True,
                                  "attach_timeout_s": 5.0})
        v.connect()
        try:
            self.assertTrue(v.is_perp)
            self.assertEqual((v.contract_size, v.amount_step, v.amount_min, v.price_tick),
                             (10.0, 10.0, 10.0, 0.1))
            self.assertEqual(v.im_rate, 0.05)                 # 1 / leverage max
            v.read_margin()
            self.assertEqual(v.available_margin, 40000.0)
            self.assertAlmostEqual(v.entry_capacity("buy", 2650.0), 40000.0 / (2650.0 * 0.05))
            self.assertEqual(v.amount_to_precision(27.0), 20.0)   # whole contracts, in oz
        finally:
            v.disconnect()



class CommodityReferenceTest(unittest.TestCase):
    """IBKR's spot XAUUSD (CMDTY on SMART): accepted in gateway.json and
    served as one spot market, XAUUSD/USD - a price reference, not traded."""

    def test_a_cmdty_spec_is_accepted(self):
        spec = CFG.parse_contract({"symbol": "XAUUSD", "exchange": "SMART",
                                   "currency": "USD", "sec_type": "CMDTY"})
        self.assertEqual(spec.sec_type, "CMDTY")
        with self.assertRaises(CFG.ConfigError):
            CFG.parse_contract({"symbol": "GLD", "exchange": "SMART", "sec_type": "STK"})

    def test_the_market_is_spot_without_expiry(self):
        c = mock.Mock(conId=69067924, symbol="XAUUSD", currency="USD", localSymbol="XAUUSD",
                      exchange="SMART", primaryExchange="", secType="CMDTY",
                      lastTradeDateOrContractMonth="")
        cd = mock.Mock(contract=c, minTick=0.01, longName="London Gold Spot")
        spec = CFG.ContractSpec("XAUUSD", "SMART", "USD", "CMDTY")
        m = U.market_from_commodity(cd, spec)
        self.assertEqual(m["symbol"], "XAUUSD/USD")
        self.assertTrue(m["spot"])
        self.assertFalse(m["contract"])
        self.assertIsNone(m["expiry"])
        self.assertEqual(m["precision"]["price"], 0.01)


class ExecutionJournalTest(UpstreamTest):
    """TWS serves the API only today's executions (IB Gateway: since
    midnight), so the gateway keeps every execution it sees in its own
    journal: a fill from before a restart or before midnight stays in
    ``fetch_my_trades``, where a bot's start-up catch-up and ``atjte
    backfill`` read it."""

    def setUp(self):
        super().setUp()
        from atjte.gateways.ibkr.journal import ExecutionJournal
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "executions.jsonl"
        self.up._journal = ExecutionJournal(self.path)

    def _fill(self, eid, when, side="BOT", price=4200.0, account=ACCOUNT_ID, fee=1.17):
        from ib_async import CommissionReport, Execution, Fill
        ex = Execution(execId=eid, time=when, acctNumber=account, side=side, shares=1.0,
                       price=price, orderId=600)
        rep = (CommissionReport(execId=eid, commission=fee, currency="USD")
               if fee is not None else CommissionReport())
        return Fill(self.up._contracts[MGC], ex, rep, when)

    def _trades(self, **a):
        return self.up.read("main", "fetch_my_trades", {"symbol": MGC, **a})

    def test_the_start_up_backfill_keeps_what_tws_serves(self):
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        fills = [self._fill("e.1", yesterday), self._fill("e.2", yesterday, side="SLD")]

        async def req():
            return fills
        self.ib.reqExecutionsAsync = req
        asyncio.run(self.up._backfill_executions())
        self.assertEqual(len(self.up._journal), 2)
        # TWS forgets them at midnight; a restarted gateway still serves them
        from atjte.gateways.ibkr.journal import ExecutionJournal
        self.up._journal = ExecutionJournal(self.path)
        self.ib._fills = []
        self.assertEqual([t["id"] for t in self._trades()], ["e.1", "e.2"])

    def test_live_and_replayed_fills_are_kept_with_their_fee(self):
        now = datetime.now(timezone.utc)
        live = self._fill("e.3", now, fee=None)                 # the placeholder report
        self.up._on_exec(None, live)
        self.assertIsNone(self.up._journal.trades()[0]["fee"])
        rep = live.commissionReport
        rep.execId, rep.commission, rep.currency = "e.3", 1.17, "USD"
        self.up._on_commission(None, live, rep)
        self.assertEqual(self.up._journal.trades()[0]["fee"], {"cost": 1.17, "currency": "USD"})
        old = self._fill("e.4", now - timedelta(hours=3))        # a replay: kept, not pushed
        self.up._on_exec(None, old)
        self.up._on_commission(None, old, old.commissionReport)
        self.assertEqual(sorted(t["id"] for t in self.up._journal.trades()), ["e.3", "e.4"])
        self.assertEqual(sum(1 for p in self.pushed if p[0] == "fill"), 2)   # e.3 twice

    def test_history_merges_the_journal_and_the_session(self):
        now = datetime.now(timezone.utc)
        self.up._journal.record([self.up.trade_dict(self._fill("e.5", now - timedelta(days=2))),
                                 self.up.trade_dict(self._fill("e.6", now - timedelta(days=2),
                                                               account="DU0000001"))])
        self.ib._fills = [self._fill("e.7", now)]
        self.assertEqual([t["id"] for t in self._trades()], ["e.5", "e.7"])   # its account only
        since = int((now - timedelta(days=1)).timestamp() * 1000)
        self.assertEqual([t["id"] for t in self._trades(since=since)], ["e.7"])
        self.assertIn("e.7", {t["id"] for t in self.up._journal.trades()})   # read = kept

    def test_a_copy_without_fee_never_replaces_one_with(self):
        from atjte.gateways.ibkr.journal import ExecutionJournal
        now = datetime.now(timezone.utc)
        with_fee = self.up.trade_dict(self._fill("e.8", now))
        self.assertEqual(self.up._journal.record([with_fee]), 1)
        self.assertEqual(self.up._journal.record([self.up.trade_dict(self._fill("e.8", now, fee=None))]), 0)
        self.assertEqual(self.up._journal.record([with_fee]), 0)
        self.up._journal.record([{**with_fee, "price": 4201.0}])      # a corrected copy
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        j = ExecutionJournal(self.path)                               # compacted at load
        self.assertEqual(j.trades()[0]["price"], 4201.0)
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), 1)


def _gc_details(last, con_id):
    from ib_async import ContractDetails, Future
    c = Future(symbol="GC", exchange="COMEX", currency="USD", conId=con_id,
               lastTradeDateOrContractMonth=last, multiplier="100", localSymbol="GCZ6",
               tradingClass="GC")
    return ContractDetails(contract=c, minTick=0.1, longName="Gold")


class AddContractsTest(UpstreamTest):
    """A contract saved to a RUNNING gateway's gateway.json is listed from
    TWS and added to the session, and markets.json rewritten — the panel's
    New strategy dialog offers it without a gateway or panel restart."""

    def setUp(self):
        super().setUp()
        self.asked = []

        async def details(contract):
            self.asked.append(contract.symbol)
            if contract.symbol == "GC":
                return [_gc_details("20270224", 2002), _gc_details("20261229", 2001)]
            return []
        self.ib.reqContractDetailsAsync = details
        self.tmp = Path(tempfile.mkdtemp())
        self.logs = []

    def _write_config(self, contracts):
        p = self.tmp / CFG.CONFIG_NAME
        p.write_text(json.dumps({"name": "ib", "venue": "ibkr", "contracts": contracts}),
                     encoding="utf-8")
        return p.stat().st_mtime

    def test_a_new_spec_is_listed_and_a_known_one_is_not_asked_again(self):
        before = self.up._markets
        added, failed = self.up.add_contracts([CFG.ContractSpec("MGC", "COMEX"),
                                               CFG.ContractSpec("GC", "COMEX")])
        self.assertEqual(failed, {})
        self.assertEqual(added, ["GC/USD:USD-261229", "GC/USD:USD-270224"])
        self.assertEqual(self.asked, ["GC"])                        # MGC is loaded already
        self.assertIn(MGC, self.up._markets)                         # nothing removed
        self.assertIsNot(self.up._markets, before)                   # rebound, not grown
        self.assertEqual(self.up._sym_of[2001], "GC/USD:USD-261229")
        rows = {r["symbol"]: r for r in self.up.market_rows()}
        self.assertEqual(rows["GC/USD:USD-261229"]["contract_size"], 100.0)
        self.assertEqual(self.up.add_contracts([CFG.ContractSpec("GC", "COMEX")]), ([], {}))

    def test_a_spec_tws_does_not_list_fails_alone(self):
        added, failed = self.up.add_contracts([CFG.ContractSpec("ZZ", "COMEX"),
                                               CFG.ContractSpec("GC", "COMEX")])
        self.assertEqual(len(added), 2)
        self.assertIn("ZZ@COMEX", failed)
        self.assertIn("lists no FUT contract", failed["ZZ@COMEX"])

    def test_the_watch_adds_what_gateway_json_gained_and_rewrites_markets_json(self):
        from atjte.gateways.ibkr import daemon as D
        seen = self._write_config([{"symbol": "MGC", "exchange": "COMEX"}])
        self.assertEqual(D.contracts_tick(self.tmp, "paper", self.up, seen, self.logs.append),
                         seen)                                       # unchanged: nothing read
        self.assertEqual(self.asked, [])
        time.sleep(0.02)
        seen2 = self._write_config([{"symbol": "MGC", "exchange": "COMEX"},
                                    {"symbol": "GC", "exchange": "COMEX"}])
        self.assertEqual(D.contracts_tick(self.tmp, "paper", self.up, seen, self.logs.append),
                         seen2)
        listed = json.loads((self.tmp / CFG.MARKETS_NAME).read_text(encoding="utf-8"))
        self.assertEqual(sorted(m["symbol"] for m in listed["markets"]),
                         ["GC/USD:USD-261229", "GC/USD:USD-270224", MGC])
        self.assertTrue(any("listed 2 new market(s)" in m for m in self.logs))

    def test_an_unparsable_edit_adds_nothing_and_says_so(self):
        from atjte.gateways.ibkr import daemon as D
        seen = self._write_config([{"symbol": "GC", "exchange": "COMEX", "sec_type": "STK"}])
        self.assertEqual(D.contracts_tick(self.tmp, "paper", self.up, 0.0, self.logs.append),
                         seen)
        self.assertEqual(self.asked, [])
        self.assertFalse((self.tmp / CFG.MARKETS_NAME).exists())
        self.assertTrue(any("do not parse" in m for m in self.logs))


class FakeDbQuotes:
    """The Databento lease (exante.quotes.DatabentoQuotes) as the upstream
    uses it: what it subscribes, and its health."""

    def __init__(self):
        self.subscribed, self.healthy, self.started = [], True, False
        self.handler = None

    def set_handler(self, fn):
        self.handler = fn

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def describe(self):
        return "GLBX.MDP3 from the Databento gateway databento_cme (port 5670)"

    def subscribe(self, db):
        if db not in self.subscribed:
            self.subscribed.append(db)

    def ok(self, db):
        return self.healthy

    def status(self):
        return {"source": "databento", "connected": self.healthy,
                "session": {"quotes_ok": self.healthy}}

    def push(self, db, bid, ask):
        self.handler(db, {"symbol": db, "bid": bid, "ask": ask, "bidVolume": 3.0,
                          "askVolume": 4.0, "info": {"ts_event": 1}})


GC = "GC/USD:USD-261229"


class DatabentoPricingTest(unittest.TestCase):
    """``quote_source``: CME Group futures priced from a Databento gateway
    (GLBX.MDP3 top of book) — no reqMktData for them, IB's own ticks for
    them never pushed; orders and reads stay IB's."""

    def setUp(self):
        self.q = FakeDbQuotes()
        self.up = U.IbkrUpstream({"main": ACCOUNT_ID}, [CFG.ContractSpec("GC", "COMEX")],
                                 network="paper", quotes=self.q)
        self.ib = FakeIB()
        self.up.ib = self.ib
        spec = self.up._specs[0]
        self.up._install([(U.market_from_details(cd, spec), cd.contract)
                          for cd in (_gc_details("20261229", 2001),)])
        self.pushed = []
        self.up.set_handlers(on_ticker=lambda s, t: self.pushed.append((s, t)),
                             on_fill=lambda *a: None, on_order=lambda *a: None,
                             on_event=lambda *a: None)
        self.q.set_handler(self.up._on_db_ticker)

    def test_cme_symbol_from_the_market(self):
        m = self.up._markets[GC]
        self.assertEqual(U.databento_symbol(m), "GCZ6")
        self.assertEqual(U.databento_symbol(m, {GC: "GCZ26"}), "GCZ26")
        self.assertEqual(U.databento_symbol(m, {"GCZ6": "X"}), "X")      # by localSymbol
        odd = dict(m, info=dict(m["info"], localSymbol="GC   DEC 26", tradingClass="GC",
                                contractMonth="202612"))
        self.assertEqual(U.databento_symbol(odd), "GCZ6")
        self.assertEqual(U.databento_symbol(dict(MARKET, info=dict(
            MARKET["info"], exchange="COMEX"))), "MGCZ6")
        self.assertIsNone(U.databento_symbol(dict(m, info=dict(m["info"], exchange="EUREX"))))
        self.assertIsNone(U.databento_symbol(dict(m, future=False)))     # CMDTY, spot
        self.assertEqual(self.up._db_of, {GC: "GCZ6"})

    def test_subscribing_streams_databento_not_tws(self):
        self.up.subscribe_ticker(GC)
        self.assertEqual(self.q.subscribed, ["GCZ6"])
        self.assertNotIn(GC, self.up._tickers)                           # no reqMktData
        self.up._subscribe(GC)                                           # a reconnect
        self.assertNotIn(GC, self.up._tickers)
        self.assertEqual(self.up.quote_source_of(GC), "databento:GCZ6")

    def test_a_databento_quote_is_the_ticker_and_its_freshness_the_health(self):
        self.up.subscribe_ticker(GC)
        self.assertFalse(self.up.public_ok_for(GC))                      # no quote yet
        self.q.push("GCZ6", 4100.1, 4100.3)
        (sym, t), = self.pushed
        self.assertEqual((sym, t["bid"], t["ask"]), (GC, 4100.1, 4100.3))
        self.assertEqual(t["info"]["source"], "databento")
        self.assertTrue(self.up.public_ok_for(GC))
        self.assertTrue(self.up.public_ok)
        self.assertAlmostEqual(self.up._price_of(GC), 4100.2)            # the margin probe's
        self.q.healthy = False
        self.assertFalse(self.up.public_ok_for(GC))
        self.q.healthy = True
        self.up._last[GC]["timestamp"] -= int((U.DB_TICKER_STALE_S + 1) * 1000)
        self.assertFalse(self.up.public_ok_for(GC))                      # stale
        s = self.up.status()
        self.assertEqual(s["quote_source"], {GC: "databento:GCZ6"})
        self.assertEqual(s["quotes"]["source"], "databento")

    def test_a_quote_for_an_unsubscribed_contract_is_not_pushed(self):
        self.q.push("GCZ6", 1.0, 2.0)
        self.assertEqual(self.pushed, [])

    def test_ibs_own_tick_for_a_databento_symbol_is_never_pushed(self):
        from ib_async import Ticker
        self.up.subscribe_ticker(GC)
        t = Ticker(contract=self.up._contracts[GC], bid=1.0, ask=2.0)
        self.up._on_tickers([t])
        self.assertEqual(self.pushed, [])

    def test_without_a_quote_source_nothing_changes(self):
        up = U.IbkrUpstream({"main": ACCOUNT_ID}, [CFG.ContractSpec("GC", "COMEX")],
                            network="paper")
        up._install([(U.market_from_details(_gc_details("20261229", 2001), up._specs[0]),
                      _gc_details("20261229", 2001).contract)])
        self.assertEqual(up._db_of, {})
        self.assertEqual(up.quote_source_of(GC), "tws")


class QuoteSourceConfigTest(unittest.TestCase):
    def _load(self, extra: dict, env: str = ""):
        d = Path(tempfile.mkdtemp())
        (d / CFG.CONFIG_NAME).write_text(json.dumps(
            {"name": "ib_gc", "venue": "ibkr", "network": "paper",
             "contracts": [{"symbol": "GC", "exchange": "COMEX"}], **extra}), encoding="utf-8")
        (d / CFG.ENV_NAME).write_text(env, encoding="utf-8")
        return CFG.load(str(d))

    def test_parsed_with_its_token_never_shown(self):
        cfg = self._load({"quote_source": {"gateway": "databento_cme",
                                           "symbols": {GC: "GCZ6"}}},
                         "ibkr_account = DU1\ndb_gateway_token = s3cret\n")
        self.assertEqual((cfg.quote_gateway, cfg.quote_port, cfg.quote_symbols),
                         ("databento_cme", 0, {GC: "GCZ6"}))
        self.assertEqual(cfg.quote_token, "s3cret")
        st = json.dumps(cfg.status())
        self.assertIn('"token_set": true', st)
        self.assertNotIn("s3cret", st)

    def test_absent_is_tws_and_bad_shapes_are_refused(self):
        self.assertEqual(self._load({}).quote_gateway, "")
        self.assertIsNone(CFG.make_quotes(self._load({})))
        for bad in ([{"gateway": "databento_cme"}], {"gateway": "Bad Name"},
                    {"gateway": "databento_cme", "dataset": "X"},
                    {"gateway": "databento_cme", "symbols": ["GCZ6"]}):
            with self.assertRaises(CFG.ConfigError, msg=bad):
                self._load({"quote_source": bad})

    def test_the_source_must_serve_cme_globex(self):
        from atjte.gateways.databento import config as DC
        cfg = self._load({"quote_source": {"gateway": "databento_eurex"}})
        with mock.patch.object(DC, "dataset_of", return_value="XEUR.EOBI"), \
                mock.patch.object(DC, "listen_port_of", return_value=5671):
            with self.assertRaises(CFG.ConfigError):
                CFG.make_quotes(cfg)
        cfg = self._load({"quote_source": {"gateway": "databento_cme"}})
        with mock.patch.object(DC, "dataset_of", return_value="GLBX.MDP3"), \
                mock.patch.object(DC, "listen_port_of", return_value=5670):
            q = CFG.make_quotes(cfg)
        self.assertEqual((q.port, q.dataset, q.gateway), (5670, "GLBX.MDP3", "databento_cme"))


class FuturesOptionTest(unittest.TestCase):
    """``sec_type: FOP`` (2026-11-24): options on futures, only the named
    expiries within the strike window; each one a CCXT option market priced
    from Databento by CME's raw option symbol."""

    def _cd(self, strike=3700.0, right="C", con_id=900001, under=551601999,
            local="OGG7 C3700"):
        from ib_async import ContractDetails, FuturesOption
        c = FuturesOption(symbol="GC", exchange="COMEX", currency="USD", conId=con_id,
                          lastTradeDateOrContractMonth="20270126", strike=strike, right=right,
                          multiplier="100", localSymbol=local, tradingClass="OG")
        cd = ContractDetails(contract=c, minTick=0.1, longName="Gold option",
                             underConId=under)
        cd.contractMonth = "202702"
        return cd

    def test_an_fop_spec_needs_its_expiries(self):
        spec = CFG.parse_contract({"symbol": "GC", "exchange": "COMEX", "sec_type": "FOP",
                                   "trading_class": "OG", "expiries": ["20270126"],
                                   "strike_min": 3000, "strike_max": 4500})
        self.assertEqual((spec.trading_class, spec.expiries, spec.strike_min, spec.strike_max),
                         ("OG", ("20270126",), 3000.0, 4500.0))
        self.assertEqual(spec.as_dict()["expiries"], ["20270126"])
        for bad in ({}, {"expiries": []}, {"expiries": ["2027-01-26"]},
                    {"expiries": ["20270126"], "strike_min": 5000, "strike_max": 4000},
                    {"expiries": ["20270126"], "strike_min": "x"}):
            with self.assertRaises(CFG.ConfigError, msg=bad):
                CFG.parse_contract({"symbol": "GC", "exchange": "COMEX", "sec_type": "FOP",
                                    **bad})
        with self.assertRaises(CFG.ConfigError):        # option keys on a future
            CFG.parse_contract({"symbol": "GC", "exchange": "COMEX", "expiries": ["202702"]})
        self.assertEqual(CFG.parse_contract({"symbol": "GC", "exchange": "COMEX"}).as_dict(),
                         {"symbol": "GC", "exchange": "COMEX", "currency": "USD",
                          "sec_type": "FUT"})

    def test_an_option_becomes_a_ccxt_option_market(self):
        spec = CFG.ContractSpec("GC", "COMEX", sec_type="FOP", trading_class="OG",
                                expiries=("20270126",))
        m = U.market_from_option(self._cd(), spec)
        self.assertEqual(m["symbol"], "GC/USD:USD-270126-3700-C")
        self.assertTrue(m["option"] and not m["future"])
        self.assertEqual((m["type"], m["strike"], m["optionType"], m["contractSize"]),
                         ("option", 3700.0, "call", 100.0))
        p = U.market_from_option(self._cd(3712.5, "P", 900002, local="OGG7 P3712.5"), spec)
        self.assertEqual(p["symbol"], "GC/USD:USD-270126-3712.5-P")
        self.assertEqual(U.databento_symbol(m), "OGG7 C3700")
        # no CME-shaped localSymbol: class + the option's month + strike
        odd = U.market_from_option(self._cd(local="GC  FEB27 3700 C"), spec)
        self.assertEqual(U.databento_symbol(odd), "OGG7 C3700")

    def test_the_strike_window_and_the_underlying(self):
        spec = CFG.ContractSpec("GC", "COMEX", sec_type="FOP", trading_class="OG",
                                expiries=("20270126",), strike_min=3600, strike_max=3800)
        self.assertTrue(U.strike_in(3600, spec) and U.strike_in(3800, spec))
        self.assertFalse(U.strike_in(3599.9, spec) or U.strike_in(4000, spec))
        up = U.IbkrUpstream({"main": ACCOUNT_ID}, [spec], network="paper")
        fut = U.market_from_details(_details(con_id=551601999), CFG.ContractSpec("MGC", "COMEX"))
        opt = U.market_from_option(self._cd(), spec)
        up._install([(fut, mock.Mock(conId=551601999)), (opt, mock.Mock(conId=900001))])
        self.assertEqual(up._markets[opt["symbol"]]["underlying"], fut["symbol"])
        row = next(r for r in up.market_rows() if r["symbol"] == opt["symbol"])
        self.assertEqual((row["kind"], row["strike"], row["option_type"], row["underlying"]),
                         ("option", 3700.0, "call", fut["symbol"]))
        with mock.patch.object(up, "_im_rate_of") as probe:
            payload = up.markets(opt["symbol"])
        probe.assert_not_called()                       # a bought option is paid in full
        self.assertEqual(payload["markets"][opt["symbol"]]["limits"]["leverage"]["max"], None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
