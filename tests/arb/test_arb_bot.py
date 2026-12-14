"""Unit tests for the engine's failure handling, gates and position
reconcile — dual-mode, no network (the bot is built with ``__new__`` and a
stub venue, so nothing is connected and no credentials are read):

    .venv\\Scripts\\python.exe atjte\\tests\\run_all.py arb

Covers the venue-facing behaviour the engine has to get right: a venue's
edit/send statuses (``orderForEditNotFound``, ``postWouldExecute``, and a
``filled`` edit status that ccxt RETURNS rather than raises), reduce-only
exits where the venue has the flag, sizing an entry to real head-room, the
funding gate, and a tracked position reconciled against the venue's own —
which on a perpetual may legitimately be negative.

The stub venue below mirrors ``atjte.engines.arb.venue.Venue``: swap it to
``kind="spot"`` and the same engine is exercised on the spot path (no
reduce-only flag, no funding, balances instead of margin).
"""

import json
import math
import sys
import tempfile
import time
import queue
import threading
import types
import unittest
from collections import deque
from datetime import datetime
from unittest import mock
from pathlib import Path

# THIS bot binds a strategy's settings at import: a throwaway PROJECT is
# built from the library's own templates (see _fixtures) and its bollinger
# strategy folder goes first on sys.path (atjte.runtime.bind_strategy) before
# the engine is imported. Nothing here depends on which strategy is bound —
# the bot is built with __new__ and a stub venue.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _fixtures  # noqa: E402

_STRATEGY = _fixtures.make_project("bollinger_bot")
_fixtures.bind(_STRATEGY)

import atjte.engines.arb.arb_bot as pb  # noqa: E402
from atjte.engines.common.grid_model import DesiredOrder  # noqa: E402
from atjte.engines.arb.arb_bot import OrderRec, CrossExchangeEngine, _classify_order_error  # noqa: E402
from atjte.clients.base import OrderStatus  # noqa: E402
from atjte.engines.arb.venue import Venue  # noqa: E402

# the tolerances default to None (one MT5 min lot, resolved at startup,
# which these bots never run): the values a gold bot resolves them to
if pb.RECONCILE_TOLERANCE_UNITS is None:
    pb.RECONCILE_TOLERANCE_UNITS = 1.0
if pb.POSITION_RECONCILE_TOLERANCE_UNITS is None:
    pb.POSITION_RECONCILE_TOLERANCE_UNITS = 0.5


# ── stubs ─────────────────────────────────────────────────────────────────────

class StubExchange:
    """The bits of ccxt the engine touches on the order path."""
    def __init__(self, amend_error=None, amend_result=None):
        self.amend_error = amend_error       # raised by edit_order when set
        self.amend_result = amend_result or {"info": {"editStatus": {"status": "edited"}},
                                             "status": "open"}
        self.edit_calls = 0
        self.place_calls = []

    def edit_order(self, *a, **k):
        self.edit_calls += 1
        if self.amend_error is not None:
            raise self.amend_error
        return self.amend_result

    def amount_to_precision(self, symbol, amount):
        return f"{math.floor(float(amount) * 1000 + 1e-9) / 1000:.3f}"   # ccxt TRUNCATEs

    def price_to_precision(self, symbol, price):
        return f"{round(float(price) / 0.1) * 0.1:.1f}"


class StubOrder:
    def __init__(self, filled, order_id="o1", status=OrderStatus.OPEN):
        self.filled = filled
        self.order_id = order_id
        self.status = status
        self.raw = {}


class StubVenue:
    """A ``atjte.engines.arb.venue.Venue`` stand-in — the surface the engine actually
    uses. ``kind`` switches the spot/perp behaviour exactly as the real one
    does, so a test can run either path."""

    def __init__(self, exchange=None, order=None, get_order_error=None,
                 kind="swap", contract_size=1.0, available_margin=None,
                 free_base=None, free_quote=None, can_amend=True):
        self.exchange = exchange if exchange is not None else StubExchange()
        self.exchange_id = "stubex"
        self.symbol = "BASE/USD:USD" if kind == "swap" else "BASE/USD"
        self.base, self.quote = "BASE", "USD"
        self.kind = kind
        self.contract_size = contract_size
        self.base_inventory = 0.0
        self.price_tick = 0.1
        self.amount_step = 0.001
        self.amount_min = 0.001
        self.amount_max = None
        self.im_rate = 0.02 if kind == "swap" else 0.0
        self.creds_source = "test"
        self._order = order
        self._get_order_error = get_order_error
        self._can_amend = can_amend
        self.amend_replaces = False
        self.reduce_only_clamps = False      # Hyperliquid's True: a test flips it
        self.edited = []
        # live figures
        self.position_units = None
        self.entry_px = self.upnl = self.ufunding = self.liq_px = None
        self.available_margin = available_margin
        self.margin_equity = self.portfolio_value = None
        self.initial_margin = self.initial_margin_orders = None
        self.unrealized_funding = self.total_unrealized = self.pnl = None
        self.free_base, self.free_quote = free_base, free_quote
        # what the test inspects
        self.cancelled = []
        self.placed = []
        self.read_position_calls = 0
        self.read_margin_calls = 0
        # the dead man's switch (Kraken spot): every arm call's timeout
        self.supports_dead_man = kind == "spot"
        self.dead_man = []
        # the order transport (ws / fix / rest) — a stub venue routes REST, so
        # it is never "down"; a test that cares flips these
        self.order_ops = "rest"
        self.order_transport_ready = True
        self.order_transport_reason = ""
        self.supports_mass_cancel = False
        self.mass_cancels = 0

    def transport_status(self) -> dict:
        return {}

    def cancel_all(self) -> None:
        self.mass_cancels += 1

    def arm_dead_man(self, timeout_s):
        self.dead_man.append(int(timeout_s))

    # capabilities
    @property
    def is_perp(self):
        return self.kind == "swap"

    @property
    def supports_reduce_only(self):
        return self.is_perp

    @property
    def supports_funding(self):
        return self.is_perp

    @property
    def supports_margin(self):
        return self.is_perp

    @property
    def can_amend(self):
        return self._can_amend

    @property
    def has_keys(self):
        return True

    @property
    def label(self):
        return f"{self.exchange_id} {self.symbol} ({self.kind})"

    def market_line(self):
        return self.label

    # amounts
    def to_units(self, amount):
        return amount * self.contract_size

    def to_contracts(self, units):
        return units / self.contract_size if self.contract_size else units

    def amount_to_precision(self, units):
        import math
        c = self.to_contracts(units)
        return self.to_units(math.floor(c * 1000 + 1e-9) / 1000)   # ccxt TRUNCATEs

    def price_to_precision(self, price):
        return round(float(price) / self.price_tick) * self.price_tick

    # reads
    def read_position(self):
        self.read_position_calls += 1

    def read_margin(self):
        self.read_margin_calls += 1

    def entry_capacity(self, side, price, safety=1.0):
        if price <= 0:
            return None
        if self.is_perp:
            if self.available_margin is None:
                return None
            return max(self.available_margin / max(price * self.im_rate * safety, 1e-9), 0.0)
        if side == "buy":
            if self.free_quote is None:
                return None
            return max(self.free_quote / (price * max(safety, 1.0)), 0.0)
        return None if self.free_base is None else max(self.free_base, 0.0)

    # the real Venue's bookkeeping, run on this stub's figures
    note_entry_placed = Venue.note_entry_placed
    note_entry_released = Venue.note_entry_released
    note_spot_fill = Venue.note_spot_fill
    maker_fee = taker_fee = 0.0

    # orders
    def place_limit(self, side, units, price, post_only=True, reduce_only=False):
        params = {"postOnly": True} if post_only else {}
        if reduce_only and self.supports_reduce_only:
            params["reduceOnly"] = True
        self.placed.append({"side": side, "amount": self.to_contracts(units),
                            "units": units, "price": price, "params": params})
        return StubOrder(0.0, order_id=f"o{len(self.placed)}")

    def edit_limit(self, order_id, side, price, units=None):
        self.edited.append({"order_id": order_id, "side": side,
                            "price": price, "units": units})
        return self.exchange.edit_order(order_id, self.symbol, "limit", side,
                                        None, price)

    def open_orders(self):
        return []

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        return True

    #: what cancel_final answers: None = the cancel did not settle it
    cancel_final_result = None

    def cancel_final(self, order_id):
        self.cancel(order_id)
        return self.cancel_final_result

    def get_order(self, order_id):
        if self._get_order_error is not None:
            raise self._get_order_error
        return self._order

    #: an order read's ``filled`` is the venue's own count (Venue's default);
    #: a test of a derived one (Hyperliquid) sets it False and fills
    #: ``trade_units`` / ``trade_error``
    rest_filled_trade_backed = True
    trade_units = 0.0
    trade_error = None
    trade_reads = 0

    def order_trade_units(self, order_ids, since_s=0.0):
        self.trade_reads += 1
        if self.trade_error is not None:
            raise self.trade_error
        return self.trade_units


#: the old name, kept so the existing tests read unchanged
StubKraken = StubVenue


def gateway_reads(bot):
    """Stub the venue position read as the GATEWAY answering
    ``venue_pos_units`` now: the reconciler hedges to a fresh read only."""
    def read(settle=True):
        bot._venue_read_units, bot._venue_read_t = bot.venue_pos_units, time.time()
    bot._read_venue_position = read


def make_bot(logs=None):
    """An CrossExchangeEngine with only the attributes the tested methods need — no
    __init__ (no clients, no feed, no credentials)."""
    bot = CrossExchangeEngine.__new__(CrossExchangeEngine)
    bot.orders = {}
    bot.intents = {}
    bot._retired = {}
    bot._settling = {}
    bot._last_msgs = {}
    bot.counters = {"quotes_amended": 0, "quotes_cancelled": 0, "quotes_placed": 0,
                    "fills_booked_units": 0.0, "pos_resyncs": 0}
    bot.pos_units = 0.0
    bot.venue_pos_units = None
    bot._hedge_dirty = False
    bot.hedger = None                       # HEDGE_MODE = 'parity' unless a test builds one
    bot.hedge_refusal = None
    bot.volume_max = 0.0
    # the pre-place check: MT5 healthy as of now, no volume limit unless a
    # test sets one
    bot.mt5_ok, bot._mt5_health_t = True, 1e12
    bot.volume_limit, bot.mt5_netting = 0.0, False
    bot.mt5_foreign, bot._mt5_foreign_t, bot._mt5_foreign_err = None, 0.0, None
    bot._hedge_results = queue.Queue()
    bot._mt5_settle_until = 0.0
    bot._mt5_settle_prev = 0.0
    bot._bal_dirty = False
    bot._venue_margin_t = 0.0
    bot._margin_want = False
    bot._margin_read_error = None
    bot._entry_pause_until = 0.0
    bot.venue_available_margin = None
    bot.phase_errors = {}
    bot.last_error = None
    bot.position_diverged = False
    bot.pos_target_units = None
    bot.pos_divergence_units = None
    bot.position_reconcile_last = None
    bot._pos_reconcile_at = 0.0
    bot.close_only_reasons = []
    bot._margin_reasons = []
    # risk controls (atjte.engines.common.risk): the day's book, both legs' ledgers
    # and the de-risk latch — all off/empty unless a test arms them
    bot.day = pb.DayBook()
    bot.venue_ledger = pb.Ledger()
    bot.mt5_ledger = pb.Ledger()
    bot.risk_reasons = []
    bot.risk_pnl_usd = None
    bot.risk_unrealized_usd = None
    bot.derisk_active = False
    bot.derisk_reasons = []
    bot.derisk_since = None
    bot.liq_distance_pct = None
    # trading blackouts (blackout.py): none in force unless a test
    # arms one, and no session reopen seen yet
    bot.blackout = None
    bot.blackout_next = None
    bot._session_was_open = None
    bot._session_reopen_t = None
    bot._funding_next_ms = None
    bot._ufunding_last = None
    bot.next_funding_ms = None
    bot.mark_px = None
    bot.venue_liq_px = None
    bot.venue_ufunding = None
    bot.venue_entry_px = bot.venue_upnl = None
    bot.xau_mid = bot.xau_bid = bot.xau_ask = None
    bot.venue_available_margin = None
    bot.mt5_margin_level = None
    bot.mt5_free_margin = None
    bot.funding_rate = None
    bot.spread_now = None
    bot.ratio_implied = bot.ratio_reason = bot.ratio_mismatch = None   # ratio guard: clear
    bot.basis_avg_bid = bot.basis_avg_ask = None
    bot._basis_armed = {}
    bot._basis_lock = threading.Lock()
    bot._basis_loop_t = 0.0
    bot._basis_filler_stop = threading.Event()
    bot.venue_ticker = types.SimpleNamespace(mid=4450.0, bid=4449.9, ask=4450.1)
    # the market facts the engine reads through self.venue (tick, min
    # size, IM rate, market kind); a test may swap in its own
    bot.venue = StubVenue()
    bot._dead_man_t = 0.0
    bot.dead_man_armed_until = None
    bot._persist_position = lambda: None      # no file writes in tests
    bot._mark_fill = lambda *a, **k: None      # no MT5 tick in tests
    if logs is not None:
        # capture every _log line these methods emit
        pb._log = lambda msg, _acc=logs: _acc.append(msg)
    return bot


def resting(key="boll-exit", amount=1.0, booked=0.0, side="sell", purpose="exit"):
    return OrderRec(key=key, side=side, purpose=purpose, level_index=1, level=0.5,
                    order_id="o1", price=4450.0, amount=amount, booked=booked)



class AmendSizeTest(unittest.TestCase):
    """A venue whose amend REPLACES the order is sent what is still UNFILLED.

    Hyperliquid's modify re-issues the order, so the original size rests a
    whole new order beside the part that already filled. Reported by a client
    on atjte 0.2.22: 69.46 placed, 0.53 + 0.12 filled, amended at 69.46 ->
    70.11 actually bought while booking stayed capped at 69.46. The size was
    added on 2026-09-13 (6c6c089); before that no size was sent at all.
    """

    def _bot(self, replaces):
        bot = make_bot([])
        v = StubVenue(StubExchange())
        v.amend_replaces = replaces
        bot.venue = v
        return bot, v

    def test_a_replacing_venue_is_sent_only_what_is_unfilled(self):
        bot, v = self._bot(True)
        rec = resting(amount=69.46, booked=0.65)
        rec.ws_cum = 0.65
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.assertAlmostEqual(v.edited[-1]["units"], 68.81)

    def test_an_in_place_venue_still_gets_the_order_size(self):
        bot, v = self._bot(False)
        rec = resting(amount=69.46, booked=0.65)
        rec.ws_cum = 0.65
        bot.orders[rec.key] = rec
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.assertAlmostEqual(v.edited[-1]["units"], 69.46)

    def test_a_fill_that_arrived_but_is_not_booked_yet_still_counts(self):
        """The window an amend lands in: ws_cum runs ahead of booked, and
        remaining (booked-only) would re-rest the fill still in flight."""
        bot, v = self._bot(True)
        rec = resting(amount=69.46, booked=0.0)
        rec.ws_cum = 0.65
        bot.orders[rec.key] = rec
        self.assertAlmostEqual(rec.remaining, 69.46)      # stale by the fill
        self.assertAlmostEqual(rec.unfilled, 68.81)       # what we send
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.assertAlmostEqual(v.edited[-1]["units"], 68.81)

    def test_nothing_unfilled_settles_instead_of_sending_a_zero_amend(self):
        bot, v = self._bot(True)
        rec = resting(amount=1.0, booked=1.0)
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "settled")
        self.assertEqual(v.edited, [])

    def test_the_whole_amend_chain_can_still_only_fill_the_order_size(self):
        """The invariant the cap relies on: filled + what rests == amount."""
        bot, v = self._bot(True)
        rec = resting(amount=69.46, booked=0.0)
        bot.orders[rec.key] = rec
        rec.ws_cum = 0.53
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        rec.ws_cum = 0.65
        bot._amend(rec, {"price": 4461.0, "level": 1.6})
        self.assertAlmostEqual(rec.ws_cum + v.edited[-1]["units"], rec.amount)


class OverfillNoticeTest(unittest.TestCase):
    """A venue reporting more filled than the order was placed for is capped,
    but no longer silently: the cap is what hid this for two months."""

    def test_an_overfill_is_counted_and_still_capped(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        rec = resting(amount=1.0)
        rec.rest_cum = 1.25
        bot.orders[rec.key] = rec
        bot._book(rec, source="poll")
        self.assertAlmostEqual(bot.counters.get("overfilled_units"), 0.25)
        self.assertAlmostEqual(rec.booked, 1.0)

    def test_an_order_filled_to_its_size_is_not_an_overfill(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        rec = resting(amount=1.0)
        rec.rest_cum = 1.0
        bot.orders[rec.key] = rec
        bot._book(rec, source="poll")
        self.assertIsNone(bot.counters.get("overfilled_units"))


class ClassifyTest(unittest.TestCase):
    def test_gone(self):
        for msg in ("the venue: editOrder failed due to orderForEditNotFound",
                    "the venue: cancelOrder failed due to notFound",
                    "the venue: editOrder failed due to filled",
                    "OrderNotFound: whatever",
                    # Hyperliquid, verbatim from a live log (2026-09-25)
                    'hyperliquid {"status":"ok","response":{"type":"order","data":'
                    '{"statuses":[{"error":"Cannot modify canceled or filled order"}]}}}',
                    'hyperliquid {"status":"ok","response":{"type":"cancel","data":'
                    '{"statuses":[{"error":"Order was never placed, already canceled, '
                    'or filled. asset=110025"}]}}}'):
            self.assertEqual(_classify_order_error(Exception(msg)), "gone", msg)
        self.assertEqual(_classify_order_error(type("OrderNotFound", (Exception,), {})()),
                         "gone")

    def test_post_only(self):
        self.assertEqual(_classify_order_error(
            Exception("the venue: editOrder failed due to postWouldExecute")), "post_only")
        # Kraken derivatives FIX, through the gateway client (captured on
        # production 2026-09-22): a 35=j with an underscored spelling
        self.assertEqual(_classify_order_error(Exception(
            "the venue: ClOrdID a2ce8a40-c402-4cad-a352-c1cba27e5687 : "
            "EGeneral:Other:POST_WOULD_EXECUTE")), "post_only")

    def test_other_is_not_gone(self):
        for msg in ("the venue: editOrder failed due to invalidPrice",
                    "the venue: createOrder failed due to insufficientAvailableFunds",
                    "nonceBelowThreshold", "apiLimitExceeded", "wouldNotReducePosition"):
            self.assertEqual(_classify_order_error(Exception(msg)), "other", msg)


class OrderLogTest(unittest.TestCase):
    """report/orders.jsonl: every place, amend, cancel, fill and hedge with
    its outcome and latency (ms); a refusal repeating every pass once."""

    def setUp(self):
        self._orig = (pb.LIVE_TRADING, pb.HEDGE_RATIO)
        pb.LIVE_TRADING, pb.HEDGE_RATIO = True, 1.0

    def tearDown(self):
        pb.LIVE_TRADING, pb.HEDGE_RATIO = self._orig

    def _bot(self, venue):
        bot = make_bot([])
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4450.0, 4450.2, 4450.1
        bot.venue_ticker = types.SimpleNamespace(mid=4450.0, bid=4449.9, ask=4450.1)
        bot.venue = venue
        rows = []
        bot.reporter = types.SimpleNamespace(record_order=rows.append,
                                             record_fill=lambda r: True)
        return bot, rows

    def test_place_amend_fill_and_cancel_each_leave_a_row_with_ms(self):
        bot, rows = self._bot(StubVenue(StubExchange()))
        t = {"side": "sell", "purpose": "exit", "level_index": 1, "level": 0.5,
             "price": 4450.0, "amount": 1.0}
        bot._place("x-exit", t)
        rec = bot.orders["x-exit"]
        placed = rec.price                       # re-priced at the send (_fresh_target)
        bot._amend(rec, {"price": 4450.3, "level": 0.6})
        bot._settle("x-exit", cancel_first=True, reason="signal off")
        evs = [r["ev"] for r in rows]
        self.assertEqual(evs[:3], ["place", "amend", "cancel"])
        place, amend, cancel = rows[:3]
        self.assertEqual((place["key"], place["result"], place["price"]),
                         ("x-exit", "ok", placed))
        self.assertTrue(place["order_id"])
        self.assertEqual((amend["from_price"], amend["price"], amend["result"]),
                         (placed, 4450.3, "ok"))
        self.assertEqual((cancel["result"], cancel["reason"]), ("ok", "signal off"))
        for r in rows[:3]:
            self.assertIsInstance(r["ms"], float)
            self.assertTrue(r["live"])

    def test_a_repeated_refusal_is_one_row_until_its_text_changes(self):
        class Paused(StubVenue):
            msg = "orders paused until 11:42:07 UTC"

            def place_limit(self, *a, **k):
                raise Exception(self.msg)
        venue = Paused(StubExchange())
        bot, rows = self._bot(venue)
        t = {"side": "buy", "purpose": "entry", "level_index": 1, "level": -0.5,
             "price": 4449.0, "amount": 1.0}
        for _ in range(5):
            bot._place("e", t)                           # every pass of the pause
        self.assertEqual([(r["ev"], r["result"]) for r in rows], [("place", "paused")])
        venue.msg = "orders paused until 11:42:19 UTC"   # a new pause: a new row
        bot._place("e", t)
        self.assertEqual(len(rows), 2)

    def test_a_booked_fill_is_a_row_marked_inferred_without_a_trade(self):
        bot, rows = self._bot(StubVenue(StubExchange(), order=StubOrder(filled=1.0)))
        rec = resting(amount=1.0, booked=0.0)
        bot.orders[rec.key] = rec
        rec.rest_cum = 1.0
        bot._book(rec, source="poll")
        fill = [r for r in rows if r["ev"] == "fill"][0]
        self.assertEqual((fill["key"], fill["source"], fill["inferred"]),
                         (rec.key, "poll", True))
        self.assertAlmostEqual(fill["amount"], 1.0)

    def test_an_event_hedge_reports_its_hops_in_ms(self):
        from atjte.engines.arb import hedger as H
        from datetime import timezone as tz
        tr = types.SimpleNamespace(timestamp=datetime(2026, 11, 9, 11, 12, 13, 362000,
                                                      tzinfo=tz.utc),
                                   trade_id="t1", raw={"gw_rx_ms": 1794222734646.0})
        order = types.SimpleNamespace(raw={"gw_ms": {"in": 1794222734648.0,
                                                     "out": 1794222734657.0},
                                           "price": 4101.21}, order_id="1363381703")
        h = H.timing_hops(tr, 1794222734.646, 1794222734.646, 1794222734.658, order)
        self.assertEqual(h["fill_ts"], 1794222733.362)
        self.assertAlmostEqual(h["venue_to_gateway_ms"], 1284.0, places=0)
        self.assertAlmostEqual(h["terminal_broker_ms"], 9.0, places=0)
        self.assertAlmostEqual(h["total_ms"], 12.0, places=0)
        self.assertEqual(H._order_price(order), 4101.21)
        self.assertIn("venue gateway +1284 ms", H.timing_line(tr, 1794222734.646,
                                                               1794222734.646,
                                                               1794222734.658, order))


class AmendTest(unittest.TestCase):
    def test_gone_order_settles_and_books_once_no_retry(self):
        logs = []
        bot = make_bot(logs)
        ex = StubExchange(amend_error=Exception(
            "the venue: editOrder failed due to orderForEditNotFound"))
        bot.venue = StubVenue(ex, order=StubOrder(filled=1.0))   # fully filled on venue
        rec = resting(amount=1.0, booked=0.0)
        bot.orders[rec.key] = rec
        outcome = bot._amend(rec, {"price": 4430.8, "level": -1.0})
        self.assertEqual(outcome, "settled")
        self.assertNotIn(rec.key, bot.orders)       # record dropped -> no more amends
        self.assertEqual(ex.edit_calls, 1)
        self.assertAlmostEqual(bot.pos_units, -1.0)    # a sell of 1 units booked exactly once
        self.assertAlmostEqual(bot.counters["fills_booked_units"], 1.0)

    def test_filled_edit_status_is_returned_not_raised_and_still_settles(self):
        # some venues report "filled" as an edit STATUS; ccxt returns it
        bot = make_bot([])
        ex = StubExchange(amend_result={"info": {"editStatus": {"status": "filled"}},
                                        "status": "closed"})
        bot.venue = StubVenue(ex, order=StubOrder(filled=1.0))
        rec = resting()
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4451.0, "level": 0.6}), "settled")
        self.assertNotIn(rec.key, bot.orders)
        self.assertAlmostEqual(bot.pos_units, -1.0)
        self.assertEqual(bot.counters["quotes_amended"], 0)

    def test_post_only_keeps_resting_and_retries(self):
        bot = make_bot([])
        ex = StubExchange(amend_error=Exception(
            "the venue: editOrder failed due to postWouldExecute"))
        bot.venue = StubVenue(ex)
        rec = resting()
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4451.0, "level": 0.6}), "resting")
        self.assertIn(rec.key, bot.orders)          # still tracked -> retried next pass
        self.assertEqual(rec.price, 4450.0)         # untouched

    def test_repeated_failure_logs_once_per_error_class(self):
        logs = []
        bot = make_bot(logs)
        ex = StubExchange(amend_error=Exception(
            "the venue: editOrder failed due to postWouldExecute"))
        bot.venue = StubVenue(ex)
        rec = resting()
        bot.orders[rec.key] = rec
        for price in (4451.0, 4451.5, 4452.0):      # price changes every pass
            bot._amend(rec, {"price": price, "level": 0.6})
        self.assertEqual(len([m for m in logs if "failed (post_only)" in m]), 1)

    def test_gone_settle_read_fails_stays_resting(self):
        bot = make_bot([])
        ex = StubExchange(amend_error=Exception(
            "the venue: editOrder failed due to orderForEditNotFound"))
        bot.venue = StubVenue(ex, get_order_error=Exception("apiLimitExceeded"))
        rec = resting()
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4430.0, "level": -1.0}), "resting")
        self.assertIn(rec.key, bot.orders)          # never assumed unfilled / lost

    def test_requote_min_move_zero_means_every_tick_never_the_same_price(self):
        """REQUOTE_MIN_MOVE = 0 follows every reference change — but a quote
        whose target is unchanged (difference exactly 0) must not be
        re-sent on every pass, so the threshold is half a price tick."""
        bot = make_bot()
        bot.venue = StubVenue()                 # price_tick 0.1
        with mock.patch.object(pb, "REQUOTE_MIN_MOVE", 0):
            m = bot._requote_min_move()
            self.assertAlmostEqual(m, 0.05)
            self.assertTrue(abs(4300.0 - 4300.0) < m)                # unchanged: left alone
            self.assertFalse(abs(4300.1 - 4300.0) < m)               # one tick: re-priced
        with mock.patch.object(pb, "REQUOTE_MIN_MOVE", 0.25):
            self.assertEqual(bot._requote_min_move(), 0.25)
        with mock.patch.object(pb, "REQUOTE_MIN_MOVE", None):        # unset = every tick too
            self.assertAlmostEqual(bot._requote_min_move(), 0.05)

    def test_successful_amend_updates_price_and_level(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        rec = resting()
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.assertEqual(rec.price, 4460.0)
        self.assertEqual(rec.level, 1.5)
        self.assertEqual(bot.counters["quotes_amended"], 1)

    def test_an_amend_that_reissues_the_order_adopts_the_new_id(self):
        """Hyperliquid's modify REPLACES the order (measured 2026-09-25): the
        old oid answers "never placed, already canceled, or filled" and the
        amended order rests under a new one. Keeping the old id left the
        live order untracked until the stray sweep found it."""
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(amend_result={"id": "o2", "status": "open"}))
        rec = resting()
        bot.orders[rec.key] = rec
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.assertEqual(rec.order_id, "o2")
        # a fill on the old id, racing the amend, is still this order's
        self.assertIs(bot._rec_by_order_id("o1"), rec)
        self.assertIs(bot._rec_by_order_id("o2"), rec)

    def test_an_amend_that_keeps_the_id_changes_nothing(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(amend_result={"id": "o1", "status": "open"}))
        rec = resting()
        bot.orders[rec.key] = rec
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.assertEqual((rec.order_id, rec.prior_ids), ("o1", set()))


class GatedExchange(StubExchange):
    """An edit_order that waits until the test answers it: each call parks on
    its own gate, in order, so replies can be released in any order."""
    def __init__(self):
        super().__init__()
        self.gates = []                 # [(event, answer dict)]
        self._lock = threading.Lock()

    def edit_order(self, *a, **k):
        ev, ans = threading.Event(), {"price": a[5] if len(a) > 5 else None}
        with self._lock:
            self.edit_calls += 1
            self.gates.append((ev, ans))
        ev.wait(5)
        if "error" in ans:
            raise ans["error"]
        return ans.get("result", self.amend_result)

    def wait_calls(self, n):
        t = time.time() + 5
        while self.edit_calls < n and time.time() < t:
            time.sleep(0.005)
        return self.edit_calls

    def answer(self, i, **ans):
        ev, slot = self.gates[i]
        slot.update(ans)
        ev.set()

    def answer_price(self, price, **ans):
        self.answer(next(i for i, (_, a) in enumerate(self.gates) if a["price"] == price),
                    **ans)


def _drain_replies(bot, n):
    """Apply ``n`` amend replies (they arrive on worker threads)."""
    t = time.time() + 5
    while bot._amend_replies.qsize() < n and time.time() < t:
        time.sleep(0.005)
    bot._drain_amends()


class OkxGoneTest(unittest.TestCase):
    """OKX's 51503 (an amend / cancel of a filled or cancelled order) comes
    through ccxt as a bare ExchangeError: it is 'gone', not retried."""

    def test_51503_is_gone(self):
        from atjte.engines.arb.arb_bot import _classify_order_error
        e = Exception('okx {"id":"1796039784961486","op":"amend-order","code":"1",'
                      '"msg":"","data":[{"ordId":"4145226779267428353","clOrdId":"",'
                      '"sCode":"51503","sMsg":"Your order has already been filled or '
                      'canceled.","reqId":"","subCode":"","ts":"1796039785183"}]}')
        self.assertEqual(_classify_order_error(e), "gone")

    def test_another_okx_code_is_not(self):
        from atjte.engines.arb.arb_bot import _classify_order_error
        e = Exception('okx {"code":"1","data":[{"sCode":"51000","sMsg":"Parameter '
                      'error"}]}')
        self.assertEqual(_classify_order_error(e), "other")


class NonBlockingAmendTest(unittest.TestCase):
    """AMEND_NONBLOCKING (2026-11-30, OKX: 345 ms per amend, nothing sent
    meanwhile): the amend goes out on a worker and the loop carries on; the
    venue's reply moves the confirmed price when it comes back."""

    def setUp(self):
        self._orig = (pb.AMEND_NONBLOCKING, pb.AMEND_MAX_INFLIGHT)
        pb.AMEND_NONBLOCKING, pb.AMEND_MAX_INFLIGHT = True, 2

    def tearDown(self):
        pb.AMEND_NONBLOCKING, pb.AMEND_MAX_INFLIGHT = self._orig

    def _bot(self, venue_kw=None):
        bot = make_bot([])
        bot._offset_note = lambda t: ""
        self.ex = GatedExchange()
        bot.venue = StubVenue(self.ex, **(venue_kw or {}))
        rec = resting()
        bot.orders[rec.key] = rec
        return bot, rec

    def test_the_amend_returns_at_once_and_the_reply_confirms_the_price(self):
        bot, rec = self._bot()
        t0 = time.perf_counter()
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.assertLess(time.perf_counter() - t0, 0.5)        # not waiting on the venue
        self.assertEqual(self.ex.wait_calls(1), 1)
        self.assertEqual(rec.price, 4450.0)                   # not confirmed yet
        self.assertEqual(rec.quoted_price, 4460.0)            # ...but on its way
        self.ex.answer(0)
        _drain_replies(bot, 1)
        self.assertEqual((rec.price, rec.level, rec.amends), (4460.0, 1.5, []))
        self.assertEqual(bot.counters["quotes_amended"], 1)

    def test_replies_that_cross_keep_the_newest_confirmed_price(self):
        bot, rec = self._bot()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        bot._amend(rec, {"price": 4470.0, "level": 2.5})
        self.ex.wait_calls(2)
        self.assertEqual(rec.quoted_price, 4470.0)
        # the worker threads may reach the venue in either order: each reply
        # is released by the price it carries
        self.ex.answer_price(4470.0)                      # the newer one first
        _drain_replies(bot, 1)
        self.assertEqual(rec.price, 4470.0)
        self.ex.answer_price(4460.0)                      # the older one, late
        _drain_replies(bot, 1)
        self.assertEqual(rec.price, 4470.0)                   # not rolled back
        self.assertEqual(rec.amends, [])

    def test_a_refusal_leaves_the_confirmed_price(self):
        bot, rec = self._bot()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        self.ex.answer(0, error=Exception("the venue: editOrder failed due to postWouldExecute"))
        _drain_replies(bot, 1)
        self.assertEqual((rec.price, rec.quoted_price, rec.amends), (4450.0, 4450.0, []))
        self.assertIn(rec.key, bot.orders)

    def test_gone_settles_and_books_the_fill_once(self):
        bot, rec = self._bot({"order": StubOrder(filled=1.0)})
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        bot._amend(rec, {"price": 4470.0, "level": 2.5})
        self.ex.wait_calls(2)
        gone = Exception("okx 51503 Your order has already been filled or canceled. "
                         "orderNotFound")
        self.ex.answer(0, error=gone)
        _drain_replies(bot, 1)
        self.assertNotIn(rec.key, bot.orders)
        self.assertAlmostEqual(bot.pos_units, -1.0)
        self.ex.answer(1, error=gone)                         # the second: a settled order's
        _drain_replies(bot, 1)
        self.assertAlmostEqual(bot.pos_units, -1.0)           # booked once

    def test_a_gone_reply_for_a_live_order_cancels_it(self):
        # a misleading "gone" (the venue refusing a second pending amend)
        # must not leave the live order resting untracked
        bot, rec = self._bot({"order": StubOrder(filled=0.0)})
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        self.ex.answer(0, error=Exception("okx 51503 Your order has already been "
                                          "filled or canceled. orderNotFound"))
        _drain_replies(bot, 1)
        self.assertIn(rec.order_id, bot.venue.cancelled)
        self.assertNotIn(rec.key, bot.orders)

    def test_a_reply_for_a_replaced_order_is_dropped(self):
        bot, rec = self._bot()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        new = resting()
        new.order_id = "o9"
        bot.orders[rec.key] = new                             # settled and re-placed meanwhile
        self.ex.answer(0)
        _drain_replies(bot, 1)
        self.assertEqual(new.price, 4450.0)                   # the new order is untouched

    # ── a venue whose amend REPLACES the order (Hyperliquid) ─────────────────
    def _replacing(self, booked=0.0, ws_cum=0.0):
        bot, rec = self._bot()
        bot.venue.amend_replaces = True
        rec.booked, rec.ws_cum = booked, ws_cum
        bot.fill_q = queue.Queue()
        bot._wake = threading.Event()
        bot.counters["fill_events"] = 0
        bot._report_fill = lambda *a, **k: None
        bot._hedge = lambda: None
        bot.dump_state = lambda: None
        return bot, rec

    @staticmethod
    def _fill(order_id, tid, amount):
        return types.SimpleNamespace(symbol=None, order_id=order_id, trade_id=tid,
                                     amount=amount, price=4460.0, timestamp=None,
                                     side=types.SimpleNamespace(value="sell"),
                                     fee=None, fee_currency=None, realized_pnl=None,
                                     taker_or_maker="maker")

    def test_a_replacing_amend_is_sent_for_the_unfilled_part_and_takes_the_new_id(self):
        bot, rec = self._replacing(booked=0.25, ws_cum=0.4)
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.ex.wait_calls(1)
        self.assertAlmostEqual(bot.venue.edited[0]["units"], 0.6)   # 1.0 less 0.4 arrived
        self.assertEqual(bot._amend_max_inflight(), 1)
        self.ex.answer(0, result={"id": "o2", "status": "open", "info": {}})
        _drain_replies(bot, 1)
        self.assertEqual((rec.order_id, rec.price), ("o2", 4460.0))
        self.assertIn("o1", rec.prior_ids)

    def test_a_second_amend_of_a_replaced_order_is_never_sent(self):
        bot, rec = self._replacing()
        self.assertEqual(bot._amend(rec, {"price": 4460.0, "level": 1.5}), "amended")
        self.assertEqual(bot._amend(rec, {"price": 4470.0, "level": 2.5}), "resting")
        self.ex.wait_calls(1)
        time.sleep(0.05)
        self.assertEqual(self.ex.edit_calls, 1)                     # only the first went out
        self.assertEqual(rec.quoted_price, 4460.0)
        self.ex.answer(0, result={"id": "o2", "status": "open", "info": {}})
        _drain_replies(bot, 1)
        self.assertEqual(bot._amend(rec, {"price": 4470.0, "level": 2.5}), "amended")
        self.ex.wait_calls(2)
        self.assertEqual(bot.venue.edited[-1]["order_id"], "o2")    # the NEW id
        self.ex.answer(1, result={"id": "o3", "status": "open", "info": {}})
        _drain_replies(bot, 1)

    def test_a_fill_under_the_new_id_waits_for_the_reply_then_books_to_the_order(self):
        bot, rec = self._replacing()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        bot._process_fill_events(self._fill("o2", "t1", 0.3))   # before the reply
        self.assertAlmostEqual(bot.pos_units, 0.0)                  # held, not untracked
        self.assertEqual(bot.counters.get("fills_untracked", 0), 0)
        self.ex.answer(0, result={"id": "o2", "status": "open", "info": {}})
        _drain_replies(bot, 1)                                       # names o2, lets it go
        bot._process_fill_events(bot.fill_q.get_nowait())
        self.assertAlmostEqual(bot.pos_units, -0.3)                 # booked to the order
        self.assertAlmostEqual(rec.booked, 0.3)

    def test_a_replacement_of_an_order_settled_meanwhile_is_cancelled(self):
        bot, rec = self._replacing()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        del bot.orders[rec.key]                                     # settled while in flight
        self.ex.answer(0, result={"id": "o2", "status": "open", "info": {}})
        _drain_replies(bot, 1)
        self.assertIn("o2", bot.venue.cancelled)                    # not left on the book

    def test_an_in_place_late_reply_cancels_nothing(self):
        bot, rec = self._bot()
        bot._amend(rec, {"price": 4460.0, "level": 1.5})
        self.ex.wait_calls(1)
        del bot.orders[rec.key]
        self.ex.answer(0)                                           # same id: nothing new rests
        _drain_replies(bot, 1)
        self.assertEqual(bot.venue.cancelled, [])

    def test_off_by_default(self):
        from atjte.engines.arb import base_settings
        self.assertIs(base_settings.AMEND_NONBLOCKING, False)


class NonBlockingSyncTest(unittest.TestCase):
    """The quote sync with amends in flight: a target already on its way is
    not re-sent, and no more than AMEND_MAX_INFLIGHT wait at once."""

    NAMES = ("AMEND_NONBLOCKING", "AMEND_MAX_INFLIGHT", "ALLOW_TAKER_ENTRY",
             "LIVE_TRADING", "HEDGE_RATIO", "REQUOTE_MIN_MOVE")

    def setUp(self):
        self._orig = {n: getattr(pb, n) for n in self.NAMES}
        for n, v in zip(self.NAMES, (True, 2, False, True, 1.0, 0.0)):
            setattr(pb, n, v)

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(pb, n, v)

    def _bot(self):
        bot = make_bot([])
        bot._offset_note = lambda t: ""
        bot._ops_tokens, bot._ops_refill_t = 100.0, time.time()
        bot._clip_units = lambda: 1.0
        bot._placeable_amount = lambda key, t: t["amount"]
        bot._fresh_target = lambda key, t: t
        self.price = 4460.0
        bot._maker_price = lambda side, level: self.price
        bot._desired_orders = lambda: [DesiredOrder(key="e", side="sell", purpose="entry",
                                                    level_index=1, level=1.0, size=1.0)]
        self.ex = GatedExchange()
        bot.venue = StubVenue(self.ex)
        bot.orders["e"] = OrderRec(key="e", side="sell", purpose="entry", level_index=1,
                                   level=1.0, order_id="o1", price=4450.0, amount=1.0)
        return bot

    def _release_all(self):
        for i in range(len(self.ex.gates)):
            self.ex.answer(i)

    def test_a_target_already_in_flight_is_not_sent_again(self):
        bot = self._bot()
        bot._sync_quotes()
        bot._sync_quotes()
        self.assertEqual(self.ex.wait_calls(1), 1)
        time.sleep(0.05)
        self.assertEqual(self.ex.edit_calls, 1)
        self._release_all()

    def test_at_most_max_inflight_wait_at_once(self):
        bot = self._bot()
        for px in (4460.0, 4461.0, 4462.0, 4463.0):
            self.price = px
            bot._sync_quotes()
        self.ex.wait_calls(2)
        time.sleep(0.05)
        self.assertEqual(self.ex.edit_calls, 2)
        self.ex.answer_price(4460.0)
        _drain_replies(bot, 1)
        bot._sync_quotes()                                    # a slot is free: the latest goes
        self.assertEqual(self.ex.wait_calls(3), 3)
        self.assertEqual(bot.orders["e"].quoted_price, 4463.0)
        self._release_all()

    def test_a_replacing_venue_keeps_one_amend_in_flight(self):
        bot = self._bot()
        bot.venue.amend_replaces = True
        for px in (4460.0, 4461.0, 4462.0):
            self.price = px
            bot._sync_quotes()
        self.ex.wait_calls(1)
        time.sleep(0.05)
        self.assertEqual(self.ex.edit_calls, 1)      # the next waits for the new id
        self._release_all()


class SettleAfterAFailedCancelTest(unittest.TestCase):
    """A cancel that does not take must never leave the order loose.

    This is how a single broken cancel turned into a loss on the Kraken spot
    bot: the cancel was refused every time, ``_settle`` booked and dropped
    the record anyway, and the order kept its place on the book UNTRACKED —
    so the next quote was placed beside it rather than instead of it. Every
    requote added one more, up to 20 live orders and $21.9k resting against
    a design of one buy and one sell, until the locked inventory made the
    real exits fail for insufficient funds."""

    class RefusingVenue(StubVenue):
        def cancel(self, order_id):
            self.cancelled.append(order_id)
            raise Exception("cancelOrderWs() does not support cancelling orders "
                            "for a specific symbol.")

    def test_an_order_still_on_the_book_keeps_its_record(self):
        logs = []
        bot = make_bot(logs)
        bot.venue = self.RefusingVenue(StubExchange(),
                                       order=StubOrder(filled=0.0,
                                                       status=OrderStatus.OPEN))
        rec = resting(amount=1.0, booked=0.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote")
        self.assertIn(rec.key, bot.orders)            # STILL tracked, not orphaned
        self.assertTrue(any("still resting" in m for m in logs))
        bot._settle(rec.key, cancel_first=True, reason="requote")
        self.assertEqual(len(bot.venue.cancelled), 2)  # and cancelled again next pass

    def test_a_cancel_that_took_still_drops_the_record(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(),
                              order=StubOrder(filled=0.0, status=OrderStatus.CANCELED))
        rec = resting(amount=1.0, booked=0.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote")
        self.assertNotIn(rec.key, bot.orders)

    def test_a_refused_cancel_on_an_order_that_is_gone_anyway_drops_it(self):
        bot = make_bot([])
        bot.venue = self.RefusingVenue(StubExchange(),
                                       order=StubOrder(filled=1.0,
                                                       status=OrderStatus.FILLED))
        rec = resting(amount=1.0, booked=0.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote")
        self.assertNotIn(rec.key, bot.orders)         # nothing left to cancel
        self.assertAlmostEqual(bot.counters["fills_booked_units"], 1.0)


class MinOrderValueTest(unittest.TestCase):
    """Hyperliquid refuses an order worth under $10 ("Order must have
    minimum value of $10", 2026-11-03: grid-entry-S2 3.2 @ 1.1192 = $3.58).
    Such an order is sent at the smallest size worth the minimum instead."""

    def setUp(self):
        self._live = (pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY,
                      pb.REDUCE_ONLY_EXITS)
        pb.LIVE_TRADING = True
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = None, 1.0

    def tearDown(self):
        (pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY,
         pb.REDUCE_ONLY_EXITS) = self._live

    def _bot(self, logs):
        bot = make_bot(logs)
        bot.venue = StubVenue(StubExchange())
        bot.venue.cost_min, bot.venue.amount_step, bot.venue.amount_min = 10.0, 0.1, 0.1
        return bot

    def test_an_entry_under_the_minimum_value_is_lifted_to_it(self):
        logs = []
        bot = self._bot(logs)
        bot._place("grid-entry-S2", {"side": "sell", "purpose": "entry", "level_index": 2,
                                     "level": 0.002, "price": 1.1192, "amount": 3.2})
        self.assertEqual(len(bot.venue.placed), 1)
        units = bot.venue.placed[0]["units"]
        self.assertAlmostEqual(units, 9.0)                   # 9 x 1.1192 = $10.07
        self.assertGreaterEqual(units * 1.1192, 10.0)
        self.assertAlmostEqual(bot.orders["grid-entry-S2"].amount, 9.0)
        self.assertTrue(any("minimum order value" in m for m in logs))

    def test_an_order_worth_enough_is_sent_unchanged(self):
        bot = self._bot([])
        bot._place("grid-entry-S1", {"side": "sell", "purpose": "entry", "level_index": 1,
                                     "level": 0.001, "price": 1.1192, "amount": 10.0})
        self.assertAlmostEqual(bot.venue.placed[0]["units"], 10.0)
        bot.venue.cost_min = None                            # no minimum published
        self.assertIsNone(bot._lift_to_min_value({"amount": 0.1, "price": 1.0}))

    # 2026-12-09, USDJPY on Hyperliquid: a +0.01 dust exit lifted to 0.07
    # WITHOUT reduce-only sold to -0.06, whose exit was lifted to 0.07 again
    # and bought back to +0.01 — a 2-cycle for every remainder under the
    # minimum, none of it hedgeable. An exit never passes the position now.
    EXIT_L1 = {"side": "sell", "purpose": "exit", "level_index": 1,
               "level": 0.0, "price": 1.1192, "amount": 2.0}

    def test_a_lifted_exit_keeps_reduce_only_where_the_venue_caps_it(self):
        pb.REDUCE_ONLY_EXITS = True
        logs = []
        bot = self._bot(logs)
        bot.venue.reduce_only_clamps = True              # Hyperliquid
        bot.venue_pos_units = 2.0                        # the dust: long 2 ($2.24)
        bot._place("grid-exit-L1", dict(self.EXIT_L1))
        sent = bot.venue.placed[0]
        self.assertAlmostEqual(sent["units"], 9.0)       # worth the $10 minimum...
        self.assertTrue(sent["params"].get("reduceOnly"))   # ...filled only up to +2
        self.assertTrue(any("no further" in m for m in logs))

    def test_a_lifted_exit_past_the_position_is_not_sent_where_reduce_only_is_refused(self):
        pb.REDUCE_ONLY_EXITS = True
        logs = []
        bot = self._bot(logs)
        bot.venue.reduce_only_clamps = False             # IBKR-style: oversize refused
        bot.venue_pos_units = 2.0
        bot._place("grid-exit-L1", dict(self.EXIT_L1))
        self.assertEqual(bot.venue.placed, [])
        self.assertNotIn("grid-exit-L1", bot.orders)
        self.assertTrue(any("skip grid-exit-L1" in m and "other side" in m for m in logs))

    def test_without_reduce_only_a_dust_exit_waits(self):
        pb.REDUCE_ONLY_EXITS = False                     # the setting off
        bot = self._bot([])
        bot.venue.reduce_only_clamps = True
        bot.venue_pos_units = 2.0
        bot._place("grid-exit-L1", dict(self.EXIT_L1))
        self.assertEqual(bot.venue.placed, [])           # nothing could stop it at zero

    def test_a_lifted_exit_inside_the_position_goes_reduce_only(self):
        pb.REDUCE_ONLY_EXITS = True
        bot = self._bot([])
        bot.venue.reduce_only_clamps = False
        bot.venue_pos_units = 20.0                       # a level's slice of a bigger position
        bot._place("grid-exit-L1", dict(self.EXIT_L1))
        sent = bot.venue.placed[0]
        self.assertAlmostEqual(sent["units"], 9.0)
        self.assertTrue(sent["params"].get("reduceOnly"))

    def test_the_dust_exit_cannot_cycle(self):
        """The 2026-12-09 sequence replayed on a venue that caps reduce-only:
        each fill is what the venue lets the order trade, and the position
        lands on zero instead of flipping."""
        pb.REDUCE_ONLY_EXITS = True
        for venue_caps in (True, False):
            bot = self._bot([])
            bot.venue.reduce_only_clamps = venue_caps
            pos = 2.0
            for _ in range(4):
                bot.venue.placed.clear()
                bot.orders.clear()
                bot.venue_pos_units = pos
                side = "sell" if pos > 0 else "buy"
                bot._place(f"grid-exit-{side}", {**self.EXIT_L1, "side": side,
                                                 "amount": abs(pos)})
                if not bot.venue.placed:
                    break                                # the dust waits
                sent = bot.venue.placed[0]
                filled = sent["units"]
                if sent["params"].get("reduceOnly"):
                    filled = min(filled, abs(pos))       # the venue's cap
                pos += -filled if side == "sell" else filled
                self.assertGreaterEqual(pos * (1 if side == "sell" else -1), -1e-9)
                if abs(pos) < 1e-9:
                    break
            self.assertAlmostEqual(pos, 0.0 if venue_caps else 2.0)

    def test_a_lifted_order_resting_is_not_requoted_for_its_size(self):
        bot = self._bot([])
        t = {"side": "sell", "purpose": "entry", "level_index": 2, "level": 0.002,
             "price": 1.1192, "amount": 3.2}
        bot._place("grid-entry-S2", dict(t))
        want = bot._lift_to_min_value(t) or t["amount"]
        self.assertAlmostEqual(abs(bot.orders["grid-entry-S2"].remaining - want), 0.0)


class NoOrderIdTest(unittest.TestCase):
    """A venue answer that names no order (CCXT's Hyperliquid
    ``create_order_ws`` with no status in the reply) was tracked as resting
    under the id "None"; its cancel and its read then raised
    ``decimal.ConversionSyntax`` on every pass, and the level never quoted
    again (2026-10-22)."""

    def setUp(self):
        self._live = (pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY)
        pb.LIVE_TRADING = True
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = None, 1.0

    def tearDown(self):
        pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = self._live

    class NoIdVenue(StubVenue):
        def place_limit(self, side, units, price, post_only=True, reduce_only=False):
            super().place_limit(side, units, price, post_only, reduce_only)
            return StubOrder(0.0, order_id="", status=OrderStatus.UNKNOWN)

    class Unreadable(StubVenue):
        def cancel(self, order_id):
            raise AssertionError(f"cancel sent for id {order_id!r}")

        def get_order(self, order_id):
            raise AssertionError(f"read sent for id {order_id!r}")

    def test_an_answer_with_no_order_is_not_tracked(self):
        logs = []
        bot = make_bot(logs)
        bot.venue = self.NoIdVenue(StubExchange())
        bot._place("grid-exit-S1", {"side": "sell", "purpose": "exit", "level_index": 1,
                                    "level": 0.5, "price": 4450.0, "amount": 1.0})
        self.assertEqual(len(bot.venue.placed), 1)
        self.assertNotIn("grid-exit-S1", bot.orders)
        self.assertTrue(any("names no order" in m for m in logs))

    def test_a_record_with_no_id_is_dropped_without_a_cancel_or_a_read(self):
        for oid in (None, "", "None"):           # "None": what the old client stored
            bot = make_bot([])
            bot.venue = self.Unreadable(StubExchange())
            rec = resting(key="grid-entry-S1", purpose="entry")
            rec.order_id = oid
            bot.orders[rec.key] = rec
            bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
            self.assertNotIn(rec.key, bot.orders, oid)

    def test_a_settling_record_with_no_id_is_retired(self):
        bot = make_bot([])
        bot.venue = self.Unreadable(StubExchange())
        rec = resting(key="grid-entry-S1", purpose="entry")
        rec.order_id = "None"
        bot._settling = {"None": (rec, "requote")}
        bot._drain_settling(0.0)
        self.assertEqual(bot._settling, {})

    def test_the_client_keeps_a_missing_id_empty(self):
        from atjte.clients.ccxt_client import CCXTClient
        o = CCXTClient._map_order(types.SimpleNamespace(name="hl"),
                                  {"id": None, "status": None, "info": {}})
        self.assertEqual(o.order_id, "")
        self.assertTrue(pb._no_order_id(o.order_id))
        self.assertFalse(pb._no_order_id("12345"))


class DeferredSettleReadTest(unittest.TestCase):
    """A requote's cancel no longer waits for the order's final-state REST
    read before the replacement goes out (2026-10-08, XAU perp: that read
    held the loop ~2 s and the replacement was priced off a tick that old).
    The record moves to a settling pool; ws fills still book against it and
    the read happens on the slow tick."""

    class CountingVenue(StubVenue):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.reads = 0

        def get_order(self, order_id):
            self.reads += 1
            return super().get_order(order_id)

    def _parked(self, order=None, get_order_error=None):
        bot = make_bot([])
        bot.venue = self.CountingVenue(StubExchange(), order=order,
                                       get_order_error=get_order_error)
        rec = resting(side="sell", purpose="entry", amount=1.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        return bot, rec

    def test_an_accepted_cancel_parks_the_record_without_a_read(self):
        bot, rec = self._parked(order=StubOrder(0.0, status=OrderStatus.CANCELED))
        self.assertEqual(bot.venue.cancelled, ["o1"])
        self.assertEqual(bot.venue.reads, 0)              # nothing between cancel and place
        self.assertNotIn(rec.key, bot.orders)              # the key is free for the replacement
        self.assertIs(bot._settling["o1"][0], rec)
        self.assertIs(bot._rec_by_order_id("o1"), rec)     # a late ws fill still finds it

    def test_a_ws_fill_on_the_parked_order_books_and_spares_the_replacement(self):
        bot, rec = self._parked(order=StubOrder(0.0, status=OrderStatus.CANCELED))
        new = resting(side="sell", purpose="entry", amount=1.0)
        new.order_id = "o2"
        bot.orders[new.key] = new                          # the replacement, same key
        bot.fill_q = queue.Queue()
        bot.counters["fill_events"] = 0
        bot._report_fill = lambda *a, **k: None
        bot._hedge = lambda: None
        bot.dump_state = lambda: None
        tr = types.SimpleNamespace(symbol=None, order_id="o1", trade_id="t1", amount=1.0,
                                   price=4450.0, timestamp=None,
                                   side=types.SimpleNamespace(value="sell"))
        bot._process_fill_events(tr)
        self.assertAlmostEqual(bot.pos_units, -1.0)        # booked once
        self.assertNotIn("o1", bot._settling)              # fully filled: retired
        self.assertIn("o1", bot._retired)
        self.assertIs(bot.orders.get(new.key), new)        # the replacement untouched

    def test_the_slow_tick_books_a_fill_only_rest_saw_and_retires(self):
        bot, rec = self._parked(order=StubOrder(0.4, status=OrderStatus.CANCELED))
        bot._drain_settling(time.time())
        self.assertEqual(bot.venue.reads, 1)
        self.assertAlmostEqual(bot.pos_units, -0.4)
        self.assertEqual(bot._settling, {})
        self.assertIn("o1", bot._retired)

    def test_a_transient_read_error_keeps_it_for_the_next_tick(self):
        bot, rec = self._parked(get_order_error=Exception("apiLimitExceeded"))
        bot._drain_settling(time.time())
        self.assertIn("o1", bot._settling)

    def test_a_gone_order_is_booked_from_what_is_known_and_retired(self):
        bot, rec = self._parked(
            get_order_error=Exception("notFound"))
        self.assertEqual(_classify_order_error(bot.venue._get_order_error), "gone")
        bot._drain_settling(time.time())
        self.assertEqual(bot._settling, {})

    def test_an_order_still_resting_after_its_cancel_is_cancelled_again(self):
        bot, rec = self._parked(order=StubOrder(0.0, status=OrderStatus.OPEN))
        bot._drain_settling(time.time())
        self.assertEqual(bot.venue.cancelled, ["o1", "o1"])
        self.assertIn("o1", bot._settling)                 # kept until it is gone

    def test_a_refused_cancel_still_takes_the_synchronous_path(self):
        bot = make_bot([])
        bot.venue = SettleAfterAFailedCancelTest.RefusingVenue(
            StubExchange(), order=StubOrder(filled=0.0, status=OrderStatus.OPEN))
        rec = resting(amount=1.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        self.assertIn(rec.key, bot.orders)                 # still tracked, never parked
        self.assertEqual(bot._settling, {})


class CancelSettlesFromItsOwnAnswerTest(unittest.TestCase):
    """Where the cancel's answer states the final filled amount (the FIX
    gateway's ExecutionReport), the order is settled there and then: no
    REST read now, none deferred."""

    def _bot(self, final, amount=1.0, purpose="entry", margin=None):
        bot = make_bot([])
        bot.venue = DeferredSettleReadTest.CountingVenue(StubExchange(),
                                                         available_margin=margin)
        bot.venue.cancel_final_result = final
        rec = resting(side="sell", purpose=purpose, amount=amount)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        return bot, rec

    def test_a_final_answer_settles_with_no_read_and_nothing_parked(self):
        bot, rec = self._bot(StubOrder(0.0, status=OrderStatus.CANCELED))
        self.assertEqual(bot.venue.reads, 0)
        self.assertEqual(bot._settling, {})
        self.assertNotIn(rec.key, bot.orders)
        self.assertIn("o1", bot._retired)                 # a late ws fill is only reported
        self.assertEqual(bot.counters.get("cancels_final"), 1)

    def test_a_fill_before_the_cancel_is_booked_from_the_answer(self):
        bot, rec = self._bot(StubOrder(0.4, status=OrderStatus.CANCELED))
        self.assertAlmostEqual(bot.pos_units, -0.4)
        self.assertTrue(bot._hedge_dirty)

    def test_only_the_unfilled_part_credits_margin_back(self):
        pb_lev = pb.LEVERAGE
        try:
            pb.LEVERAGE = 10
            bot, rec = self._bot(StubOrder(0.4, status=OrderStatus.CANCELED), margin=100.0)
            self.assertAlmostEqual(bot.venue.available_margin, 100.0 + 0.6 * 4450.0 / 10)
        finally:
            pb.LEVERAGE = pb_lev

    def test_no_final_answer_parks_it_as_before(self):
        bot, rec = self._bot(None)
        self.assertIn("o1", bot._settling)
        self.assertEqual(bot.venue.reads, 0)


class FreshTickRepriceTest(unittest.TestCase):
    """Every order call is priced off the MT5 tick as it is at that moment,
    not the one the pass started from (2026-10-08, XAU perp: a sell priced
    off a 2 s old ask went out 0.06 below the live ask and filled at once)."""

    def setUp(self):
        self._orig = (pb.ALLOW_TAKER_ENTRY, pb.LIVE_TRADING, pb.HEDGE_RATIO)
        pb.ALLOW_TAKER_ENTRY, pb.LIVE_TRADING, pb.HEDGE_RATIO = True, True, 1.0

    def tearDown(self):
        pb.ALLOW_TAKER_ENTRY, pb.LIVE_TRADING, pb.HEDGE_RATIO = self._orig

    class MT5:
        def __init__(self, bid, ask, error=None):
            self.bid, self.ask, self.error = bid, ask, error

        def get_ticker(self, symbol):
            if self.error:
                raise self.error
            return types.SimpleNamespace(bid=self.bid, ask=self.ask,
                                         mid=(self.bid + self.ask) / 2, raw={})

    def _bot(self):
        bot = make_bot([])
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4125.5, 4125.6, 4125.55
        bot.venue_ticker = types.SimpleNamespace(mid=4126.0, bid=4125.9, ask=4126.1)
        bot._ops_tokens, bot._ops_refill_t = 100.0, time.time()
        bot._clip_units = lambda: 1.0
        bot._placeable_amount = lambda key, t: t["amount"]   # funding is not under test
        bot._desired_orders = lambda: [DesiredOrder(key="e", side="sell", purpose="entry",
                                                    level_index=1, level=1.0, size=1.0)]
        return bot

    def test_the_replacement_goes_out_at_the_live_ask_plus_the_level(self):
        bot = self._bot()
        bot.mt5 = self.MT5(4126.6, 4126.7)        # MT5 jumped while the pass worked
        bot.orders["e"] = OrderRec(key="e", side="sell", purpose="entry", level_index=1,
                                   level=1.0, order_id="o1", price=4130.0, amount=1.0,
                                   taker=True)
        bot._sync_quotes()
        self.assertEqual(bot.venue.cancelled, ["o1"])
        self.assertAlmostEqual(bot.venue.placed[-1]["price"], 4127.7)   # not 4126.6
        self.assertAlmostEqual(bot.xau_ask, 4126.7)
        self.assertEqual(bot.counters.get("requotes_refreshed"), 1)

    def test_the_price_is_taken_after_the_pre_place_margin_read(self):
        # the funding check may be a REST round trip: MT5 moves during it
        bot = self._bot()
        bot.mt5 = self.MT5(4125.5, 4125.6)

        def slow_margin_read(key, t):
            bot.mt5 = self.MT5(4127.0, 4127.1)
            return t["amount"]
        bot._placeable_amount = slow_margin_read
        bot._sync_quotes()
        self.assertAlmostEqual(bot.venue.placed[-1]["price"], 4128.1)

    def test_a_deferred_cancel_does_not_force_a_margin_reread(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), order=StubOrder(0.0, status=OrderStatus.CANCELED))
        rec = resting(side="sell", purpose="entry")
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        self.assertFalse(bot._bal_dirty)

    def test_an_unchanged_tick_places_the_planned_price(self):
        bot = self._bot()
        bot.mt5 = self.MT5(4125.5, 4125.6)
        bot._sync_quotes()
        self.assertAlmostEqual(bot.venue.placed[-1]["price"], 4126.6)
        self.assertNotIn("requotes_refreshed", bot.counters)

    def test_no_mt5_tick_means_no_order(self):
        bot = self._bot()
        bot.mt5 = self.MT5(0, 0, error=ConnectionError("terminal not answering"))
        bot._sync_quotes()
        self.assertEqual(bot.venue.placed, [])

    def test_the_derisk_exit_keeps_its_touch_price(self):
        bot = self._bot()
        bot.mt5 = self.MT5(4130.0, 4130.1)
        t = {"side": "buy", "level": -0.5, "price": 4125.0, "taker": False}
        self.assertIs(bot._fresh_target(pb.RISK_FLAT_KEY, t), t)


class BookAdvancesVenuePositionTest(unittest.TestCase):
    def test_fill_advances_tracked_and_venue_anchor(self):
        bot = make_bot([])
        bot.venue_pos_units = 0.5                      # venue said +0.5 at the last read
        rec = resting(side="buy", purpose="entry", amount=1.0)
        rec.ws_cum = 1.0
        bot._book(rec, "ws")
        self.assertAlmostEqual(bot.pos_units, 1.0)
        self.assertAlmostEqual(bot.venue_pos_units, 1.5)   # quoting anchor moved instantly
        self.assertTrue(bot._hedge_dirty)

    def test_keyless_dry_run_falls_back_to_tracked(self):
        bot = make_bot([])
        bot.venue_pos_units = None
        bot.pos_units = -0.7
        self.assertAlmostEqual(bot._position_units(), -0.7)
        self.assertAlmostEqual(bot._venue_exposure_units(), -0.7)


class RestateTest(unittest.TestCase):
    """A standing block is said again while it holds — once and then
    silence reads as an idle bot (2026-11-06, PAXG)."""

    def _bot(self, logs):
        bot = pb.CrossExchangeEngine.__new__(pb.CrossExchangeEngine)      # the two dicts are all it needs
        bot._last_msgs, bot._restated_t = {}, {}
        return bot

    def test_it_speaks_once_then_again_on_the_interval(self):
        logs = []
        bot = self._bot(logs)
        clock = {"t": 1000.0}
        with mock.patch.object(pb, "_log", logs.append),              mock.patch.object(pb.time, "time", lambda: clock["t"]):
            bot._log_restate("k", "blocked: short by 473")
            self.assertEqual(len(logs), 1)
            clock["t"] += pb.GATE_RESTATE_S - 1
            bot._log_restate("k", "blocked: short by 473")
            self.assertEqual(len(logs), 1, "restated before the interval was up")
            clock["t"] += 2
            bot._log_restate("k", "blocked: short by 473")
        self.assertEqual(len(logs), 2, "a standing block went unsaid")
        self.assertIn("(still)", logs[1])

    def test_moving_figures_do_not_retrigger_it(self):
        """The condition is the key, not the wording: the figures move with
        every tick and re-saying it each time is the flood (2026-11-02)."""
        logs = []
        bot = self._bot(logs)
        clock = {"t": 1000.0}
        with mock.patch.object(pb, "_log", logs.append),              mock.patch.object(pb.time, "time", lambda: clock["t"]):
            for n in (473, 2100, 88, 1500):
                clock["t"] += 1
                bot._log_restate("k", f"blocked: short by {n}")
        self.assertEqual(len(logs), 1, "moving figures flooded the log")

    def test_the_restatement_carries_the_figures_as_they_are_then(self):
        logs = []
        bot = self._bot(logs)
        clock = {"t": 1000.0}
        with mock.patch.object(pb, "_log", logs.append),              mock.patch.object(pb.time, "time", lambda: clock["t"]):
            bot._log_restate("k", "blocked: short by 473")
            clock["t"] += pb.GATE_RESTATE_S + 1
            bot._log_restate("k", "blocked: short by 2100")
        self.assertEqual(len(logs), 2)
        self.assertIn("short by 2100", logs[1], "restated a stale figure")

    def test_clearing_is_said_only_if_it_was_blocked(self):
        logs = []
        bot = self._bot(logs)
        with mock.patch.object(pb, "_log", logs.append):
            bot._log_cleared("k", "fits again")
            self.assertEqual(logs, [], "said it cleared when it never blocked")
            bot._log_restate("k", "blocked")
            bot._log_cleared("k", "fits again")
        self.assertEqual(logs, ["blocked", "fits again"])
        self.assertNotIn("k", bot._last_msgs)
        self.assertNotIn("k", bot._restated_t)

    def test_zero_keeps_the_old_say_it_once(self):
        logs = []
        bot = self._bot(logs)
        clock = {"t": 1000.0}
        with mock.patch.object(pb, "_log", logs.append),              mock.patch.object(pb.time, "time", lambda: clock["t"]):
            bot._log_restate("k", "blocked", every_s=0)
            clock["t"] += 86_400
            bot._log_restate("k", "blocked", every_s=0)
        self.assertEqual(len(logs), 1)


class PositionFaultGuardTest(unittest.TestCase):
    """The position-fault guard (2026-11-02, EXANTE demo): the gateway read
    every position as flat, so a second after each fill the bot took "flat",
    re-quoted the same grid levels to +110 oz against a 30 oz cap, and the
    parity check bought back a correct hedge. A read that contradicts this
    bot's own fills is now held back, retried, and after
    POSITION_FAULT_GRACE_S becomes a fault: entries stop, parity freezes."""

    def _bot(self, logs=None):
        bot = make_bot(logs if logs is not None else [])
        bot.venue.amount_min = 10.0            # MGC: 1 contract = 10 oz; tolerance 5
        bot.venue_pos_units = 0.0              # the last accepted read: flat
        state = {"read": 0.0, "now": 1000.0}
        bot.venue.read_position = lambda: setattr(bot.venue, "position_units", state["read"])
        return bot, state

    def _fill(self, bot, units=10.0, key="grid-entry-L1"):
        rec = resting(key=key, side="buy", purpose="entry", amount=units)
        rec.ws_cum = units
        bot._book(rec, "ws")

    def _read(self, bot, state):
        with mock.patch.object(pb.time, "time", lambda: state["now"]):
            bot._read_venue_position()

    def _fill_at(self, bot, t, units=10.0, key="grid-entry-L1"):
        with mock.patch.object(pb.time, "time", lambda: t):
            self._fill(bot, units=units, key=key)

    def test_a_fill_the_accepted_read_already_held_is_not_counted_twice(self):
        """2026-11-06, XYZ-SP500: from a start where both figures agreed, ONE
        1.2 fill left the venue reading -38 and the anchor at -36.8 — the
        venue books a fill before its socket says so, a read served in
        between already holds it, and _book added it on top."""
        bot, state = self._bot()
        bot.venue_pos_units = bot.pos_units = -39.2
        # a read lands that ALREADY holds the fill the socket has not brought yet
        state["read"], state["now"] = -38.0, 1000.0
        self._read(bot, state)
        self.assertAlmostEqual(bot.venue_pos_units, -38.0)      # accepted
        # now our own socket fill for the very same 1.2 arrives
        self._fill_at(bot, 1000.5, units=1.2, key="grid-exit-S3")
        self.assertAlmostEqual(bot.pos_units, -38.0, places=6,
                               msg="the position's own bookkeeping must still move")
        self.assertAlmostEqual(bot.venue_pos_units, -38.0, places=6,
                               msg="the anchor took the same fill twice")
        self.assertTrue(bot._anchor_uncertain)
        self.assertTrue(bot._bal_dirty, "no re-read was asked for")

    def test_the_next_read_settles_an_uncertain_anchor_without_a_fault(self):
        bot, state = self._bot()
        bot.venue_pos_units = bot.pos_units = -39.2
        state["read"], state["now"] = -38.0, 1000.0
        self._read(bot, state)
        self._fill_at(bot, 1000.5, units=1.2, key="grid-exit-S3")
        state["now"] = 1002.0
        self._read(bot, state)                       # the venue still says -38
        self.assertIsNone(bot.pos_fault, "an uncertain anchor was blamed on the venue")
        self.assertAlmostEqual(bot.venue_pos_units, -38.0)
        self.assertFalse(bot._anchor_uncertain, "the doubt outlived the read that settled it")

    def test_a_fill_well_clear_of_a_read_still_moves_the_anchor(self):
        """The guard is a narrow window, not a change of model: an ordinary
        fill must still carry the anchor with it."""
        bot, state = self._bot()
        state["read"], state["now"] = 0.0, 1000.0
        self._read(bot, state)
        self._fill_at(bot, 1000.0 + pb.POSITION_READ_SETTLE_S + 1, units=10.0)
        self.assertAlmostEqual(bot.venue_pos_units, 10.0)
        self.assertFalse(bot._anchor_uncertain)

    def test_the_exante_read_is_still_caught_after_a_settled_fill(self):
        """The race guard must not become a hole: a venue reading flat after
        a fill well clear of any read is still held back and still faults."""
        logs = []
        bot, state = self._bot(logs)
        state["read"], state["now"] = 0.0, 1000.0
        self._read(bot, state)
        self._fill_at(bot, 1000.0 + pb.POSITION_READ_SETTLE_S + 1, units=10.0)
        state["now"] = 1010.0
        self._read(bot, state)                       # EXANTE: still flat
        self.assertAlmostEqual(bot._position_units(), 10.0)
        state["now"] = 1010.0 + pb.POSITION_FAULT_GRACE_S + 1
        self._read(bot, state)
        self.assertIsNotNone(bot.pos_fault, "the EXANTE read stopped faulting")

    def test_the_exante_bug_cannot_walk_the_grid_past_its_fills(self):
        # fill, wrong read, fill, wrong read, fill: the anchor the grid and
        # its cap measure against follows the FILLS, never the broken read
        logs = []
        bot, state = self._bot(logs)
        for i in range(3):
            self._fill(bot, key=f"grid-entry-L{i + 1}")
            state["now"] += 2.0
            self._read(bot, state)                       # EXANTE says 0
        self.assertAlmostEqual(bot._position_units(), 30.0)
        self.assertTrue(any("keeping the fills' figure" in m for m in logs), logs)

    def test_a_read_that_lags_and_catches_up_clears_quietly(self):
        bot, state = self._bot()
        self._fill(bot)
        self._read(bot, state)                           # venue has not booked it yet
        self.assertAlmostEqual(bot.venue_pos_units, 10.0)
        self.assertTrue(bot._bal_dirty)                  # re-read on the next pass
        state["read"], state["now"] = 10.0, 1002.0
        self._read(bot, state)                           # caught up
        self.assertIsNone(bot._pos_suspect_since)
        self.assertIsNone(bot.pos_fault)
        self.assertEqual(bot._fills_since_read, 0.0)

    def _to_fault(self, logs=None):
        """A bot sitting in a declared position fault: fills say 10, the
        venue says 0."""
        bot, state = self._bot(logs if logs is not None else [])
        self._fill(bot)
        self._read(bot, state)
        state["now"] += pb.POSITION_FAULT_GRACE_S + 1
        self._read(bot, state)
        assert bot.pos_fault is not None
        return bot, state

    def test_a_fault_whose_read_never_moves_takes_the_venues_figure(self):
        """The fills are the wrong side of it, so no read will ever agree:
        without this the bot sits frozen until someone restarts it
        (2026-11-06, SP500, 48 minutes)."""
        logs = []
        bot, state = self._to_fault(logs)
        state["now"] += pb.POSITION_FAULT_ADOPT_S + 1
        self._read(bot, state)                       # still 0, unchanged throughout
        self.assertIsNone(bot.pos_fault, "the fault outlived a steady disagreement")
        self.assertAlmostEqual(bot.venue_pos_units, 0.0, msg="the read was not accepted")
        self.assertTrue(any("POSITION FAULT resolved" in m for m in logs), logs)
        self.assertFalse(any("position fault" in r for r in bot.close_only_reasons))

    def test_a_read_that_moves_is_never_adopted(self):
        """The case the guard exists for: EXANTE dropped every position and
        the reads flapped. A moving read restarts the clock."""
        bot, state = self._to_fault()
        tol = bot._pos_fault_tolerance()
        for step in (0.0, 40.0, 0.0, 40.0):          # well outside the tolerance
            self.assertGreater(abs(step - 0.0) if step else 40.0, tol)
            state["read"] = step
            state["now"] += pb.POSITION_FAULT_ADOPT_S * 0.9
            self._read(bot, state)
        self.assertIsNotNone(bot.pos_fault, "a flapping read was adopted")

    def test_a_read_that_wanders_inside_the_tolerance_is_the_same_figure(self):
        """Stability is judged on the fault tolerance, not on equality: a
        read jittering below it is not the venue changing its mind."""
        bot, state = self._to_fault()
        tol = bot._pos_fault_tolerance()
        state["read"] = tol / 3.0
        state["now"] += pb.POSITION_FAULT_ADOPT_S + 1
        self._read(bot, state)
        self.assertIsNone(bot.pos_fault, "jitter inside the tolerance blocked adoption")

    def test_a_fill_of_ours_restarts_the_window(self):
        """A fill moves the figure the venue is judged against, so the read
        must hold still again before it is taken."""
        bot, state = self._to_fault()
        state["now"] += pb.POSITION_FAULT_ADOPT_S - 10
        with mock.patch.object(pb.time, "time", lambda: state["now"]):
            self._fill(bot)                          # our own fill moved the anchor
        state["now"] += 20                           # past the original window
        self._read(bot, state)
        self.assertIsNotNone(bot.pos_fault, "the window was not restarted by a fill")
        state["now"] += pb.POSITION_FAULT_ADOPT_S + 1
        self._read(bot, state)                       # quiet since: now it is taken
        self.assertIsNone(bot.pos_fault)

    def test_adoption_can_be_switched_off(self):
        bot, state = self._to_fault()
        keep, pb.POSITION_FAULT_ADOPT_S = pb.POSITION_FAULT_ADOPT_S, None
        try:
            state["now"] += 86_400
            self._read(bot, state)
            self.assertIsNotNone(bot.pos_fault, "None did not keep the freeze")
        finally:
            pb.POSITION_FAULT_ADOPT_S = keep

    def test_the_frozen_parity_line_is_logged_again_when_the_figures_move(self):
        """Under one key it was said twice in 48 minutes while the
        reconciler went on printing 'fixing hedge' every 60 s."""
        logs = []
        bot, state = self._to_fault(logs)
        bot.mt5 = types.SimpleNamespace(place_order=lambda *a, **k: None,
                                        get_positions=lambda sym: [])
        live, pb.LIVE_TRADING = pb.LIVE_TRADING, True
        try:
            bot._hedge(source="reconcile")
            bot._hedge(source="reconcile")           # same figures: said once
            first = sum(1 for m in logs if "FROZEN by the position fault" in m)
            self.assertEqual(first, 1)
            bot.pos_fault.update(read=5.0)           # the picture changed
            bot._hedge(source="reconcile")
        finally:
            pb.LIVE_TRADING = live
        said = sum(1 for m in logs if "FROZEN by the position fault" in m)
        self.assertEqual(said, 2, "the freeze went unsaid after the figures moved")

    def test_a_read_that_stays_wrong_is_a_fault_that_gates_and_freezes(self):
        logs = []
        bot, state = self._bot(logs)
        self._fill(bot)
        self._read(bot, state)                           # suspect
        self.assertIsNone(bot.pos_fault)
        state["now"] += pb.POSITION_FAULT_GRACE_S + 1
        self._read(bot, state)                           # still 0: FAULT
        self.assertEqual((bot.pos_fault["read"], bot.pos_fault["expected"]), (0.0, 10.0))
        self.assertTrue(any("POSITION FAULT" in m for m in logs), logs)
        self.assertTrue(any("position fault" in r for r in bot.close_only_reasons))
        # entries gated: only exits survive _desired_orders' gate
        # parity frozen: a reconcile hedge sends nothing
        sent = []
        bot.mt5 = types.SimpleNamespace(place_order=lambda *a, **k: sent.append(a),
                                        get_positions=lambda sym: [])
        live, pb.LIVE_TRADING = pb.LIVE_TRADING, True
        try:
            bot._hedge(source="reconcile")
        finally:
            pb.LIVE_TRADING = live
        self.assertEqual(sent, [])
        self.assertTrue(any("FROZEN by the position fault" in m for m in logs), logs)
        self.assertAlmostEqual(bot._position_units(), 10.0)   # quoting stays on the fills
        # the heartbeat field the panel alerts on
        self.assertEqual(bot.pos_fault["expected"], 10.0)
        # a read that agrees clears it all
        state["read"], state["now"] = 10.0, state["now"] + 2
        self._read(bot, state)
        self.assertIsNone(bot.pos_fault)
        self.assertFalse(any("position fault" in r for r in bot.close_only_reasons))
        self.assertTrue(any("position fault cleared" in m for m in logs), logs)

    def test_a_move_with_no_fill_of_ours_is_taken_as_before(self):
        # a liquidation / a manual trade: the venue's figure, as always — the
        # parity check is what answers that
        bot, state = self._bot()
        bot.venue_pos_units = 30.0
        bot._fills_since_read = 0.0
        state["read"] = 0.0
        self._read(bot, state)
        self.assertAlmostEqual(bot.venue_pos_units, 0.0)
        self.assertIsNone(bot._pos_suspect_since)

    def test_the_first_read_is_always_taken(self):
        bot, state = self._bot()
        bot.venue_pos_units = None                       # nothing read yet (start)
        state["read"] = 20.0
        self._read(bot, state)
        self.assertAlmostEqual(bot.venue_pos_units, 20.0)

    def test_a_partly_filled_level_inside_the_tolerance_is_no_fault(self):
        bot, state = self._bot()
        self._fill(bot, units=10.0)
        state["read"] = 6.0                              # 4 oz off: inside half a contract
        self._read(bot, state)
        self.assertAlmostEqual(bot.venue_pos_units, 6.0)
        self.assertIsNone(bot._pos_suspect_since)


class _RefFeed:
    """A stand-in for the read-only IBKR reference lease's feed."""
    def __init__(self, bid, ask, age=0.5, ok=True):
        self.bid, self.ask, self.age, self.ok = bid, ask, age, ok
        self.ticker_error, self.public_reason = None, "down"
        self.counters = {"tickers": 0}

    def get_ticker(self):
        return types.SimpleNamespace(bid=self.bid, ask=self.ask, mid=(self.bid + self.ask) / 2)

    @property
    def ticker_age_s(self):
        return self.age

    @property
    def public_ok(self):
        return self.ok


class PriceReferenceTest(unittest.TestCase):
    """PRICE_REFERENCE = 'ibkr': quotes priced off IBKR's XAUUSD put in MT5
    terms by the measured offset, MT5 half spread added back; the hedge side
    stays MT5; nothing is quoted until the offset is known or while the
    reference is down/stale. 'mt5' is the unchanged default."""

    def setUp(self):
        self._orig = (pb.PRICE_REFERENCE, pb.HEDGE_RATIO, pb.REF_OFFSET_MIN_S,
                      pb.REF_STALE_S)
        pb.HEDGE_RATIO = 1.0
        pb.REF_OFFSET_MIN_S = 60.0

    def tearDown(self):
        (pb.PRICE_REFERENCE, pb.HEDGE_RATIO, pb.REF_OFFSET_MIN_S, pb.REF_STALE_S) = self._orig

    def _bot(self):
        bot = make_bot()
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4180.00, 4180.40, 4180.20   # MT5: spread 0.40
        bot.venue_ticker = types.SimpleNamespace(mid=4204.0, bid=4203.9, ask=4204.1)
        return bot

    def test_mt5_mode_is_unchanged(self):
        pb.PRICE_REFERENCE = "mt5"
        bot = self._bot()
        self.assertEqual((bot.ref_bid, bot.ref_ask), (4180.00, 4180.40))
        self.assertAlmostEqual(bot.ref_mid, 4180.20)
        self.assertIsNone(bot._ref_gate() if bot.ref_feed else None)

    def test_ibkr_mode_prices_off_ibkr_plus_the_offset_and_the_mt5_spread(self):
        pb.PRICE_REFERENCE = "ibkr"
        bot = self._bot()
        bot.ref_feed = _RefFeed(4180.05, 4180.25)                     # IBKR mid 4180.15
        t0 = 1_000_000.0
        for i in range(61):                                           # 60 s of samples
            bot._update_ref(t0 + i)
        self.assertAlmostEqual(bot.ref_offset, 0.05)                  # MT5 4180.20 - IBKR 4180.15
        self.assertIsNone(bot._ref_gate())
        # IBKR moves first: +0.50, MT5 not yet -> quotes follow IBKR
        bot.ref_feed.bid, bot.ref_feed.ask = 4180.55, 4180.75
        bot._update_ref(t0 + 61.5, sample=False)
        self.assertAlmostEqual(bot.ref_mid, 4180.65 + 0.05)
        self.assertAlmostEqual(bot.ref_bid, 4180.70 - 0.20)           # MT5 half spread
        self.assertAlmostEqual(bot.ref_ask, 4180.70 + 0.20)
        # ... while the hedge side still marks at MT5
        self.assertAlmostEqual(bot.mt5_mid_k, 4180.20)

    def test_nothing_is_priced_before_the_offset_is_measured(self):
        pb.PRICE_REFERENCE = "ibkr"
        bot = self._bot()
        bot.ref_feed = _RefFeed(4180.05, 4180.25)
        for i in range(10):
            bot._update_ref(1_000_000.0 + i)
        self.assertIsNone(bot.ref_offset)
        self.assertIsNone(bot.ref_bid)
        self.assertIn("measuring", bot._ref_gate())

    def test_a_stale_or_down_reference_takes_the_quotes_down(self):
        pb.PRICE_REFERENCE = "ibkr"
        pb.REF_STALE_S = 30.0
        bot = self._bot()
        bot.ref_feed = _RefFeed(4180.05, 4180.25)
        for i in range(61):
            bot._update_ref(1_000_000.0 + i)
        bot.ref_feed.age = 31.0
        self.assertIn("unchanged", bot._ref_gate())
        bot.ref_feed.age, bot.ref_feed.ok = 0.5, False
        self.assertIn("feed down", bot._ref_gate())
        bot.ref_feed = None
        self.assertIn("not connected", bot._ref_gate())

    def test_the_offset_is_a_median_robust_to_a_lagging_mt5_tick(self):
        pb.PRICE_REFERENCE = "ibkr"
        bot = self._bot()
        bot.ref_feed = _RefFeed(4180.05, 4180.25)
        t0 = 1_000_000.0
        for i in range(61):
            bot.xau_mid = 4180.20 if i % 10 else 4181.20               # every 10th: MT5 lags 1.0
            bot._update_ref(t0 + i)
        self.assertAlmostEqual(bot.ref_offset, 0.05)

    def test_a_restart_reloads_the_last_five_minutes_of_offsets(self):
        """2026-12-01: the offset samples are saved; a restart within
        REF_OFFSET_WINDOW_S reloads them and quotes without a new warm-up —
        only for the same reference, and only samples inside the window."""
        from pathlib import Path
        pb.PRICE_REFERENCE = "ibkr"
        tmp = Path(tempfile.mkdtemp()) / "ref_offsets.json"
        with mock.patch.object(pb, "REF_OFFSETS_FILE", tmp):
            bot = self._bot()
            bot.ref_feed = _RefFeed(4180.05, 4180.25)
            t0 = 1_000_000.0
            for i in range(61):
                bot._update_ref(t0 + i)
            bot._save_ref_offsets()
            self.assertAlmostEqual(bot.ref_offset, 0.05)
            # a restart 30 s later: the offset is back at once
            again = self._bot()
            self.assertEqual(again._load_ref_offsets(now=t0 + 90), 61)
            self.assertAlmostEqual(again.ref_offset, 0.05)
            # 6 minutes later: too old, measured afresh
            late = self._bot()
            self.assertEqual(late._load_ref_offsets(now=t0 + 60 + 360), 0)
            self.assertIsNone(late.ref_offset)
            # partly inside the window, < REF_OFFSET_MIN_S of span: samples kept,
            # no offset yet
            part = self._bot()
            self.assertEqual(part._load_ref_offsets(now=t0 + 330), 31)
            self.assertIsNone(part.ref_offset)
            # another reference symbol: never reused
            with mock.patch.object(pb, "REF_SYMBOL", "OTHER"):
                other = self._bot()
                self.assertEqual(other._load_ref_offsets(now=t0 + 90), 0)

    def test_databento_mode_prices_off_the_inverted_future(self):
        """'databento' + REF_INVERSE (2026-12-01): 6E (USD per EUR) inverted
        into EUR per USD, put in hedge terms (the synthetic 1/EURUSD) by the
        measured offset, which absorbs the future's carry."""
        from atjte.engines.arb.ref_feed import DatabentoRefFeed
        pb.PRICE_REFERENCE = "databento"
        bot = self._bot()
        bot.xau_bid, bot.xau_ask = 1 / 1.16002, 1 / 1.16000          # synthetic 1/EURUSD
        bot.xau_mid = (bot.xau_bid + bot.xau_ask) / 2
        handler = {}
        quotes = types.SimpleNamespace(set_handler=lambda fn: handler.setdefault("fn", fn),
                                       problem=lambda _s: "")
        bot.ref_feed = DatabentoRefFeed("6EH7", inverse=True, quotes=quotes)
        handler["fn"]("6EH7", {"bid": 1.16700, "ask": 1.16705})    # Mar-27: +0.6 % carry
        t0 = 1_000_000.0
        for i in range(61):
            bot._update_ref(t0 + i)
        self.assertIsNone(bot._ref_gate())
        self.assertAlmostEqual(bot.ref_mid, bot.xau_mid, places=9)  # offset closes the carry
        # 6E ticks up a pip before MT5 moves: the quotes follow 6E, inverted
        handler["fn"]("6EH7", {"bid": 1.16710, "ask": 1.16715})
        bot._update_ref(t0 + 61.5, sample=False)
        self.assertLess(bot.ref_mid, bot.xau_mid)                    # euro up = EUR per USD down
        self.assertAlmostEqual(bot.xau_mid - bot.ref_mid,
                               2 / (1.16700 + 1.16705) - 2 / (1.16710 + 1.16715), places=9)


class AutoInventoryTest(unittest.TestCase):
    """BASE_INVENTORY_PCT (2026-12-01): on spot with dynamic allocation, the
    base inventory is that % of the account's value in base units, taken at
    every start and each risk-day roll and held in between;
    short cap = it x ALLOCATION_PCT, long cap = the rest x ALLOCATION_PCT."""

    def _bot(self, base=5000.0, quote=409.82, mid=0.92):
        bot = make_bot()
        bot.venue = types.SimpleNamespace(is_perp=False, base_inventory=0.0,
                                          base_balance=base, quote_balance=quote,
                                          base="USDC", quote="EUR")
        bot.feed = types.SimpleNamespace(get_ticker=lambda: types.SimpleNamespace(mid=mid))
        return bot

    def _on(self, f, pct=50.0, day="2026-12-01", alloc=100):
        return (mock.patch.object(pb, "INVENTORY_FILE", f),
                mock.patch.object(pb, "BASE_INVENTORY_PCT", pct),
                mock.patch.object(pb, "_day", lambda ts=None: day),
                mock.patch.object(pb, "DYNAMIC_ALLOCATION", True),
                mock.patch.object(pb, "ALLOCATION_PCT", alloc))

    def test_the_split_held_for_the_day(self):
        import contextlib
        from pathlib import Path
        f = Path(tempfile.mkdtemp()) / "inventory_state.json"
        value = 5000.0 + 409.82 / 0.92
        with contextlib.ExitStack() as st:
            for p in self._on(f):
                st.enter_context(p)
            bot = self._bot()
            self.assertTrue(bot._auto_inventory(1.0))
            self.assertAlmostEqual(bot.venue.base_inventory, value / 2, places=4)
            lo, sh = bot._inventory_caps()
            self.assertAlmostEqual(lo, value / 2, places=4)
            self.assertAlmostEqual(sh, value / 2, places=4)
            bot.venue.base_balance = 6000.0                   # held while running
            self.assertFalse(bot._auto_inventory(2.0))
            # a restart re-takes it from the account as it is (a deposit made
            # with the bot stopped: the startup hedge check hedges the gap)
            again = self._bot(base=6000.0)
            again._auto_inventory(3.0, startup=True)
            self.assertAlmostEqual(again.venue.base_inventory,
                                   (6000.0 + 409.82 / 0.92) / 2, places=4)
            # a start that cannot price the account yet holds this day's saved
            # value until a tick can
            blind = self._bot(base=6000.0)
            blind.feed = types.SimpleNamespace(get_ticker=lambda: None)
            blind._auto_inventory(3.5, startup=True)
            self.assertAlmostEqual(blind.venue.base_inventory,
                                   (6000.0 + 409.82 / 0.92) / 2, places=4)
        with contextlib.ExitStack() as st:                     # another %: re-taken, uneven caps
            for p in self._on(f, pct=25.0, alloc=80):
                st.enter_context(p)
            bot = self._bot()
            bot._auto_inventory(4.0)
            self.assertAlmostEqual(bot.venue.base_inventory, value * 0.25, places=4)
            lo, sh = bot._inventory_caps()
            self.assertAlmostEqual(lo, value * 0.75 * 0.8, places=4)
            self.assertAlmostEqual(sh, value * 0.25 * 0.8, places=4)

    def test_off_without_dynamic_allocation_or_on_a_perpetual(self):
        with mock.patch.object(pb, "BASE_INVENTORY_PCT", 50.0),                 mock.patch.object(pb, "DYNAMIC_ALLOCATION", False):
            bot = self._bot()
            self.assertFalse(bot._auto_inventory(1.0))
            self.assertIsNone(bot._inventory_caps())
        with mock.patch.object(pb, "BASE_INVENTORY_PCT", 50.0),                 mock.patch.object(pb, "DYNAMIC_ALLOCATION", True),                 mock.patch.object(pb, "ALLOCATION_PCT", 100):
            bot = self._bot()
            bot.venue.is_perp = True
            self.assertFalse(bot._auto_inventory(1.0))
            self.assertIsNone(bot._inventory_caps())


class EquitySnapshotTest(unittest.TestCase):
    """2026-12-01: one row a minute in report/equity_1m.jsonl — both
    accounts' value in USD and the total."""

    def test_one_row_a_minute(self):
        import json
        from pathlib import Path
        bot = make_bot()
        d = Path(tempfile.mkdtemp())
        bot.reporter = types.SimpleNamespace(
            dir=d, mt5_account=lambda _c: {"equity": 1000.0, "usd_rate": 1.1, "ccy": "EUR"})
        bot._venue_value_usd = lambda: 500.0
        bot.mt5 = object()
        bot._equity_snapshot(6000.0)
        bot._equity_snapshot(6030.0)                       # same minute: nothing
        bot._equity_snapshot(6061.0)
        rows = [json.loads(x) for x in (d / pb.EQUITY_1M_FILE).read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([r["ts"] for r in rows], [6000, 6060])
        self.assertAlmostEqual(rows[0]["mt5_usd"], 1100.0)
        self.assertAlmostEqual(rows[0]["total_usd"], 1600.0)
        self.assertIn("accounts", rows[0])

    def test_a_spot_row_carries_its_balances(self):
        """2026-12-02: the balances behind the value, so the panel can tell
        a deposit from trading."""
        import json
        from pathlib import Path
        bot = make_bot()
        d = Path(tempfile.mkdtemp())
        bot.reporter = types.SimpleNamespace(
            dir=d, mt5_account=lambda _c: {"equity": 1000.0, "usd_rate": 1.1, "ccy": "EUR"})
        bot._venue_value_usd = lambda: 500.0
        bot.mt5 = object()
        bot._spot_value = {"usd": 500.0, "ts": 5990.0, "assets": [
            {"code": "USDC", "amount": 100.0, "price": 0.999, "usd": 99.9},
            {"code": "EUR", "amount": 369.0, "price": 1.086, "usd": 400.1}]}
        with mock.patch.object(pb.ArbBot, "is_perp", new_callable=mock.PropertyMock,
                               return_value=False):
            bot._equity_snapshot(6000.0)
        row = json.loads((d / pb.EQUITY_1M_FILE).read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["venue_assets"], {"USDC": [100.0, 0.999], "EUR": [369.0, 1.086]})
        self.assertEqual(row["venue_assets_ts"], 5990.0)

    def test_the_accounts_key_names_both_gateways(self):
        k = pb._equity_accounts_key(
            {"gateway_host": "127.0.0.1", "gateway_port": 5651, "account": "main"},
            {"gateway_host": "127.0.0.1", "gateway_port": 5622})
        self.assertEqual(k, "venue=127.0.0.1:5651/main;mt5=127.0.0.1:5622")
        self.assertNotEqual(k, pb._equity_accounts_key(
            {"gateway_host": "127.0.0.1", "gateway_port": 5651, "account": "main"},
            {"gateway_host": "127.0.0.1", "gateway_port": 5620}))
        self.assertEqual(pb._equity_accounts_key({}, {}), "venue=direct;mt5=direct")


class FeeGuardTest(unittest.TestCase):
    """CLOSE_ONLY_ON_VENUE_FEE (2026-12-01): the first Quote fill that
    carries a fee writes close_only.signal (once, with the fee as reason);
    a zero fee, a rebate or an unreported fee pass; off = nothing."""

    def _trade(self, fee, ccy="EUR", tid="t1", role="taker"):
        from atjte.clients.base import OrderSide, Trade
        t = Trade("okx", tid, "USDC/EUR", OrderSide.BUY, 1000.0, 0.918, order_id="o1",
                  fee=fee, fee_currency=ccy)
        t.taker_or_maker = role
        return t

    def test_only_a_charged_fee_latches_close_only(self):
        from pathlib import Path
        sig = Path(tempfile.mkdtemp()) / "close_only.signal"
        bot = make_bot()
        bot._update_gate_reasons = lambda: None
        with mock.patch.object(pb, "CLOSE_ONLY_FILE", sig), \
                mock.patch.object(pb, "CLOSE_ONLY_ON_VENUE_FEE", True):
            for fee in (0.0, -0.0, -0.05, None):              # free, rebate, unreported
                bot._fee_guard(self._trade(fee, role="maker"))
            self.assertFalse(sig.exists())
            bot._fee_guard(self._trade(0.92, tid="t2"))
            self.assertTrue(sig.exists())
            text = sig.read_text(encoding="utf-8")
            self.assertIn("charged 0.92 EUR on fill t2", text)
            self.assertIn("taker", text)
            bot._fee_guard(self._trade(5.0, tid="t3"))         # written once
            self.assertEqual(sig.read_text(encoding="utf-8"), text)
        sig.unlink()
        with mock.patch.object(pb, "CLOSE_ONLY_FILE", sig), \
                mock.patch.object(pb, "CLOSE_ONLY_ON_VENUE_FEE", False):
            bot._fee_guard(self._trade(0.92))
            self.assertFalse(sig.exists())


class MinOrderIntervalTest(unittest.TestCase):
    """MIN_ORDER_INTERVAL_S: no order (entries AND exits) for that long after
    any fill; the margin de-risk exit is exempt (GC 2026-10-14 12:13)."""

    def setUp(self):
        self._orig = pb.MIN_ORDER_INTERVAL_S

    def tearDown(self):
        pb.MIN_ORDER_INTERVAL_S = self._orig

    def _orders(self, derisk=False):
        mk = lambda key, side, purpose: DesiredOrder(key=key, side=side, purpose=purpose,  # noqa: E731
                                                     level_index=1, level=0.0, size=1.0)
        out = [mk("exit-S1", "buy", "exit"), mk("entry-S2", "sell", "entry")]
        if derisk:
            out.append(mk(pb.RISK_FLAT_KEY, "buy", "exit"))
        return out

    def test_entries_and_exits_wait(self):
        pb.MIN_ORDER_INTERVAL_S = 2.0
        bot = make_bot()
        bot._last_fill_t = 1000.0
        self.assertEqual(bot._order_interval_gate(self._orders(), now=1001.0), [])
        self.assertEqual(len(bot._order_interval_gate(self._orders(), now=1002.1)), 2)

    def test_the_derisk_exit_is_never_paused(self):
        pb.MIN_ORDER_INTERVAL_S = 2.0
        bot = make_bot()
        bot._last_fill_t = 1000.0
        kept = bot._order_interval_gate(self._orders(derisk=True), now=1000.5)
        self.assertEqual([d.key for d in kept], [pb.RISK_FLAT_KEY])

    def test_off_and_before_any_fill_nothing_is_held(self):
        bot = make_bot()
        pb.MIN_ORDER_INTERVAL_S = None
        bot._last_fill_t = 1000.0
        self.assertEqual(len(bot._order_interval_gate(self._orders(), now=1000.5)), 2)
        pb.MIN_ORDER_INTERVAL_S = 2.0
        bot._last_fill_t = 0.0
        self.assertEqual(len(bot._order_interval_gate(self._orders(), now=1000.5)), 2)


class TobOnlyAndLiveTriggerTest(unittest.TestCase):
    """QUOTE_AT_TOB_ONLY: a maker quote rests only AT the top of the book
    (the best bid / ask, or pinned at the MIN_TOB_SPREAD edge); behind it it
    is held off. BASIS_TRIGGER_LIVE: an order armed on the average quotes
    only while the live limit + market basis is through its level too
    (GC, 2026-11-17)."""

    def setUp(self):
        self._orig = (pb.MIN_TOB_SPREAD, pb.HEDGE_RATIO, pb.BASIS_TRIGGER,
                      pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE, pb.BASIS_TRIGGER_LIVE)
        pb.HEDGE_RATIO, pb.MIN_TOB_SPREAD = 1.0, 0.2

    def tearDown(self):
        (pb.MIN_TOB_SPREAD, pb.HEDGE_RATIO, pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE,
         pb.BASIS_RELEASE, pb.BASIS_TRIGGER_LIVE) = self._orig

    def _bot(self, logs=None):
        bot = make_bot(logs if logs is not None else [])
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 3474.0, 3474.1, 3474.05
        # the CME book: best bid 3550.0, best ask 3550.5
        bot.venue_ticker = types.SimpleNamespace(mid=3550.25, bid=3550.0, ask=3550.5)
        return bot

    def test_a_quote_behind_the_touch_is_held_and_at_it_is_kept(self):
        logs = []
        bot = self._bot(logs)
        self.assertTrue(bot._at_tob("b", "buy", 3550.0))     # joins the best bid
        self.assertTrue(bot._at_tob("b", "buy", 3550.2))     # improves it
        self.assertTrue(bot._at_tob("b", "buy", 3550.3))     # the MIN_TOB edge (ask - 0.2)
        self.assertFalse(bot._at_tob("b", "buy", 3549.9))    # behind the bid
        self.assertTrue(any("held off the book" in m for m in logs))
        self.assertTrue(bot._at_tob("s", "sell", 3550.5))
        self.assertTrue(bot._at_tob("s", "sell", 3550.2))    # the edge (bid + 0.2)
        self.assertFalse(bot._at_tob("s", "sell", 3550.6))   # behind the ask
        self.assertTrue(bot._at_tob("b", "buy", 3550.0))
        self.assertTrue(any("top of book again" in m for m in logs))

    def test_the_live_basis_must_be_through_the_level_too(self):
        bot = self._bot()
        # live buy basis = 3550.0 - 3474.0 = 76.0, sell basis = 3550.5 - 3474.1 = 76.4
        buy = DesiredOrder(key="b", side="buy", purpose="entry", level_index=1,
                           level=76.0, size=1.0)
        sell = DesiredOrder(key="s", side="sell", purpose="entry", level_index=1,
                            level=76.4, size=1.0)
        self.assertTrue(bot._live_basis_through(buy))
        self.assertTrue(bot._live_basis_through(sell))
        bot.venue_ticker = types.SimpleNamespace(mid=3550.35, bid=3550.2, ask=3550.5)
        self.assertFalse(bot._live_basis_through(buy))        # 76.2 > 76.0

    def test_armed_on_the_average_but_not_live_rests_nothing(self):
        pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE = True, "avg", 0.1
        bot = self._bot()
        bot.basis_avg_bid, bot.basis_avg_ask = 75.0, 80.0   # the average: armed
        buy = DesiredOrder(key="b", side="buy", purpose="entry", level_index=1,
                           level=75.5, size=1.0)
        pb.BASIS_TRIGGER_LIVE = False
        self.assertEqual(len(bot._basis_gate([buy])), 1)
        pb.BASIS_TRIGGER_LIVE = True                         # live 76.0 > 75.5
        self.assertEqual(bot._basis_gate([buy]), [])
        self.assertTrue(bot._basis_armed["b"])               # still armed on the average
        bot.venue_ticker = types.SimpleNamespace(mid=3549.6, bid=3549.4, ask=3549.8)
        self.assertEqual(len(bot._basis_gate([buy])), 1)     # live 75.4 <= 75.5


class LiveTriggerReleaseTest(TobOnlyAndLiveTriggerTest):
    """An order the live check put up stays up until the live basis is back
    inside by more than BASIS_RELEASE (GC, 2026-11-17: strictly at the level
    it was pulled and re-placed 23 times in 16 s)."""

    def test_up_when_through_held_within_the_release_off_past_it(self):
        pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE = True, "avg", 0.1
        pb.BASIS_TRIGGER_LIVE = True
        bot = self._bot()
        bot.basis_avg_bid, bot.basis_avg_ask = 75.0, 80.0
        buy = DesiredOrder(key="b", side="buy", purpose="exit", level_index=1,
                           level=75.5, size=1.0)

        def live(bid):            # live buy basis = bid - MT5 bid 3474.0
            bot.venue_ticker = types.SimpleNamespace(mid=bid + 0.25, bid=bid, ask=bid + 0.5)
            return len(bot._basis_gate([buy]))
        self.assertEqual(live(3549.55), 0)       # 75.55: not through, not up yet
        self.assertEqual(live(3549.45), 1)       # 75.45: through -> up
        self.assertEqual(live(3549.55), 1)       # 75.55: within the 0.1 release -> held
        self.assertEqual(live(3549.59), 1)       # 75.59
        self.assertEqual(live(3549.65), 0)       # 75.65: back by more than 0.1 -> off
        self.assertEqual(live(3549.55), 0)       # and needs to be through again
        self.assertEqual(live(3549.50), 1)


class LiveBasisHeartbeatTest(TobOnlyAndLiveTriggerTest):
    """The heartbeat's ``live_basis``: venue bid - ref bid / venue ask - ref
    ask whatever BASIS_MODE the average uses (the panel's chart tags)."""

    def test_bid_bid_and_ask_ask(self):
        bot = self._bot()
        bot.venue_ticker = types.SimpleNamespace(mid=3549.75, bid=3549.5, ask=3550.0)
        lb = bot._live_basis_now()
        self.assertAlmostEqual(lb["bid"], 3549.5 - bot.ref_bid)
        self.assertAlmostEqual(lb["ask"], 3550.0 - bot.ref_ask)
        bot.venue_ticker = None
        self.assertIsNone(bot._live_basis_now())


class MinTobSpreadTest(unittest.TestCase):
    """MIN_TOB_SPREAD: a maker quote keeps at least that PRICE distance from
    the opposite top of book (a sell from the best bid, a buy from the best
    ask), rounded up to the tick; None keeps the one-tick clamp."""

    def setUp(self):
        self._orig = (pb.MIN_TOB_SPREAD, pb.HEDGE_RATIO)
        pb.HEDGE_RATIO = 1.0

    def tearDown(self):
        pb.MIN_TOB_SPREAD, pb.HEDGE_RATIO = self._orig

    def _bot(self):
        bot = make_bot()
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 3474.0, 3474.0, 3474.0
        # the book: best bid 3550.0, best ask 3550.5
        bot.venue_ticker = types.SimpleNamespace(mid=3550.25, bid=3550.0, ask=3550.5)
        return bot

    def test_a_sell_through_the_bid_rests_the_distance_above_it(self):
        bot = self._bot()
        # a sell level priced at 3500 (MT5 ask 3474 + 26): through the bid
        pb.MIN_TOB_SPREAD = None
        self.assertAlmostEqual(bot._maker_price("sell", 26.0), 3550.1)   # one tick
        pb.MIN_TOB_SPREAD = 0.2
        self.assertAlmostEqual(bot._maker_price("sell", 26.0), 3550.2)
        pb.MIN_TOB_SPREAD = 0.15                                          # up to the tick
        self.assertAlmostEqual(bot._maker_price("sell", 26.0), 3550.2)
        pb.MIN_TOB_SPREAD = 0.0                                           # never < a tick
        self.assertAlmostEqual(bot._maker_price("sell", 26.0), 3550.1)

    def test_a_buy_through_the_ask_rests_the_distance_below_it(self):
        bot = self._bot()
        pb.MIN_TOB_SPREAD = 0.2
        # a buy level priced at 3600 (MT5 bid 3474 + 126): through the ask
        self.assertAlmostEqual(bot._maker_price("buy", 126.0), 3550.3)

    def test_a_level_already_further_away_is_left_where_it_is(self):
        bot = self._bot()
        pb.MIN_TOB_SPREAD = 0.2
        self.assertAlmostEqual(bot._maker_price("sell", 77.0), 3551.0)    # above the ask
        self.assertAlmostEqual(bot._maker_price("buy", 75.0), 3549.0)     # below the bid


class TakerOrderTest(unittest.TestCase):
    """ALLOW_TAKER_ENTRY / ALLOW_TAKER_EXIT: an allowed order is a plain limit
    AT its level (never clamped into the book, never past the level), placed
    without post-only, and re-priced by cancel/replace — never amended."""

    def setUp(self):
        self._orig = (pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT, pb.LIVE_TRADING,
                      pb.HEDGE_RATIO)
        pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT = True, False
        pb.HEDGE_RATIO = 1.0

    def tearDown(self):
        (pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT, pb.LIVE_TRADING,
         pb.HEDGE_RATIO) = self._orig

    def _bot(self, logs=None):
        bot = make_bot(logs)
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4450.0, 4450.2, 4450.1
        bot.venue_ticker = types.SimpleNamespace(mid=4450.0, bid=4449.9, ask=4450.1)
        return bot

    def test_only_the_allowed_purpose_may_take_and_never_the_derisk_exit(self):
        bot = self._bot()
        mk = lambda purpose, key="k": DesiredOrder(key=key, side="buy", purpose=purpose,
                                                   level_index=1, level=0.0, size=1.0)
        self.assertTrue(bot._taker_allowed(mk("entry")))
        self.assertFalse(bot._taker_allowed(mk("exit")))
        pb.ALLOW_TAKER_EXIT = True
        self.assertTrue(bot._taker_allowed(mk("exit")))
        self.assertFalse(bot._taker_allowed(mk("exit", key=pb.RISK_FLAT_KEY)))

    def test_a_taker_price_sits_at_the_level_through_the_book(self):
        bot = self._bot()
        # a buy level 0.5 above the MT5 bid is THROUGH the venue ask (4450.1)
        self.assertAlmostEqual(bot._taker_price("buy", 0.5), 4450.5)     # takes
        self.assertAlmostEqual(bot._maker_price("buy", 0.5), 4450.0)     # clamped
        # rounded on the safe side of the level: never pay above / sell below it
        self.assertAlmostEqual(bot._taker_price("buy", 0.57), 4450.5)
        self.assertAlmostEqual(bot._taker_price("sell", -0.27), 4450.0)  # 4449.93 -> up
        self.assertAlmostEqual(bot._taker_price("sell", -0.5), 4449.7)   # through the bid

    def test_a_taker_order_is_placed_without_post_only(self):
        pb.LIVE_TRADING = True
        bot = self._bot()
        bot.venue = StubVenue(StubExchange())
        t = {"side": "sell", "purpose": "exit", "level_index": 1, "level": 0.5,
             "price": 4450.0, "amount": 1.0}
        bot._place("x-exit", {**t, "taker": True})
        self.assertNotIn("postOnly", bot.venue.placed[0]["params"])
        self.assertTrue(bot.orders["x-exit"].taker)
        bot._place("m-exit", t)                              # the default: maker
        self.assertTrue(bot.venue.placed[1]["params"].get("postOnly"))
        self.assertFalse(bot.orders["m-exit"].taker)

    def _sync(self, taker_entry: bool, side="buy", rest_price=4440.0, rest_amount=1.0,
              book=(4449.9, 4450.1), wanted=True, logs=None):
        pb.LIVE_TRADING, pb.ALLOW_TAKER_ENTRY = True, taker_entry
        bot = self._bot(logs)
        bot.venue_ticker = types.SimpleNamespace(mid=sum(book) / 2, bid=book[0], ask=book[1])
        bot._ops_tokens, bot._ops_refill_t = 100.0, time.time()
        bot._clip_units = lambda: 1.0            # a strategy's (abstract in the engine)
        calls = []
        level = -0.5 if side == "buy" else 0.5
        bot._desired_orders = lambda: ([DesiredOrder(key="e", side=side, purpose="entry",
                                                     level_index=1, level=level, size=1.0)]
                                       if wanted else [])
        bot._amend = lambda rec, t: calls.append("amend") or "amended"
        bot._settle = lambda key, **k: (calls.append(k.get("reason") or "replace"),
                                        bot.orders.pop(key, None))
        bot._place = lambda key, t: calls.append(("place", t["taker"]))
        bot.orders["e"] = OrderRec(key="e", side=side, purpose="entry", level_index=1,
                                   level=level, order_id="o1", price=rest_price,
                                   amount=rest_amount, taker=taker_entry)
        bot._sync_quotes()                                   # the target moved: re-price
        return calls

    def test_a_taker_order_is_repriced_by_replace_never_amended(self):
        self.assertEqual(self._sync(taker_entry=True), ["requote", ("place", True)])
        self.assertEqual(self._sync(taker_entry=False), ["amend"])      # maker: as before

    # a taker order that crosses the top of book is about to fill: it is not
    # pulled to re-price (2026-09-28, xyz:EUR: a sell at the 1.1368 bid was
    # replaced at 1.1369 three seconds later, unfilled)
    def test_a_crossing_taker_order_is_held_not_repriced(self):
        logs = []
        # a buy at the ask, a buy through it, a sell at the bid, a sell through it
        for side, price in (("buy", 4450.1), ("buy", 4450.3), ("sell", 4449.9),
                            ("sell", 4449.5)):
            self.assertEqual(self._sync(True, side=side, rest_price=price, logs=logs), [],
                             (side, price))
        self.assertTrue(any("crosses the top of book" in m for m in logs), logs)

    def test_one_tick_short_of_the_book_is_repriced_as_before(self):
        # a buy resting at the bid (not crossing) and a sell at the ask
        self.assertEqual(self._sync(True, side="buy", rest_price=4449.9),
                         ["requote", ("place", True)])
        self.assertEqual(self._sync(True, side="sell", rest_price=4450.1),
                         ["requote", ("place", True)])

    def test_a_crossing_order_still_follows_a_size_change_and_a_signal_off(self):
        # the cap or a fill changed the size: replaced, never overrun
        self.assertEqual(self._sync(True, rest_price=4450.3, rest_amount=3.0),
                         ["requote", ("place", True)])
        # the signal went off: cancelled, crossing or not
        self.assertEqual(self._sync(True, rest_price=4450.3, wanted=False), ["signal off"])

    def test_the_requote_threshold_still_paces_a_taker_order(self):
        # REQUOTE_MIN_MOVE (the panel's "Re-quote threshold") runs first, for
        # every order: a non-crossing taker buy resting at 4449.9 whose target
        # is 4449.5 (a 0.4 move) waits for a 0.5 threshold, moves under 0.3
        orig = pb.REQUOTE_MIN_MOVE
        try:
            pb.REQUOTE_MIN_MOVE = 0.5
            self.assertEqual(self._sync(True, rest_price=4449.9), [])
            pb.REQUOTE_MIN_MOVE = 0.3
            self.assertEqual(self._sync(True, rest_price=4449.9),
                             ["requote", ("place", True)])
            # and a crossing order is held whatever the threshold says
            pb.REQUOTE_MIN_MOVE = 0.3
            self.assertEqual(self._sync(True, rest_price=4450.3), [])
        finally:
            pb.REQUOTE_MIN_MOVE = orig

    def test_a_maker_order_is_not_held(self):
        # post-only orders cannot cross; the rule is the taker's alone
        self.assertEqual(self._sync(False, rest_price=4450.3), ["amend"])


class HedgeGateTest(unittest.TestCase):
    """A hedge gate (HEDGE_THRESHOLD_UNITS / RECONCILE_TOLERANCE_UNITS) worth
    many MT5 lots is refused at startup. 2026-09-28, xyz:JP225: the
    gold-sized default of 1 unit was 157 JP225 lots (~$65k), and a +0.0184
    fill (~$1.2k) went unhedged with nothing logged as an error."""

    JP225_LOT = 1 / 157.548          # venue units one JP225 lot hedges

    def v(self, value, lot, unit_value=None):
        return pb.hedge_gate_verdict("HEDGE_THRESHOLD_UNITS", value, lot, unit_value,
                                     "XYZ-JP225", "USDC")

    def test_the_jp225_default_is_refused_with_the_dollars_and_a_value(self):
        msg = self.v(1.0, self.JP225_LOT, 65500.0)
        self.assertIsNotNone(msg)
        self.assertIn("158 broker min lots", msg)
        self.assertIn("65,500 USDC", msg)
        self.assertIn("just under it (e.g. 0.00508)", msg)

    def test_markets_where_one_unit_is_small_pass(self):
        self.assertIsNone(self.v(0.005, self.JP225_LOT))      # the fix
        self.assertIsNone(self.v(1.0, 1.0))                    # gold: 1 oz = one lot
        self.assertIsNone(self.v(1.0, 1000.0))                 # xyz:EUR
        self.assertIsNone(self.v(1.0, 6.36))                   # xyz:JPY
        self.assertIsNone(self.v(2.0, 1.0))                    # exactly the limit
        self.assertIsNotNone(self.v(2.01, 1.0))
        self.assertIsNone(self.v(1.0, 0.0))                    # no lot size: not judged

    def test_a_gate_under_the_venue_step_passes(self):
        """Mini-DAX: one contract = 5 units, a DE40 lot 0.1 unit — every fill is
        at least the 1-unit gate, so nothing can sit unhedged under it."""
        def v(value, step):
            return pb.hedge_gate_verdict("HEDGE_THRESHOLD_UNITS", value, 0.1,
                                         venue_step_units=step)
        self.assertIsNone(v(1.0, 5.0))
        self.assertIsNone(v(5.0, 5.0))                         # exactly one contract
        self.assertIsNotNone(v(6.0, 5.0))                      # above it: warned
        self.assertIsNotNone(v(1.0, 0.001))                    # crypto step: warned
        self.assertIsNotNone(v(1.0, None))                     # step unknown: warned

    def test_startup_warns_and_starts(self):
        """A warning (log + the report), never a refusal: the operator decides."""
        orig = (pb.HEDGE_THRESHOLD_UNITS, pb.RECONCILE_TOLERANCE_UNITS,
                pb.POSITION_RECONCILE_TOLERANCE_UNITS)
        try:
            bot = make_bot()
            bot.mt5 = types.SimpleNamespace(
                get_ticker=lambda s: types.SimpleNamespace(bid=65498.0, ask=65502.0))
            pb.HEDGE_THRESHOLD_UNITS, pb.RECONCILE_TOLERANCE_UNITS = 0.005, 1.0
            pb.POSITION_RECONCILE_TOLERANCE_UNITS = 0.5     # the old default: warned too
            bot._check_hedge_thresholds(self.JP225_LOT)        # no raise
            self.assertEqual(len(bot.hedge_gate_warnings), 2)
            self.assertIn("RECONCILE_TOLERANCE_UNITS", bot.hedge_gate_warnings[0])
            self.assertIn("POSITION_RECONCILE_TOLERANCE_UNITS", bot.hedge_gate_warnings[1])
            pb.POSITION_RECONCILE_TOLERANCE_UNITS = 0.003
            self.assertNotIn("refusing", bot.hedge_gate_warnings[0])
            self.assertAlmostEqual(bot.mt5_min_lot_units, self.JP225_LOT)
            pb.RECONCILE_TOLERANCE_UNITS = 0.005
            bot._check_hedge_thresholds(self.JP225_LOT)        # both fixed: no warning
            self.assertEqual(bot.hedge_gate_warnings, [])
            # no MT5 price: still warned, just without the dollar figure
            bot.mt5 = types.SimpleNamespace(get_ticker=lambda s: (_ for _ in ()).throw(
                ConnectionError("terminal not answering")))
            pb.HEDGE_THRESHOLD_UNITS = 1.0
            bot._check_hedge_thresholds(self.JP225_LOT)
            self.assertIn("HEDGE_THRESHOLD_UNITS", bot.hedge_gate_warnings[0])
        finally:
            (pb.HEDGE_THRESHOLD_UNITS, pb.RECONCILE_TOLERANCE_UNITS,
             pb.POSITION_RECONCILE_TOLERANCE_UNITS) = orig


class UnhedgedAlarmTest(unittest.TestCase):
    """MAX_UNHEDGED_S out of parity raises the alarm (2026-11-04: a member's
    every hedge refused for 2 h, nothing louder than a log line); a read in
    tolerance clears it. It changes no trading."""

    def setUp(self):
        self._orig = (pb.LIVE_TRADING, pb.MAX_UNHEDGED_S, pb.RECONCILE_TOLERANCE_UNITS)
        pb.LIVE_TRADING, pb.MAX_UNHEDGED_S, pb.RECONCILE_TOLERANCE_UNITS = True, 300.0, 1.0

    def tearDown(self):
        pb.LIVE_TRADING, pb.MAX_UNHEDGED_S, pb.RECONCILE_TOLERANCE_UNITS = self._orig

    def _bot(self):
        logs = []
        bot = make_bot(logs)
        bot.hedge_halt, bot.last_error = None, None
        bot.unhedged_since = bot.unhedged_drift = bot.unhedged_alarm = None
        bot.hedge_refusal = {"error": "order rejected: invalid argument (-2, 'Invalid "
                                      "\"comment\" argument')"}
        return bot, logs

    def test_the_alarm_after_max_unhedged_s_and_cleared_by_parity(self):
        bot, logs = self._bot()
        bot._note_parity(-500.0, 1000.0)
        bot._unhedged_watch(1000.0 + 299.0)
        self.assertIsNone(bot.unhedged_alarm)
        bot._note_parity(-500.0, 1000.0 + 200.0)         # still out: the clock keeps running
        bot._unhedged_watch(1000.0 + 300.0)
        self.assertIn("UNHEDGED for 5 min", bot.unhedged_alarm)
        self.assertIn("comment", bot.unhedged_alarm)     # says why
        self.assertEqual(bot.last_error, bot.unhedged_alarm)
        self.assertEqual(sum("ERROR: UNHEDGED" in m for m in logs), 1)
        bot._unhedged_watch(1000.0 + 900.0)              # once per episode
        self.assertEqual(sum("ERROR: UNHEDGED" in m for m in logs), 1)
        bot._note_parity(0.2, 1000.0 + 1000.0)           # in tolerance
        self.assertIsNone(bot.unhedged_alarm)
        self.assertIsNone(bot.unhedged_since)
        self.assertTrue(any("alarm cleared" in m for m in logs), logs)

    def test_off_and_dry_run(self):
        bot, logs = self._bot()
        pb.MAX_UNHEDGED_S = 0.0
        bot._note_parity(-500.0, 0.0)
        bot._unhedged_watch(10_000.0)
        self.assertIsNone(bot.unhedged_alarm)
        pb.MAX_UNHEDGED_S, pb.LIVE_TRADING = 300.0, False
        bot, logs = self._bot()
        bot._note_parity(-500.0, 0.0)
        self.assertIsNone(bot.unhedged_since)


class HedgeCommentTest(unittest.TestCase):
    """The MT5 hedge's comment names the market as well as the strategy
    type: every grid wrote "hedge grid" before, so three projects' hedges on
    one terminal (xyz:EUR, xyz:JPY, xyz:JP225 — 2026-09-28) looked alike."""

    def setUp(self):
        self._orig = (pb.SYMBOL_VENUE, pb.MT5_COMMENT)

    def tearDown(self):
        pb.SYMBOL_VENUE, pb.MT5_COMMENT = self._orig

    def comment(self, symbol, key="grid", explicit=""):
        pb.SYMBOL_VENUE, pb.MT5_COMMENT = symbol, explicit
        bot = make_bot()
        bot.STRATEGY_KEY = key
        return bot.hedge_comment

    def test_the_default_names_the_market_and_the_type(self):
        self.assertEqual(self.comment("XYZ-EUR/USDC:USDC"), "hedge XYZ-EUR grid")
        self.assertEqual(self.comment("XYZ-JP225/USDC:USDC"), "hedge XYZ-JP225 grid")
        self.assertEqual(self.comment("XAUT/USD:USD", "bollinger"), "hedge XAUT boll")

    def test_an_explicit_comment_wins_and_everything_fits_mt5(self):
        self.assertEqual(self.comment("XYZ-EUR/USDC:USDC", explicit="eur desk"), "eur desk")
        # the longest default: was 32 characters, cut to 31, refused (2026-11-04)
        self.assertEqual(self.comment("XYZ-SP500/USDC:USDC", "fixed_entry_exit"),
                         "hedge XYZ-SP500 fee")
        self.assertEqual(self.comment("XYZ-SP500/USDC:USDC", "grid_futures"),
                         "hedge XYZ-SP500 gridf")
        self.assertEqual(len(self.comment("XYZ-EUR/USDC:USDC", explicit="x" * 40)),
                         pb.MT5_COMMENT_MAX)
        for key in ("grid", "grid_futures", "bollinger", "fixed", "fixed_entry_exit"):
            self.assertLessEqual(len(self.comment("XYZ-JP225/USDC:USDC", key)),
                                 pb.MT5_COMMENT_MAX, key)
        self.assertEqual(self.comment("", "grid"), "hedge grid")   # no symbol: as before

    def test_none_sends_no_comment_and_empty_keeps_the_default(self):
        self.assertEqual(self.comment("XYZ-EUR/USDC:USDC", explicit=None), "")
        self.assertEqual(self.comment("XYZ-EUR/USDC:USDC", explicit=""), "hedge XYZ-EUR grid")


class QuoteCommentTest(unittest.TestCase):
    """An MT5 quote leg's order comment, per strategy: MT5_QUOTE_COMMENT,
    else the connector option, else "quote <market> <key>"."""

    def setUp(self):
        self._orig = (pb.SYMBOL_VENUE, pb.MT5_QUOTE_COMMENT, pb.VENUE_CLIENT_OPTIONS)

    def tearDown(self):
        pb.SYMBOL_VENUE, pb.MT5_QUOTE_COMMENT, pb.VENUE_CLIENT_OPTIONS = self._orig

    def comment(self, explicit="", option=None):
        pb.SYMBOL_VENUE, pb.MT5_QUOTE_COMMENT = "XAUUSD247.i", explicit
        pb.VENUE_CLIENT_OPTIONS = {"comment": option} if option else {}
        bot = make_bot()
        bot.STRATEGY_KEY = "grid"
        return bot.quote_comment

    def test_setting_then_option_then_default(self):
        self.assertEqual(self.comment(), "quote XAUUSD247.i grid")
        self.assertEqual(self.comment(option="bb desk"), "bb desk")
        self.assertEqual(self.comment("gold q", option="bb desk"), "gold q")
        self.assertEqual(len(self.comment("x" * 40)), pb.MT5_COMMENT_MAX)

    def test_none_sends_no_comment_over_the_option(self):
        self.assertEqual(self.comment(None), "")
        self.assertEqual(self.comment(None, option="bb desk"), "")


class PlaceTest(unittest.TestCase):
    def setUp(self):
        self._live = (pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY)
        pb.LIVE_TRADING = True     # exercise the real place path against stubs
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = None, 1.0

    def tearDown(self):
        pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = self._live

    def _t(self, purpose, side="sell", amount=1.0, price=4450.0):
        return {"side": side, "purpose": purpose, "level_index": 1, "level": 0.5,
                "price": price, "amount": amount}

    def test_exit_is_reduce_only_and_post_only(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        bot._place("boll-exit", self._t("exit"))
        p = bot.venue.placed[0]["params"]
        self.assertTrue(p.get("postOnly"))
        self.assertTrue(p.get("reduceOnly"))
        self.assertIn("boll-exit", bot.orders)
        self.assertEqual(bot.counters["quotes_placed"], 1)

    def test_entry_is_post_only_not_reduce_only_and_placed_whole(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=100.0)
        bot._venue_margin_t = 1e12                    # margin "fresh": no refetch
        # LEVERAGE None: the market's IM rate, 4450 x 2 % = 89 USD <= 100
        bot._place("boll-entry", self._t("entry", side="buy"))
        placed = bot.venue.placed[0]
        self.assertFalse(placed["params"].get("reduceOnly", False))
        self.assertTrue(placed["params"].get("postOnly"))
        self.assertAlmostEqual(placed["amount"], 1.0)          # never shrunk
        # cached margin decremented by what the check counted, until the refetch
        self.assertAlmostEqual(bot.venue.available_margin, 11.0)

    def test_entry_blocked_when_notional_over_leverage_exceeds_available(self):
        """The sample project's rule: notional / leverage > available -> the
        whole entry is blocked (not shrunk); exits still go."""
        logs = []
        bot = make_bot(logs)
        pb.LEVERAGE = 10                               # 4450 / 10 = 445 USD needed
        bot.venue = StubVenue(StubExchange(), available_margin=444.0)
        bot._venue_margin_t = 1e12
        bot._place("boll-entry", self._t("entry", side="buy"))
        self.assertEqual(bot.venue.placed, [])
        self.assertTrue(any("needs 445.00" in m and "444.00 available" in m for m in logs))
        bot._place("boll-exit", self._t("exit"))
        self.assertEqual(len(bot.venue.placed), 1)
        bot.venue.available_margin = 445.0             # exactly enough: placed
        bot._place("boll-entry", self._t("entry", side="buy"))
        self.assertAlmostEqual(bot.venue.placed[-1]["amount"], 1.0)

    def test_the_safety_factor_multiplies_the_margin_needed(self):
        bot = make_bot([])
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = 10, 2.0  # 445 x 2 = 890 needed
        bot.venue = StubVenue(StubExchange(), available_margin=800.0)
        bot._venue_margin_t = 1e12
        bot._place("boll-entry", self._t("entry", side="buy"))
        self.assertEqual(bot.venue.placed, [])

    def test_strategies_sharing_an_account_block_each_other(self):
        """The available margin is the ACCOUNT's: what one placement uses is
        gone for the next one in the same pass (and for the other strategies
        at their next read)."""
        bot = make_bot([])
        pb.LEVERAGE = 10
        bot.venue = StubVenue(StubExchange(), available_margin=900.0)
        bot._venue_margin_t = 1e12
        bot._place("e1", self._t("entry", side="buy"))
        bot._place("e2", self._t("entry", side="buy", price=4449.0))
        bot._place("e3", self._t("entry", side="buy", price=4448.0))
        self.assertEqual(len(bot.venue.placed), 2)     # 445 + 444.9 used, 10.1 left

    def test_unknown_margin_lets_the_venue_judge(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=None)
        bot._venue_margin_t = 1e12
        bot._place("boll-entry", self._t("entry", side="buy"))
        self.assertAlmostEqual(bot.venue.placed[0]["amount"], 1.0)

    def test_margin_read_failure_blocks_the_entry(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        bot._margin_want = True                        # an entry found it stale
        bot._read_venue_margin = lambda: (_ for _ in ()).throw(RuntimeError("apiLimitExceeded"))
        bot._refresh_place_margin(time.time())         # the slow tick's re-read fails
        bot._place("boll-entry", self._t("entry", side="buy"))
        self.assertEqual(bot.venue.placed, [])
        # exits never need margin: they go through untouched
        bot._place("boll-exit", self._t("exit"))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_an_insufficient_margin_rejection_pauses_entries(self):
        """The pre-place check passed but the venue refused: no entry for
        MARGIN_REJECT_PAUSE_S, exits untouched, entries back after it."""
        logs = []
        bot = make_bot(logs)
        bot.venue = StubVenue(StubExchange(), available_margin=None)
        bot._venue_margin_t = 1e12
        ok_place = bot.venue.place_limit

        def refuse(*a, **k):
            raise RuntimeError("ClOrdID x : EGeneral:Other:INSUFFICIENT_MARGIN")
        bot.venue.place_limit = refuse
        bot._place("e1", self._t("entry", side="buy"))
        self.assertTrue(any("entries paused 60 s" in m for m in logs))
        bot.venue.place_limit = ok_place
        bot._place("e1", self._t("entry", side="buy"))
        self.assertEqual(bot.venue.placed, [])         # paused: not even sent
        bot._place("x1", self._t("exit"))
        self.assertEqual(len(bot.venue.placed), 1)     # exits keep going
        bot._entry_pause_until = 0.0                   # the 60 s are over
        bot._venue_margin_t = 1e12
        bot._bal_dirty = False                         # (the rejection marked it stale)
        bot._place("e1", self._t("entry", side="buy"))
        self.assertEqual(len(bot.venue.placed), 2)
        self.assertTrue(any("entries resumed" in m for m in logs))

    def test_an_exit_rejection_does_not_pause_entries(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=None)
        bot._venue_margin_t = 1e12
        bot.venue.place_limit = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("INSUFFICIENT_MARGIN"))
        bot._place("x1", self._t("exit"))
        self.assertEqual(bot._entry_pause_until, 0.0)


class PreplaceHedgeCheckTest(unittest.TestCase):
    """2026-10-26: a member's bot filled an entry on Hyperliquid that MT5's
    volume limit then refused to hedge — one-legged until reset. The order
    is now checked against the hedge BEFORE it is sent."""

    def setUp(self):
        self._live = (pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY)
        pb.LIVE_TRADING = True
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = None, 1.0

    def tearDown(self):
        pb.LIVE_TRADING, pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = self._live

    def _t(self, purpose="entry", side="buy", amount=1.0):
        return {"side": side, "purpose": purpose, "level_index": 1, "level": 0.5,
                "price": 4450.0, "amount": amount}

    def _bot(self, logs, limit=1.0, foreign=(0.0, 0.0), position=0.0):
        """1 lot hedges 1 unit; MT5 allows ``limit`` lots per direction."""
        bot = make_bot(logs)
        bot.venue = StubVenue(StubExchange(), available_margin=1e9)
        bot._venue_margin_t = 1e12
        bot.contract_size = 1.0
        bot.volume_limit = limit
        bot.venue_pos_units = position
        bot.mt5_foreign = pb.Mt5Book(*foreign)
        bot._mt5_foreign_t = time.time()
        return bot

    def test_an_entry_within_the_limit_goes_out(self):
        bot = self._bot([], limit=1.0)
        bot._place("e1", self._t(amount=1.0))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_an_entry_whose_hedge_passes_the_limit_is_not_sent(self):
        logs = []
        bot = self._bot(logs, limit=1.0, position=0.5)     # hedge short 0.5 lot
        bot._place("e1", self._t(amount=0.6))               # -> short 1.1 lot
        self.assertEqual(bot.venue.placed, [])
        self.assertTrue(any("volume limit of 1 lot" in m for m in logs), logs)

    def test_entries_already_resting_on_the_side_count(self):
        bot = self._bot([], limit=1.0)
        bot.orders["e0"] = resting("e0", amount=0.7, side="buy", purpose="entry")
        bot._place("e1", self._t(amount=0.4))
        self.assertEqual(bot.venue.placed, [])
        bot._place("e1", self._t(amount=0.3))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_other_magics_share_the_limit_on_a_hedging_account(self):
        bot = self._bot([], limit=1.0, foreign=(0.0, 0.8))  # 0.8 lot short elsewhere
        bot._place("e1", self._t(side="buy", amount=0.3))   # our hedge: short
        self.assertEqual(bot.venue.placed, [])
        bot._place("e2", self._t(side="sell", amount=0.9))  # our hedge: long, its own side
        self.assertEqual(len(bot.venue.placed), 1)

    def test_a_netting_account_counts_the_net(self):
        bot = self._bot([], limit=1.0, foreign=(0.8, 0.0))
        bot.mt5_netting = True
        bot._place("e1", self._t(side="buy", amount=1.5))   # net 0.8 - 1.5 = -0.7
        self.assertEqual(len(bot.venue.placed), 1)

    def test_exits_pass_at_any_limit(self):
        bot = self._bot([], limit=1.0, position=5.0)
        bot._place("x1", self._t(purpose="exit", side="sell", amount=1.0))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_no_limit_means_no_check(self):
        bot = self._bot([], limit=0.0)
        bot.mt5_foreign = None
        bot._place("e1", self._t(amount=50.0))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_an_unread_or_stale_mt5_book_holds_entries(self):
        bot = self._bot([], limit=1.0)
        bot._mt5_foreign_err = "TimeoutError: no answer"
        bot._place("e1", self._t(amount=0.1))
        self.assertEqual(bot.venue.placed, [])
        bot._mt5_foreign_err, bot._mt5_foreign_t = None, time.time() - 60
        bot._place("e1", self._t(amount=0.1))
        self.assertEqual(bot.venue.placed, [])

    def test_the_venue_max_order_is_respected(self):
        bot = self._bot([], limit=0.0)
        bot.venue.amount_max = 2.0
        bot._place("e1", self._t(amount=2.5))
        self.assertEqual(bot.venue.placed, [])
        bot._place("e1", self._t(amount=2.0))
        self.assertEqual(len(bot.venue.placed), 1)

    def test_mt5_down_holds_every_order_and_a_stale_verdict_is_refreshed(self):
        logs = []
        bot = self._bot(logs, limit=0.0)
        bot._mt5_health_t = 0.0                           # older than the max age
        bot._retire_all_quotes = lambda why: None
        bot._fresh_target = lambda key, t: t              # pricing is not under test
        bot.mt5 = types.SimpleNamespace(health=lambda: {
            "ok": False, "reachable": True, "reasons": ["Algo Trading is disabled"]})
        bot._place("x1", self._t(purpose="exit", side="sell"))
        self.assertEqual(bot.venue.placed, [])
        self.assertTrue(any("MT5 cannot hedge (Algo Trading is disabled)" in m
                            for m in logs), logs)

    def test_resting_entries_past_a_limit_taken_since_are_cancelled(self):
        logs = []
        bot = self._bot(logs, limit=1.0)
        bot.orders["e0"] = resting("e0", amount=0.7, side="buy", purpose="entry")
        bot.orders["x0"] = resting("x0", amount=0.7, side="sell", purpose="exit")
        settled = []
        bot._settle = lambda k, cancel_first, reason, defer_read=False: settled.append(k)
        other = types.SimpleNamespace(raw={"magic": 999}, size=0.5,
                                      side=pb.PositionSide.SHORT, entry_price=1.0)
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: [other])
        bot._refresh_mt5_foreign(time.time(), force=True)
        self.assertEqual(settled, ["e0"])                 # 0.5 + 0.7 > 1; the exit stays
        self.assertAlmostEqual(bot.mt5_foreign.foreign_short, 0.5)


class PlaceMarginOffThePathTest(unittest.TestCase):
    """The pre-place margin check never reads the venue itself (a REST
    round trip between pricing an entry and sending it); a stale figure is
    re-read on the slow tick, and cancels credit back what placements
    debited so the cached figure does not drift down between reads."""

    def setUp(self):
        self._live = (pb.LIVE_TRADING, pb.LEVERAGE)
        pb.LIVE_TRADING, pb.LEVERAGE = True, 10

    def tearDown(self):
        pb.LIVE_TRADING, pb.LEVERAGE = self._live

    def _t(self, price=4450.0):
        return {"side": "buy", "purpose": "entry", "level_index": 1, "level": -0.5,
                "price": price, "amount": 1.0}

    def test_a_stale_figure_places_on_the_cache_and_asks_the_tick(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=1000.0)
        reads = []
        bot._read_venue_margin = lambda: reads.append(1)
        bot._venue_margin_t = 0.0                      # stale
        bot._place("e1", self._t())
        self.assertEqual(len(bot.venue.placed), 1)     # placed on the cached figure
        self.assertEqual(reads, [])                    # no read in front of the order
        self.assertTrue(bot._margin_want)
        bot._refresh_place_margin(time.time())         # the slow tick reads it
        self.assertEqual(reads, [1])

    def test_a_fresh_figure_asks_for_nothing(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=1000.0)
        bot._bal_dirty = False
        bot._venue_margin_t = time.time()
        bot._place("e1", self._t())
        self.assertFalse(bot._margin_want)

    def test_a_successful_read_unblocks_entries(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=1000.0)
        bot._margin_read_error = "apiLimitExceeded"
        bot._place("e1", self._t())
        self.assertEqual(bot.venue.placed, [])
        bot._recompute_dyn_cap = lambda t: None
        bot.venue.maintenance_margin = None
        bot._read_venue_margin()                       # the real one, on the stub
        self.assertIsNone(bot._margin_read_error)
        bot._place("e1", self._t())
        self.assertEqual(len(bot.venue.placed), 1)

    def test_cancel_replace_cycles_do_not_wear_the_cached_margin_down(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=1000.0,
                              order=StubOrder(0.0, status=OrderStatus.CANCELED))
        bot._venue_margin_t = time.time()
        for i in range(10):                            # 445 USD each at 10x
            bot._place("e1", self._t(price=4450.0 + i))
            bot._settle("e1", cancel_first=True, reason="requote", defer_read=True)
        self.assertEqual(len(bot.venue.placed), 10)    # never blocked
        self.assertAlmostEqual(bot.venue.available_margin, 1000.0)

    def test_an_exit_cancel_credits_nothing(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(), available_margin=500.0,
                              order=StubOrder(0.0, status=OrderStatus.CANCELED))
        rec = resting(side="sell", purpose="exit")
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        self.assertAlmostEqual(bot.venue.available_margin, 500.0)


class PhaseTest(unittest.TestCase):
    def test_failing_phase_records_and_continues(self):
        bot = make_bot([])
        ran = []

        def boom():
            raise RuntimeError("apiLimitExceeded")

        bot._phase("poll_orders", boom)
        bot._phase("reconcile", lambda: ran.append("reconcile"))
        self.assertIn("poll_orders", bot.phase_errors)
        self.assertEqual(ran, ["reconcile"])
        self.assertIn("poll_orders", bot.last_error)

    def test_clean_phase_clears_prior_error(self):
        bot = make_bot([])
        bot._phase("reconcile", lambda: (_ for _ in ()).throw(ValueError("x")))
        self.assertIn("reconcile", bot.phase_errors)
        bot._phase("reconcile", lambda: None)
        self.assertNotIn("reconcile", bot.phase_errors)


class PositionReconcileTest(unittest.TestCase):
    def test_no_venue_read_yet_is_a_noop(self):
        bot = make_bot([])
        bot.venue_pos_units = None
        bot.pos_units = -5.0
        bot._reconcile_position(1000.0, force=True)
        self.assertFalse(bot.position_diverged)     # can't judge without venue truth
        self.assertEqual(bot.pos_units, -5.0)

    def test_negative_venue_position_is_legitimate_on_a_perp(self):
        bot = make_bot([])
        bot.venue_pos_units = -1.0                      # short 1 units on the venue
        bot.pos_units = -1.0
        bot._reconcile_position(1000.0, force=True)
        self.assertFalse(bot.position_diverged)     # no "negative" alarm here

    def test_divergence_is_flagged_and_resynced_to_the_venue(self):
        logs = []
        bot = make_bot(logs)
        bot.venue_pos_units = -1.0
        bot.pos_units = 0.4                            # tracked drifted by 1.4
        bot._reconcile_position(1000.0, force=True)
        self.assertTrue(bot.position_diverged)       # gated
        self.assertAlmostEqual(bot.pos_units, -1.0)     # resynced to the venue
        self.assertEqual(bot.counters["pos_resyncs"], 1)
        self.assertAlmostEqual(bot.pos_divergence_units, 1.4)
        self.assertTrue(any("diverged" in m for m in logs))

    def test_a_gap_under_the_tolerance_is_resynced_at_startup(self):
        """2026-12-09, USDJPY: a +0.01 dust position closed by hand while the
        bot was down stayed +0.01 tracked across the restart (both venues
        flat): 0.01 is far under half an IC min lot, the reconcile
        tolerance. At startup, with nothing of the bot resting, the venue's
        figure is taken down to half a size step."""
        live = pb.LIVE_TRADING
        pb.LIVE_TRADING = True
        try:
            logs = []
            bot = make_bot(logs)
            bot.venue.amount_step = 0.01
            bot.venue_pos_units = 0.0
            bot.pos_units = 0.01
            bot._reconcile_position(1000.0, force=True)
            self.assertAlmostEqual(bot.pos_units, 0.01)      # in tolerance: kept
            bot._resync_tracked_at_start()
            self.assertAlmostEqual(bot.pos_units, 0.0)
            self.assertTrue(any("traded while the bot was down" in m for m in logs))
            # rounding (under half a step) is left alone, and so is a start
            # with an order of the bot's still on the book
            bot.pos_units = 0.004
            bot._resync_tracked_at_start()
            self.assertAlmostEqual(bot.pos_units, 0.004)
            bot.pos_units = 0.01
            bot.orders["grid-exit-L1"] = resting(amount=0.07, booked=0.0)
            bot._resync_tracked_at_start()
            self.assertAlmostEqual(bot.pos_units, 0.01)
        finally:
            pb.LIVE_TRADING = live

    def test_in_tolerance_clears_gate_and_resumes(self):
        logs = []
        bot = make_bot(logs)
        bot.position_diverged = True
        bot.venue_pos_units = 1.0
        bot.pos_units = 1.0
        bot._reconcile_position(2000.0, force=True)
        self.assertFalse(bot.position_diverged)
        self.assertEqual(bot.counters["pos_resyncs"], 0)
        self.assertTrue(any("back in sync" in m for m in logs))

    def test_a_liquidation_closes_the_mt5_hedge_within_a_minute_not_fifteen(self):
        """IBKR liquidates the long: no fill of this bot arrives (TWS sends
        an API client only its own orders' executions), the venue position
        simply reads 0 while MT5 still holds the short hedge. The next
        position read arms the reconciler's re-check; the re-check finds the
        gap still there and buys the hedge back."""
        logs = []
        bot = make_bot(logs)
        bot.contract_size = 100.0
        bot.volume_step = bot.volume_min = 0.01
        hedge = types.SimpleNamespace(raw={"magic": pb.MT5_MAGIC}, size=0.03,
                                      side=pb.PositionSide.SHORT, entry_price=4000.0)
        book = [hedge]
        sent = []

        def place_order(sym, side, lots, kind, **k):
            sent.append((side, lots))
            book.clear()
            return types.SimpleNamespace(order_id=9, raw={"price": 4000.0})
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: list(book),
                                        place_order=place_order)
        gateway_reads(bot)                                 # the read: venue_pos_units, now
        # post-hedge book upkeep (tested elsewhere): the book settles at once
        bot._settle_mt5_book = lambda now: setattr(bot, "_mt5_settle_until", 0.0)
        bot.venue_pos_units = 0.0                          # liquidated: 3 -> 0
        bot._recheck_at = None
        bot._next_check_at = 10_000.0                      # the 15-min check is far away
        for k in ("reconcile_fixes", "hedges"):
            bot.counters.setdefault(k, 0)
        live, pb.LIVE_TRADING = pb.LIVE_TRADING, True
        try:
            bot._parity_watch(1000.0)
            self.assertEqual(bot._recheck_at, 1000.0 + pb.RECONCILE_RECHECK_DELAY_S)
            self.assertTrue(any("outside this bot's fills" in m for m in logs), logs)
            bot._reconcile(1000.0 + pb.RECONCILE_RECHECK_DELAY_S)
        finally:
            pb.LIVE_TRADING = live
        self.assertEqual(sent, [(pb.OrderSide.BUY, 0.03)])          # the hedge bought back

    def test_the_parity_watch_is_quiet_in_sync_dry_or_already_rechecking(self):
        bot = make_bot([])
        bot.contract_size = 100.0
        short = types.SimpleNamespace(raw={"magic": pb.MT5_MAGIC}, size=0.03,
                                      side=pb.PositionSide.SHORT, entry_price=4000.0)
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: [short])
        bot.venue_pos_units, bot._recheck_at = 3.0, None          # hedged: in sync
        live, pb.LIVE_TRADING = pb.LIVE_TRADING, True
        try:
            bot._parity_watch(1000.0)
            self.assertIsNone(bot._recheck_at)
            bot.venue_pos_units, bot._recheck_at = 0.0, 1005.0    # a re-check is pending
            bot._parity_watch(1000.0)
            self.assertEqual(bot._recheck_at, 1005.0)             # left as it was
        finally:
            pb.LIVE_TRADING = live
        bot._recheck_at = None
        bot._parity_watch(1000.0)                                  # dry run: nothing
        self.assertIsNone(bot._recheck_at)

    def test_recheck_scheduled_sooner_while_diverged(self):
        bot = make_bot([])
        bot.venue_pos_units = 0.0
        bot.pos_units = 5.0
        bot._reconcile_position(1000.0, force=True)
        self.assertAlmostEqual(bot._pos_reconcile_at, 1000.0 + pb.POSITION_RECHECK_S)
        bot._reconcile_position(bot._pos_reconcile_at, force=True)
        self.assertAlmostEqual(bot._pos_reconcile_at,
                               1000.0 + pb.POSITION_RECHECK_S
                               + pb.POSITION_RECONCILE_INTERVAL_S)


def _orders():
    return [DesiredOrder(key="buy-e", side="buy", purpose="entry",
                         level_index=1, level=-5.0, size=1.0),
            DesiredOrder(key="sell-e", side="sell", purpose="entry",
                         level_index=1, level=5.0, size=1.0),
            DesiredOrder(key="sell-x", side="sell", purpose="exit",
                         level_index=1, level=0.0, size=1.0),
            DesiredOrder(key="buy-x", side="buy", purpose="exit",
                         level_index=1, level=0.0, size=1.0)]


class SpreadGateTest(unittest.TestCase):
    """The spread WINDOW: entries on BOTH sides only while
    BUY_MAX_SPREAD <= spread <= SELL_MIN_SPREAD; exits always survive."""
    ALL = {"buy-e", "sell-e", "sell-x", "buy-x"}
    EXITS = {"sell-x", "buy-x"}

    def _set(self, buy_max, sell_min):
        pb.BUY_MAX_SPREAD, pb.SELL_MIN_SPREAD = buy_max, sell_min

    def tearDown(self):
        self._set(None, None)

    @staticmethod
    def _keys(bot):
        return {d.key for d in bot._spread_gate(_orders())}

    def test_off_by_default_is_noop(self):
        self._set(None, None)
        bot = make_bot([]); bot.spread_now = 999.0
        self.assertEqual(self._keys(bot), self.ALL)
        self.assertIsNone(bot._spread_window_open())

    def test_inside_the_window_both_sides_enter(self):
        self._set(-5.0, 5.0)
        bot = make_bot([])
        for s in (-5.0, -3.86, 0.0, 4.99, 5.0):          # edges inclusive
            bot.spread_now = s
            self.assertEqual(self._keys(bot), self.ALL, s)
            self.assertTrue(bot._spread_window_open())

    def test_outside_the_window_no_entries_exits_survive(self):
        self._set(-5.0, 5.0)
        bot = make_bot([])
        for s in (-5.01, -12.0, 5.01, 40.0):
            bot.spread_now = s
            self.assertEqual(self._keys(bot), self.EXITS, s)
            self.assertFalse(bot._spread_window_open())

    def test_one_open_edge(self):
        self._set(-5.0, None)                            # floor only
        bot = make_bot([]); bot.spread_now = 100.0
        self.assertEqual(self._keys(bot), self.ALL)
        bot.spread_now = -6.0
        self.assertEqual(self._keys(bot), self.EXITS)
        self._set(None, 5.0)                             # ceiling only
        bot.spread_now = -100.0
        self.assertEqual(self._keys(bot), self.ALL)
        bot.spread_now = 6.0
        self.assertEqual(self._keys(bot), self.EXITS)

    def test_unknown_spread_is_fail_safe(self):
        self._set(-5.0, 5.0)
        bot = make_bot([]); bot.spread_now = None
        self.assertEqual(self._keys(bot), self.EXITS)
        self.assertFalse(bot._spread_window_open())

    def test_transitions_are_logged_once(self):
        self._set(-5.0, 5.0)
        bot = make_bot([])
        with mock.patch.object(pb, "_log") as log:
            bot.spread_now = 0.0
            bot._spread_gate(_orders()); bot._spread_gate(_orders())
            bot.spread_now = 7.0
            bot._spread_gate(_orders()); bot._spread_gate(_orders())
            bot.spread_now = 1.0
            bot._spread_gate(_orders())
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertEqual(len(msgs), 3)
        self.assertIn("OPEN", msgs[0])
        self.assertIn("CLOSED", msgs[1])
        self.assertIn("OPEN", msgs[2])

    def test_inverted_window_warns_at_startup(self):
        self._set(5.0, -5.0)
        bot = make_bot([])
        with mock.patch.object(pb, "_log") as log:
            bot._spread_window_banner()
        self.assertTrue(any("WARNING" in c.args[0] for c in log.call_args_list))


class FundingGateTest(unittest.TestCase):
    def setUp(self):
        # pin the gate OFF regardless of the live strategy_settings.py (which
        # may enable it); the tests that exercise it set it explicitly
        self._orig = pb.FUNDING_RATE_MAX_ABS
        pb.FUNDING_RATE_MAX_ABS = None

    def tearDown(self):
        pb.FUNDING_RATE_MAX_ABS = self._orig

    def test_off_by_default_is_noop(self):
        bot = make_bot([]); bot.funding_rate = 0.5
        self.assertEqual(len(bot._funding_gate(_orders())), 4)

    def test_paying_side_is_dropped_exits_survive(self):
        pb.FUNDING_RATE_MAX_ABS = 0.0002
        bot = make_bot([])
        bot.funding_rate = 0.0005                # longs pay -> no long entry
        self.assertEqual({d.key for d in bot._funding_gate(_orders())},
                         {"sell-e", "sell-x", "buy-x"})
        bot.funding_rate = -0.0005               # shorts pay -> no short entry
        self.assertEqual({d.key for d in bot._funding_gate(_orders())},
                         {"buy-e", "sell-x", "buy-x"})
        bot.funding_rate = 0.0001                # inside the cap: both entries
        self.assertEqual(len(bot._funding_gate(_orders())), 4)

    def test_unknown_rate_is_fail_safe(self):
        pb.FUNDING_RATE_MAX_ABS = 0.0002
        bot = make_bot([]); bot.funding_rate = None
        self.assertEqual({d.key for d in bot._funding_gate(_orders())}, {"sell-x", "buy-x"})


class OracleGateTest(unittest.TestCase):
    """ORACLE_BASIS_FILTER, the atj-hyperliquid-arbitrage rule: against the
    oracle basis averaged over BASIS_WINDOW_S, buy entries only at or below
    it, sell entries only at or above it; ORACLE_BASIS_MAX an optional
    symmetric hold; fail-safe; exits always survive."""

    def setUp(self):
        self._orig = (pb.ORACLE_BASIS_FILTER, pb.ORACLE_BASIS_MAX, pb.HEDGE_RATIO,
                      pb.BASIS_WINDOW_S)
        pb.ORACLE_BASIS_FILTER, pb.ORACLE_BASIS_MAX, pb.HEDGE_RATIO = False, None, 1.0
        pb.BASIS_WINDOW_S = 5.0

    def tearDown(self):
        (pb.ORACLE_BASIS_FILTER, pb.ORACLE_BASIS_MAX, pb.HEDGE_RATIO,
         pb.BASIS_WINDOW_S) = self._orig

    def _bot(self, *oracles, ref=0.0):
        """Samples of the oracle over the window, 1 s apart (ref 0: the
        basis IS the oracle price)."""
        bot = make_bot([])
        bot.xau_mid = ref
        for i, o in enumerate(oracles):
            bot.oracle_px = o
            bot._sample_oracle(1000.0 + i)
        return bot

    def test_off_by_default_is_noop(self):
        self.assertEqual(len(self._bot(9.9)._oracle_gate(_orders())), 4)

    def test_entries_judged_per_side_against_the_average(self):
        pb.ORACLE_BASIS_FILTER = True
        # _orders: buy entry at -5, sell entry at +5
        bot = self._bot(-7.0, -5.0, -3.0)      # average -5: buy at -5 ok, sell at +5 ok
        self.assertAlmostEqual(bot.oracle_basis_avg, -5.0)
        self.assertEqual(len(bot._oracle_gate(_orders())), 4)
        bot = self._bot(-6.0)                  # fair -6: buying at -5 is ABOVE it
        self.assertEqual({d.key for d in bot._oracle_gate(_orders())},
                         {"sell-e", "sell-x", "buy-x"})
        bot = self._bot(6.0)                   # fair +6: selling at +5 is BELOW it
        self.assertEqual({d.key for d in bot._oracle_gate(_orders())},
                         {"buy-e", "sell-x", "buy-x"})

    def test_the_window_drops_old_samples(self):
        pb.ORACLE_BASIS_FILTER = True
        bot = self._bot(100.0)
        bot.oracle_px = 0.0
        bot._sample_oracle(1010.0)             # 10 s later: the old one is gone
        self.assertAlmostEqual(bot.oracle_basis_avg, 0.0)

    def test_optional_max_holds_both_sides(self):
        pb.ORACLE_BASIS_FILTER, pb.ORACLE_BASIS_MAX = True, 2.0
        bot = self._bot(0.5)
        self.assertEqual(len(bot._oracle_gate(_orders())), 4)   # |0.5| <= 2: per side, both ok
        bot = self._bot(3.0)                   # |3| > 2: no entries at all
        self.assertEqual({d.key for d in bot._oracle_gate(_orders())}, {"sell-x", "buy-x"})

    def test_unknown_oracle_is_fail_safe(self):
        pb.ORACLE_BASIS_FILTER = True
        bot = self._bot()
        self.assertIsNone(bot.oracle_basis_avg)
        self.assertEqual({d.key for d in bot._oracle_gate(_orders())}, {"sell-x", "buy-x"})


class HedgeThresholdFromMt5Test(unittest.TestCase):
    """HEDGE_THRESHOLD_UNITS None = one MT5 min lot in venue units; a value
    in the settings wins."""

    def setUp(self):
        self._orig = (pb.HEDGE_THRESHOLD_UNITS, pb.RECONCILE_TOLERANCE_UNITS)

    def tearDown(self):
        pb.HEDGE_THRESHOLD_UNITS, pb.RECONCILE_TOLERANCE_UNITS = self._orig

    def test_reconcile_tolerance_none_is_one_min_lot(self):
        """None used to reach the reconciler as None (abs(drift) >= None)."""
        pb.RECONCILE_TOLERANCE_UNITS = None
        bot = make_bot([])
        bot.volume_min, bot.contract_size = 0.1, 1 / 15.7548
        bot._resolve_hedge_threshold()
        self.assertAlmostEqual(pb.RECONCILE_TOLERANCE_UNITS, 0.1 / 15.7548)

    def test_none_is_one_min_lot(self):
        pb.HEDGE_THRESHOLD_UNITS = None
        bot = make_bot([])
        bot.volume_min, bot.volume_step, bot.contract_size = 0.01, 0.01, 100.0
        bot._resolve_hedge_threshold()
        self.assertAlmostEqual(pb.HEDGE_THRESHOLD_UNITS, 1.0)
        self.assertEqual(bot.hedge_threshold_from, "mt5_min_lot")

    def test_a_setting_is_kept(self):
        pb.HEDGE_THRESHOLD_UNITS = 0.005
        bot = make_bot([])
        bot.volume_min, bot.volume_step, bot.contract_size = 0.01, 0.01, 100.0
        bot._resolve_hedge_threshold()
        self.assertEqual(pb.HEDGE_THRESHOLD_UNITS, 0.005)
        bot.contract_size = 50.0
        bot._rederive_lot_gates()                       # an FX re-size
        self.assertEqual(pb.HEDGE_THRESHOLD_UNITS, 0.005)

    def test_a_gap_of_exactly_one_lot_clears_the_gates(self):
        """xyz:JP225 2026-10-19: MT5 held 1 lot against a flat venue; the
        drift (rounded to 8 places) read 0.00631536, the gate 0.006315364,
        so 'drift cleared on re-check' every hour and the lot stayed."""
        pb.HEDGE_THRESHOLD_UNITS = pb.RECONCILE_TOLERANCE_UNITS = None
        bot = make_bot([])
        bot.volume_min, bot.contract_size = 1.0, 1.0 / 158.344
        bot._resolve_hedge_threshold()
        drift = round(0.0 + 1.0 * bot.contract_size, 8)   # as _parity_drift_units
        self.assertGreaterEqual(abs(drift), pb.RECONCILE_TOLERANCE_UNITS)
        self.assertFalse(abs(-drift) < pb.HEDGE_THRESHOLD_UNITS)

    def test_derived_gates_follow_an_fx_resize(self):
        """Frozen at the start-up USDJPY (158.218), the gate outgrew one lot
        once the rate rose (158.344): a whole-lot residue was carried."""
        pb.HEDGE_THRESHOLD_UNITS = pb.RECONCILE_TOLERANCE_UNITS = None
        bot = make_bot([])
        bot.volume_min, bot.contract_size = 1.0, 1.0 / 158.218
        bot._resolve_hedge_threshold()
        bot.hedger = types.SimpleNamespace(threshold_units=pb.HEDGE_THRESHOLD_UNITS)
        bot.contract_size = 1.0 / 158.344
        bot._rederive_lot_gates()
        one_lot = round(bot.contract_size, 8)
        self.assertEqual(pb.HEDGE_THRESHOLD_UNITS, one_lot)
        self.assertEqual(pb.RECONCILE_TOLERANCE_UNITS, one_lot)
        self.assertEqual(bot.hedger.threshold_units, one_lot)


class RiskUnitPctTest(unittest.TestCase):
    """A limit written as '2%' (2026-10-19, each setting its own unit): the
    daily loss is a % of the capital, the margin floors a % of their
    account's equity — each base taken ONCE per risk day and kept with the
    day's book."""

    def setUp(self):
        self._orig = (dict(pb.UNITS), pb.MAX_DAILY_LOSS_USD)

    def tearDown(self):
        pb.UNITS.clear()
        pb.UNITS.update(self._orig[0])
        pb.MAX_DAILY_LOSS_USD = self._orig[1]

    def test_pct_limit(self):
        pb.UNITS["MAX_DAILY_LOSS_USD"] = "abs"
        self.assertEqual(pb.pct_limit(500, None, "MAX_DAILY_LOSS_USD"), 500.0)
        self.assertIsNone(pb.pct_limit(None, 1000, "MAX_DAILY_LOSS_USD"))
        self.assertIsNone(pb.pct_limit(0, 1000, "MAX_DAILY_LOSS_USD"))     # 0 = off
        pb.UNITS["MAX_DAILY_LOSS_USD"] = "pct"
        self.assertAlmostEqual(pb.pct_limit(5, 20_000, "MAX_DAILY_LOSS_USD"), 1000.0)
        self.assertIsNone(pb.pct_limit(5, None, "MAX_DAILY_LOSS_USD"))     # no base yet

    def test_the_loss_base_is_taken_once_per_day(self):
        pb.UNITS["MAX_DAILY_LOSS_USD"], pb.MAX_DAILY_LOSS_USD = "pct", 2
        bot = make_bot([])
        bot.venue_margin_equity = 10_000.0
        bot._mt5_equity_usd = lambda: 15_000.0
        self.assertAlmostEqual(bot._max_daily_loss(), 500.0)    # 2% of 25,000
        bot.venue_margin_equity = 5_000.0                       # a losing day
        self.assertAlmostEqual(bot._max_daily_loss(), 500.0)    # still the day's base
        self.assertEqual(pb.DayBook.from_dict(bot.day.to_dict()).bases,
                         {"capital": 25_000.0})                 # a restart keeps it
        bot.day.date = "1999-01-01"                             # a new day ...
        self.assertAlmostEqual(bot._max_daily_loss(), 400.0)    # ... 2% of 20,000
        pb.UNITS["MAX_DAILY_LOSS_USD"], pb.MAX_DAILY_LOSS_USD = "abs", 300
        self.assertEqual(bot._max_daily_loss(), 300.0)

    def test_a_spot_accounts_capital_is_its_valued_holdings(self):
        """2026-12-07: spot has no margin equity, so a '1%' limit was off."""
        pb.UNITS["MAX_DAILY_LOSS_USD"], pb.MAX_DAILY_LOSS_USD = "pct", 1
        bot = make_bot([])
        bot.venue.kind, bot.venue_margin_equity = "spot", None
        bot._mt5_equity_usd = lambda: 0.0                       # an emptied hedge account
        bot._spot_value = {"usd": 90_000.0, "unpriced": [{"code": "EUR", "amount": 1.0}]}
        self.assertIsNone(bot._max_daily_loss())                # a partial value is no base
        bot._spot_value = {"usd": 134_900.0, "unpriced": []}
        self.assertAlmostEqual(bot._max_daily_loss(), 1349.0)

    def test_each_floor_takes_its_own_accounts_day_base(self):
        pb.UNITS["DERISK_MT5_FREE_MARGIN"] = "pct"
        pb.UNITS["DERISK_VENUE_AVAILABLE_MARGIN_USD"] = "abs"
        bot = make_bot([])
        bot.mt5_equity_ccy, bot.venue_margin_equity = 8_000.0, 50_000.0
        self.assertAlmostEqual(bot._limit("DERISK_MT5_FREE_MARGIN", 10), 800.0)
        bot.mt5_equity_ccy = 4_000.0                            # the day's base stays
        self.assertAlmostEqual(bot._limit("DERISK_MT5_FREE_MARGIN", 10), 800.0)
        self.assertEqual(bot._limit("DERISK_VENUE_AVAILABLE_MARGIN_USD", 250), 250.0)


class UnitsInValuesTest(unittest.TestCase):
    """2026-10-19: each setting carries its own unit — '12bps', '2%', a plain
    number an amount. At load the engine leaves the NUMBER in place (the
    strategy types import these names as constants) and records the unit;
    a plain number under the old strategy-wide SPREAD_UNIT / RISK_UNIT
    keeps its old meaning; a unit a setting does not take stops the bot."""

    def setUp(self):
        self._orig = (pb._settings, pb._project, dict(pb.UNITS), list(pb.UNITS_LEGACY))

    def tearDown(self):
        pb._settings, pb._project = self._orig[0], self._orig[1]
        pb.UNITS.clear()
        pb.UNITS.update(self._orig[2])
        pb.UNITS_LEGACY[:] = self._orig[3]

    def _load(self, settings: dict, project: dict = None):
        pb._settings = types.SimpleNamespace(**settings)
        pb._project = types.SimpleNamespace(**(project or {}))
        pb.UNITS.clear()
        pb.UNITS_LEGACY.clear()
        pb._normalize_units()
        return pb._settings

    def test_values_carry_their_units_and_become_numbers(self):
        s = self._load({"GRID_STEP": "12bps", "MAX_DAILY_LOSS_USD": "2%",
                        "MIN_MT5_FREE_MARGIN_OPEN": 1500, "BUY_SPREAD": -3.0})
        self.assertEqual((s.GRID_STEP, s.MAX_DAILY_LOSS_USD), (12.0, 2.0))
        self.assertEqual(pb.UNITS["GRID_STEP"], "bps")
        self.assertEqual(pb.UNITS["MAX_DAILY_LOSS_USD"], "pct")
        self.assertEqual(pb.UNITS["MIN_MT5_FREE_MARGIN_OPEN"], "abs")
        self.assertEqual(pb.UNITS["BUY_SPREAD"], "abs")
        self.assertEqual(pb.UNITS_LEGACY, [])

    def test_the_strategy_file_wins_over_the_project(self):
        self._load({"GRID_STEP": 1.5}, {"GRID_STEP": "10bps"})
        self.assertEqual(pb.UNITS["GRID_STEP"], "abs")

    def test_a_legacy_strategy_wide_unit_keeps_plain_numbers_meaning(self):
        self._load({"SPREAD_UNIT": "bps", "RISK_UNIT": "pct", "GRID_STEP": 12,
                    "BUY_SPREAD": 3.5, "MAX_DAILY_LOSS_USD": 2})
        self.assertEqual(pb.UNITS["GRID_STEP"], "bps")
        self.assertEqual(pb.UNITS["MAX_DAILY_LOSS_USD"], "pct")
        self.assertIn("GRID_STEP", pb.UNITS_LEGACY)

    def test_a_unit_a_setting_does_not_take_stops_the_bot(self):
        with self.assertRaises(RuntimeError) as cm:
            self._load({"GRID_STEP": "2%"})
        self.assertIn("'12bps'", str(cm.exception))
        with self.assertRaises(RuntimeError):
            self._load({"MAX_DAILY_LOSS_USD": "5bps"})


class SpreadUnitBpsTest(unittest.TestCase):
    """SPREAD_UNIT = "bps": the price gaps are basis points of the quoting
    mid, converted at the first price (nothing quoted before) and re-anchored
    once a day — at a break in quoting, else after BPS_REANCHOR_WAIT_S."""

    def setUp(self):
        import types as _t
        self._t = _t
        self._orig = (pb.BPS_ON, dict(pb.BPS_ORIG), pb.BASIS_RELEASE,
                      pb.REQUOTE_MIN_MOVE, pb.BPS_REANCHOR_DRIFT_PCT)
        pb.BPS_ON, pb.BPS_REANCHOR_DRIFT_PCT = True, None
        pb.BPS_ORIG.clear()
        pb.BPS_ORIG.update({"BASIS_RELEASE": 2.0, "REQUOTE_MIN_MOVE": 0.5})

    def tearDown(self):
        (pb.BPS_ON, orig, pb.BASIS_RELEASE, pb.REQUOTE_MIN_MOVE,
         pb.BPS_REANCHOR_DRIFT_PCT) = self._orig
        pb.BPS_ORIG.clear()
        pb.BPS_ORIG.update(orig)

    def _bot(self, mid):
        bot = make_bot([])
        bot.venue_ticker = self._t.SimpleNamespace(mid=mid)
        bot._blackout_reason = lambda now: None
        return bot

    def test_no_price_no_quotes_then_anchored(self):
        bot = self._bot(None)
        bot.xau_mid = None
        self.assertFalse(bot._bps_tick(1000.0))
        bot.venue_ticker = self._t.SimpleNamespace(mid=1.17)
        self.assertTrue(bot._bps_tick(1000.0))
        self.assertAlmostEqual(pb.BASIS_RELEASE, 2.0 * 1.17 / 10_000)     # 2 bp
        self.assertAlmostEqual(pb.REQUOTE_MIN_MOVE, 0.5 * 1.17 / 10_000)
        self.assertAlmostEqual(bot.bps_anchor["per_bp"], 0.000117)

    def test_daily_reanchor_waits_for_a_break(self):
        bot = self._bot(1.17)
        bot._bps_tick(1000.0)
        bot.venue_ticker = self._t.SimpleNamespace(mid=1.20)
        day2 = 1000.0 + 86400.0
        bot._bps_tick(day2)                                    # new day, no break yet
        self.assertAlmostEqual(bot.bps_anchor["ref"], 1.17)
        bot._blackout_reason = lambda now: "session break"
        bot._bps_tick(day2 + 60)                               # the break: re-anchor
        self.assertAlmostEqual(bot.bps_anchor["ref"], 1.20)
        self.assertAlmostEqual(pb.BASIS_RELEASE, 2.0 * 1.20 / 10_000)

    def test_daily_reanchor_falls_back_after_the_wait(self):
        bot = self._bot(1.17)
        bot._bps_tick(1000.0)
        bot.venue_ticker = self._t.SimpleNamespace(mid=1.20)
        day2 = 1000.0 + 86400.0
        bot._bps_tick(day2)
        bot._bps_tick(day2 + pb.BPS_REANCHOR_WAIT_S)
        self.assertAlmostEqual(bot.bps_anchor["ref"], 1.20)

    def test_the_drift_guard(self):
        pb.BPS_REANCHOR_DRIFT_PCT = 5
        bot = self._bot(100.0)
        bot._bps_tick(1000.0)
        bot.venue_ticker = self._t.SimpleNamespace(mid=104.0)
        bot._bps_tick(1010.0)
        self.assertAlmostEqual(bot.bps_anchor["ref"], 100.0)   # 4%: stays
        bot.venue_ticker = self._t.SimpleNamespace(mid=106.0)
        bot._bps_tick(1020.0)
        self.assertAlmostEqual(bot.bps_anchor["ref"], 106.0)   # 6%: re-anchored

    def test_a_strategy_types_constants_follow(self):
        import sys as _sys
        mod = self._t.ModuleType("atjte.strategy_types.fake_grid")
        mod.GRID_STEP, mod.GRID_TAKE_PROFIT, mod.TAKE_PROFIT_EFFECTIVE = 3, None, 3
        _sys.modules[mod.__name__] = mod
        try:
            pb.BPS_ORIG["GRID_STEP"] = 3
            pb.BPS_ORIG["GRID_TAKE_PROFIT"] = None
            pb.apply_bps(1.17)
            self.assertAlmostEqual(mod.GRID_STEP, 3 * 1.17 / 10_000)
            self.assertAlmostEqual(mod.TAKE_PROFIT_EFFECTIVE, mod.GRID_STEP)   # None = a step
        finally:
            del _sys.modules[mod.__name__]

    def test_points_mode_is_untouched(self):
        pb.BPS_ON = False                  # no setting written in bps
        bot = self._bot(1.17)
        before = pb.BASIS_RELEASE
        self.assertTrue(bot._bps_tick(1000.0))
        self.assertEqual(pb.BASIS_RELEASE, before)
        self.assertIsNone(getattr(bot, "bps_anchor", None))


class ExposureGateTest(unittest.TestCase):
    """ALLOCATION_PCT: the cap = min(quoting equity, hedging equity USD) ×
    pct/100 × LEVERAGE / mid; entries beyond it dropped; none before it."""

    def setUp(self):
        self._orig = (pb.ALLOCATION_PCT, pb.LEVERAGE, pb.ALLOCATION_REFRESH_S,
                      pb.DYNAMIC_ALLOCATION, pb.ACCOUNT_ALLOCATION_PCT)
        pb.ALLOCATION_PCT, pb.LEVERAGE, pb.ALLOCATION_REFRESH_S = None, None, 60.0
        pb.DYNAMIC_ALLOCATION = True
        pb.ACCOUNT_ALLOCATION_PCT = None      # the account cap is its own tests'

    def tearDown(self):
        (pb.ALLOCATION_PCT, pb.LEVERAGE, pb.ALLOCATION_REFRESH_S,
         pb.DYNAMIC_ALLOCATION, pb.ACCOUNT_ALLOCATION_PCT) = self._orig

    def _bot(self, q_eq=5000.0, h_eq=4000.0, mid=2.0, pos=0.0):
        import types
        bot = make_bot([])
        bot.venue_margin_equity = q_eq
        bot._mt5_equity_usd = lambda: h_eq
        bot.venue_ticker = types.SimpleNamespace(mid=mid)
        bot._position_units = lambda: pos
        return bot

    def test_off_by_default_is_noop(self):
        bot = self._bot()
        bot._recompute_dyn_cap(0.0, force=True)
        self.assertIsNone(getattr(bot, "dyn_cap_units", None))
        self.assertEqual(len(bot._exposure_gate(_orders())), 4)

    def test_dynamic_allocation_replaces_the_fixed_caps_except_on_bollinger(self):
        """FIXED_CAPS_DROPPED is decided at import from the switch, the % and
        the type; the module test project runs with the switch off."""
        self.assertFalse(pb.FIXED_CAPS_DROPPED)
        self.assertIn("MAX_POSITION_UNITS", pb.FIXED_CAP_NAMES)
        self.assertEqual(pb.FIXED_CAPS_KEPT, "bollinger" in pb._type_name())

    def test_the_switch_off_keeps_the_percent_inert(self):
        pb.ALLOCATION_PCT, pb.LEVERAGE, pb.DYNAMIC_ALLOCATION = 25, 5, False
        bot = self._bot()
        bot._recompute_dyn_cap(0.0, force=True)
        self.assertIsNone(getattr(bot, "dyn_cap_units", None))
        self.assertEqual(len(bot._exposure_gate(_orders())), 4)       # fixed caps only

    def test_the_cap_and_the_gate(self):
        pb.ALLOCATION_PCT, pb.LEVERAGE = 25, 5
        bot = self._bot(pos=0.0)
        self.assertEqual({d.key for d in bot._exposure_gate(_orders())},
                         {"sell-x", "buy-x"})              # no cap yet: entries held
        bot._recompute_dyn_cap(0.0, force=True)
        # min(5000, 4000) × 25 % × 5 / 2 = 2500 base units
        self.assertAlmostEqual(bot.dyn_cap_units, 2500.0)
        self.assertEqual(len(bot._exposure_gate(_orders())), 4)
        bot = self._bot(pos=2499.5)
        bot._recompute_dyn_cap(0.0, force=True)
        # a 1-unit buy entry would reach 2500.5 > cap: dropped; the sell is fine
        self.assertEqual({d.key for d in bot._exposure_gate(_orders())},
                         {"sell-e", "sell-x", "buy-x"})

    def test_no_cap_yet_is_retried_from_the_fast_pass_not_after_a_balance_poll(self):
        """The startup margin read precedes the first ticker: the cap must
        come with the ticker, paced by DYN_CAP_RETRY_S, not 60 s later."""
        import types
        pb.ALLOCATION_PCT, pb.LEVERAGE = 25, 5
        bot = self._bot()
        bot.venue_ticker = None
        bot._recompute_dyn_cap(100.0)               # the startup read: no mid
        self.assertIsNone(getattr(bot, "dyn_cap_units", None))
        mt5_reads = []
        bot._mt5_equity_usd = lambda: mt5_reads.append(1) or None   # MT5 not readable yet
        bot.venue_ticker = types.SimpleNamespace(mid=2.0)
        bot._retry_dyn_cap(100.5)
        bot._retry_dyn_cap(100.9)                   # paced: no second MT5 read
        self.assertEqual(len(mt5_reads), 1)
        self.assertIsNone(getattr(bot, "dyn_cap_units", None))
        bot._mt5_equity_usd = lambda: 4000.0
        bot._retry_dyn_cap(101.6)
        self.assertAlmostEqual(bot.dyn_cap_units, 2500.0)
        bot._mt5_equity_usd = lambda: self.fail("a cap in hand: no more retries")
        bot._retry_dyn_cap(110.0)

    def _acct_bot(self, used, q_eq=5000.0, h_eq=4000.0):
        bot = self._bot(q_eq=q_eq, h_eq=h_eq)
        bot.venue_initial_margin = used
        return bot

    def _live(self):
        orig = pb.LIVE_TRADING
        pb.LIVE_TRADING = True
        self.addCleanup(setattr, pb, "LIVE_TRADING", orig)

    def test_the_account_cap_is_an_entry_gate_not_a_smaller_cap(self):
        """ACCOUNT_ALLOCATION_PCT: four strategies at 70% each were entitled
        to 280% of the account (2026-12-01). The cap judges each ENTRY: the
        account's margin in use plus this entry's must stay within 100% of
        the smaller account (4000 here) — never a shrunken allowance."""
        self._live()
        pb.ALLOCATION_PCT, pb.LEVERAGE = 25, 5
        pb.ACCOUNT_ALLOCATION_PCT = 100.0
        bot = self._acct_bot(used=3500.0)
        bot._recompute_dyn_cap(0.0, force=True)
        self.assertAlmostEqual(bot.dyn_cap_units, 2500.0)       # ALLOCATION_PCT alone
        # 1000 units at 2 / 5x = 400 margin: 3900 <= 4000, sent
        self.assertFalse(bot._account_margin_blocked("e", 1000.0, 2.0))
        # 1500 units = 600 margin: 4100 > 4000, not sent (not cut down to fit)
        self.assertTrue(bot._account_margin_blocked("e", 1500.0, 2.0))

    def test_the_account_cap_judges_the_smaller_account(self):
        self._live()
        pb.LEVERAGE = 1
        pb.ACCOUNT_ALLOCATION_PCT = 100.0
        bot = self._acct_bot(used=45000.0, q_eq=72804.0, h_eq=45948.0)
        self.assertTrue(bot._account_margin_blocked("e", 1000.0, 1.0))   # 46,000 > 45,948
        self.assertFalse(bot._account_margin_blocked("e", 900.0, 1.0))

    def test_the_account_cap_off_unknown_or_dry_run_blocks_nothing(self):
        pb.LEVERAGE = 1
        pb.ACCOUNT_ALLOCATION_PCT = 100.0
        bot = self._acct_bot(used=9999.0)
        self.assertFalse(bot._account_margin_blocked("e", 1.0, 1.0))      # a dry run
        self._live()
        pb.ACCOUNT_ALLOCATION_PCT = None
        self.assertFalse(bot._account_margin_blocked("e", 1.0, 1.0))      # off
        pb.ACCOUNT_ALLOCATION_PCT = 100.0
        logs = []
        bot = self._acct_bot(used=None)
        bot._log_once = lambda key, msg: logs.append(msg)
        self.assertFalse(bot._account_margin_blocked("e", 1.0, 1.0))
        self.assertTrue(any("NOT enforced" in m for m in logs), logs)

    def test_leverage_is_applied_once_and_never_fatal(self):
        pb.LEVERAGE = 5
        bot = make_bot([])
        calls = []
        bot.venue.client = type("C", (), {"set_leverage": lambda self, lev, mode:
                                          calls.append((lev, mode))})()
        perp = mock.patch.object(type(bot), "is_perp", new_callable=mock.PropertyMock,
                                 return_value=True)
        perp.start()
        self.addCleanup(perp.stop)
        bot._apply_leverage()
        self.assertEqual(calls, [(5, pb.MARGIN_MODE)])

        def boom(lev, mode):
            raise RuntimeError("cannot switch margin mode with an open position")
        bot.venue.client = type("C", (), {"set_leverage": lambda self, lev, mode: boom(lev, mode)})()
        bot._apply_leverage()                  # logged, not raised


class EntryGateTest(unittest.TestCase):
    def setUp(self):
        # pin every entry gate OFF so these tests exercise the close-only /
        # diverged / one-per-side composition in isolation, independent of the
        # live strategy_settings.py (which may enable the spread/funding gates)
        self._orig = (pb.BASIS_TRIGGER, pb.BUY_MAX_SPREAD, pb.SELL_MIN_SPREAD,
                      pb.FUNDING_RATE_MAX_ABS)
        pb.BASIS_TRIGGER = False
        pb.BUY_MAX_SPREAD = pb.SELL_MIN_SPREAD = pb.FUNDING_RATE_MAX_ABS = None

    def tearDown(self):
        (pb.BASIS_TRIGGER, pb.BUY_MAX_SPREAD, pb.SELL_MIN_SPREAD,
         pb.FUNDING_RATE_MAX_ABS) = self._orig

    def test_basis_trigger_drops_everything_without_an_average(self):
        pb.BASIS_TRIGGER = True
        bot = make_bot([])
        bot._target_orders = _orders
        self.assertEqual(bot._desired_orders(), [])      # fail-safe: no average, no orders
        bot.basis_avg_bid, bot.basis_avg_ask = -1.0, 1.0   # exits at 0: buy-x armed (−1<=0), sell-x armed (1>=0)
        self.assertEqual({d.key for d in bot._desired_orders()}, {'buy-x', 'sell-x'})

    def test_the_mt5_ticks_seen_are_kept_for_an_hour_and_written(self):
        """mt5_ticks.json (the panel's tick analysis): every tick the bot
        saw, pruned to MT5_TICKS_KEEP_S, written every MT5_TICKS_PERSIST_S."""
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "mt5_ticks.json"
            self.addCleanup(setattr, pb, "MT5_TICKS_FILE", pb.MT5_TICKS_FILE)
            pb.MT5_TICKS_FILE = f
            bot = make_bot([])
            bot._mt5_ticks, bot._mt5_ticks_persist_t = deque(), 0.0
            now = time.time()
            bot._record_mt5_tick(now - pb.MT5_TICKS_KEEP_S - 10, 1.0, 1.1, None)
            bot._record_mt5_tick(now, 3860.58, 3860.67, 1794927558831)
            rows = json.loads(f.read_text(encoding="utf-8"))["ticks"]
            self.assertEqual(rows, [[round(now, 3), 3860.58, 3860.67, 1794927558831]])
            bot._record_mt5_tick(now + 1, 3860.5, 3860.6, None)     # kept, not yet written
            self.assertEqual(len(bot._mt5_ticks), 2)
            self.assertEqual(len(json.loads(f.read_text(encoding="utf-8"))["ticks"]), 1)

    def test_a_quote_past_its_max_age_is_pulled_and_rearms_on_a_fresh_window(self):
        """MAX_QUOTE_AGE_S (GC, 2026-11-17): an order resting longer than the
        limit is held off the book and disarmed; it is wanted again only
        after BASIS_WINDOW_S, and the other side is not touched."""
        orig = pb.MAX_QUOTE_AGE_S
        self.addCleanup(setattr, pb, "MAX_QUOTE_AGE_S", orig)
        logs = []
        bot = make_bot(logs)
        bot._basis_armed = {"buy-e": True}
        buy, sell = _orders()[0], _orders()[2]
        now = 1000.0
        bot.orders = {"buy-e": pb.OrderRec(key="buy-e", side="buy", purpose="entry",
                                           level_index=1, level=-1.0, order_id="1",
                                           price=1.0, amount=1.0, placed_t=now - 16.0)}
        pb.MAX_QUOTE_AGE_S = None
        self.assertEqual(len(bot._quote_age_gate([buy, sell], now)), 2)
        pb.MAX_QUOTE_AGE_S = 15.0
        kept = bot._quote_age_gate([buy, sell], now)
        self.assertEqual([d.key for d in kept], [sell.key])
        self.assertNotIn("buy-e", bot._basis_armed)
        self.assertTrue(any("MAX_QUOTE_AGE_S" in m for m in logs))
        bot.orders = {}                                   # the cancel went through
        self.assertEqual([d.key for d in bot._quote_age_gate([buy, sell], now + 1.0)],
                         [sell.key])                     # still held: the window is not fresh
        later = now + pb.BASIS_WINDOW_S
        self.assertEqual(len(bot._quote_age_gate([buy, sell], later)), 2)

    def test_a_stale_mt5_quote_rests_nothing(self):
        """MT5_QUOTE_MAX_AGE_S (MGC, 2026-11-17 13:00 UTC: IC Markets froze
        ~5 s and two bids priced off the frozen quote were filled 0.3-0.7
        through their level): older than the limit, no order rests — exits
        too — and it is said once; fresh again, everything is back."""
        orig = pb.MT5_QUOTE_MAX_AGE_S
        self.addCleanup(setattr, pb, "MT5_QUOTE_MAX_AGE_S", orig)
        logs = []
        bot = make_bot(logs)
        bot._target_orders = lambda: [_orders()[0], _orders()[2]]   # buy-e, sell-x
        now = time.time()
        bot._mt5_change_t = now - 1.5
        pb.MT5_QUOTE_MAX_AGE_S = None                    # off: the old behaviour
        self.assertEqual({d.key for d in bot._desired_orders()}, {"buy-e", "sell-x"})
        pb.MT5_QUOTE_MAX_AGE_S = 1.0
        self.assertEqual(bot._desired_orders(), [])
        self.assertTrue(bot.mt5_quote_stale)
        self.assertEqual(bot._desired_orders(), [])
        self.assertEqual(sum("MT5 quote" in m and "old" in m for m in logs), 1)
        bot._mt5_change_t = time.time()                  # it ticks again
        self.assertEqual({d.key for d in bot._desired_orders()}, {"buy-e", "sell-x"})
        self.assertFalse(bot.mt5_quote_stale)
        self.assertTrue(any("quoting resumes" in m for m in logs))

    def test_diverged_position_gates_entries_keeps_exits(self):
        bot = make_bot([])
        # one entry + one exit on opposite sides, so one_per_side keeps both
        bot._target_orders = lambda: [_orders()[0], _orders()[2]]   # buy-e, sell-x
        bot.position_diverged = True
        keys = {d.key for d in bot._desired_orders()}
        self.assertEqual(keys, {"sell-x"})         # exits survive, entries gated
        bot.position_diverged = False
        self.assertEqual({d.key for d in bot._desired_orders()}, {"buy-e", "sell-x"})

    def test_close_only_reasons_gate_entries(self):
        bot = make_bot([])
        bot._target_orders = _orders
        bot.close_only_reasons = ["venue available margin 50 USD < 100"]
        keys = {d.key for d in bot._desired_orders()}
        self.assertEqual(keys, {"sell-x", "buy-x"})

    def test_one_per_side_after_gates(self):
        bot = make_bot([])
        bot._target_orders = _orders
        kept = bot._desired_orders()
        self.assertLessEqual(sum(1 for d in kept if d.side == "buy"), 1)
        self.assertLessEqual(sum(1 for d in kept if d.side == "sell"), 1)
        self.assertEqual({d.key for d in kept}, {"buy-x", "sell-x"})   # exits nearest


class _PairHedger:
    """The event hedger's surface a market pair uses."""

    def __init__(self):
        self.submitted, self.parity = [], []

    def submit(self, tr):
        self.submitted.append(tr)
        return "queued"

    def parity_sent(self, units, why):
        self.parity.append(units)


class MarketPairTest(unittest.TestCase):
    """EXECUTION_MODE 'market': the MT5 leg goes to the event hedger at the
    same moment the venue market order is sent; a refused or short venue
    leg corrects the hedger's residue and leaves the exposure to the
    reconciler; a dry run paper-trades at both touches."""

    def setUp(self):
        self._orig = (pb.MARKET_PAIR, pb.LIVE_TRADING, pb.STRATEGY_DIR, pb.PAPER_FILE)
        self._tmp = tempfile.TemporaryDirectory()
        pb.MARKET_PAIR, pb.LIVE_TRADING = True, True
        pb.STRATEGY_DIR = Path(self._tmp.name)
        pb.PAPER_FILE = Path(self._tmp.name) / "paper_state.json"

    def tearDown(self):
        pb.MARKET_PAIR, pb.LIVE_TRADING, pb.STRATEGY_DIR, pb.PAPER_FILE = self._orig
        self._tmp.cleanup()

    @staticmethod
    def _t(side="sell", purpose="entry", amount=1.0):
        return {"side": side, "purpose": purpose, "level_index": 1, "level": 7.0,
                "grid_level": 7.0, "price": 4449.9 if side == "sell" else 4450.1,
                "amount": amount, "taker": True}

    def _bot(self, fill=None, error=None):
        bot = make_bot([])
        bot.hedger = _PairHedger()
        bot.hedge_ok = True
        bot._recheck_at = None
        bot._mark_fill = lambda *a, **k: None
        bot._report_fill = lambda *a, **k: None
        bot._persist_position = lambda: None
        bot.xau_bid, bot.xau_ask = 4442.9, 4443.0

        def place_market(side, units):
            if error is not None:
                raise error
            o = StubOrder(units if fill is None else fill, order_id="d1",
                          status=OrderStatus.FILLED)
            o.price = 4449.9 if side == "sell" else 4450.1
            return o
        bot.venue.place_market = place_market
        return bot

    def test_both_legs_leave_together_and_the_fill_is_booked(self):
        bot = self._bot()
        bot._fire_pair("grid-entry-S1", self._t())
        self.assertEqual(len(bot.hedger.submitted), 1)
        tr = bot.hedger.submitted[0]
        self.assertEqual(tr.side.value, "sell")
        self.assertAlmostEqual(tr.amount, 1.0)
        self.assertEqual(bot.hedger.parity, [])            # sizes agree: nothing to correct
        self.assertAlmostEqual(bot.pos_units, -1.0)
        self.assertEqual(bot.orders, {})                     # nothing rests
        self.assertTrue(bot.hedge_ok)

    def test_a_refused_venue_leg_corrects_the_residue_and_waits_for_the_reconciler(self):
        bot = self._bot(error=RuntimeError("market closed"))
        bot._fire_pair("grid-entry-S1", self._t())
        self.assertEqual(len(bot.hedger.submitted), 1)     # the MT5 leg went out
        self.assertEqual(bot.hedger.parity, [1.0])          # residue owes the sell back
        self.assertFalse(bot.hedge_ok)                       # quotes down
        self.assertIsNotNone(bot._recheck_at)                # the reconciler fixes it
        self.assertAlmostEqual(bot.pos_units, 0.0)

    def test_a_short_venue_fill_corrects_by_the_difference(self):
        bot = self._bot(fill=0.4)
        bot._fire_pair("grid-entry-L1", self._t(side="buy"))
        self.assertEqual(len(bot.hedger.parity), 1)
        self.assertAlmostEqual(bot.hedger.parity[0], -0.6)
        self.assertAlmostEqual(bot.pos_units, 0.4)
        self.assertIsNotNone(bot._recheck_at)

    def test_a_refused_level_is_held_and_three_refusals_stop_the_pairs(self):
        bot = self._bot(error=RuntimeError("order rejected: retcode=10019 'No money'"))
        bot._entry_pause_until = 0.0
        bot._pause_entries = lambda t: setattr(bot, "_paused", True)
        bot._fire_pair("grid-entry-S3", self._t())
        bot.hedge_ok = True                                  # the hedge booking clears it
        bot._fired_t["grid-entry-S3"] = 0.0                  # past the re-fire guard
        bot._fire_pair("grid-entry-S3", self._t())
        self.assertEqual(len(bot.hedger.submitted), 1)      # held: no second hedge
        self.assertTrue(getattr(bot, "_paused", False))      # a margin refusal pauses entries
        for key in ("grid-entry-S4", "grid-entry-S5"):
            bot._fire_pair(key, self._t())
        self.assertIsNotNone(bot._pair_latched)
        bot._fire_pair("grid-entry-S6", self._t())
        self.assertEqual(len(bot.hedger.submitted), 3)      # latched: no entry
        bot._fire_pair("grid-exit-S1", self._t(side="buy", purpose="exit"))
        self.assertEqual(len(bot.hedger.submitted), 4)      # an exit still fires

    def test_a_fill_resets_the_refusal_count(self):
        bot = self._bot()
        bot._pair_refusals = 2
        bot._fire_pair("grid-entry-S1", self._t())
        self.assertEqual(bot._pair_refusals, 0)

    def test_one_pair_per_pass(self):
        bot = self._bot()
        bot.venue_ticker = types.SimpleNamespace(mid=4450.0, bid=4449.9, ask=4450.1)
        bot._desired_orders = lambda: [
            DesiredOrder(key=f"grid-entry-S{k}", side="sell", purpose="entry", level_index=k,
                         level=float(k), size=1.0) for k in (1, 2, 3, 4)]
        bot._sync_quotes()
        self.assertEqual(len(bot.hedger.submitted), 1)       # S1 only; S2 next pass
        bot._sync_quotes()
        self.assertEqual(len(bot.hedger.submitted), 2)

    def test_the_same_key_is_not_fired_twice_at_once(self):
        bot = self._bot()
        bot._fire_pair("grid-entry-S1", self._t())
        bot._fire_pair("grid-entry-S1", self._t())
        self.assertEqual(len(bot.hedger.submitted), 1)

    def test_a_dry_run_paper_trades_at_both_touches(self):
        pb.LIVE_TRADING = False
        bot = self._bot()
        bot._paper_fire("grid-entry-S1", self._t())
        self.assertEqual(bot.hedger.submitted, [])           # nothing real
        self.assertAlmostEqual(bot.paper_pos_units, -1.0)
        self.assertAlmostEqual(bot._position_units(), -1.0)  # the grid walks on paper
        # the exit: venue buy at its ask, MT5 sell at its bid
        bot.venue_ticker = types.SimpleNamespace(mid=4446.0, bid=4445.9, ask=4446.1)
        bot.xau_bid, bot.xau_ask = 4440.0, 4440.1
        bot._paper_fire("grid-exit-S1", self._t(side="buy", purpose="exit"))
        self.assertAlmostEqual(bot.paper_pos_units, 0.0)
        # sold the basis at 4449.9 - 4443.0 = 6.9, bought it back at
        # 4446.1 - 4440.0 = 6.1: +0.8 per unit
        self.assertAlmostEqual(bot.paper_realized_usd, 0.8, places=6)
        rows = (pb.STRATEGY_DIR / "report" / "paper_trades.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 2)
        self.assertTrue(pb.PAPER_FILE.exists())

    def _avgs(self, mode):
        orig = pb.BASIS_MODE
        try:
            pb.BASIS_MODE = mode
            bot = make_bot([])
            bot._basis_samples = deque()
            bot.venue_ticker = types.SimpleNamespace(bid=4449.9, ask=4450.1)
            bot.xau_bid, bot.xau_ask = 4443.0, 4443.1
            for i in range(30):
                bot._sample_basis(100.0 + i * 0.25)
            return bot.basis_avg_bid, bot.basis_avg_ask
        finally:
            pb.BASIS_MODE = orig

    def test_market_market_is_the_executable_basis(self):
        # a buy pays the venue ask and sells MT5 at the bid; a sell the reverse
        b, a = self._avgs("market-market")
        self.assertAlmostEqual(b, 4450.1 - 4443.0)
        self.assertAlmostEqual(a, 4449.9 - 4443.1)

    def test_limit_market_is_the_resting_quotes_basis(self):
        b, a = self._avgs("limit-market")
        self.assertAlmostEqual(b, 4449.9 - 4443.0)
        self.assertAlmostEqual(a, 4450.1 - 4443.1)

    def test_mid_mid_is_one_basis_for_both_sides(self):
        b, a = self._avgs("mid-mid")
        self.assertAlmostEqual(b, 4450.0 - 4443.05)
        self.assertAlmostEqual(a, b)


class NettingHedgeTest(unittest.TestCase):
    """A netting hedge account whose position carries another magic refuses
    the start; a hedging account, or this bot's own position, passes."""

    def _bot(self, mode, magic):
        from atjte.clients.base import Account, Position, PositionSide
        bot = make_bot([])
        pos = Position(exchange="mt5", symbol=pb.SYMBOL_MT5, side=PositionSide.LONG, size=0.03,
                       entry_price=4000.0, position_id="1", raw={"magic": magic})
        bot.mt5 = types.SimpleNamespace(
            get_account=lambda: Account(exchange="mt5", currency="EUR", balance=1.0,
                                        equity=1.0, raw={"margin_mode": mode}),
            get_positions=lambda sym=None: [pos])
        return bot

    def test_another_magic_on_a_netting_account_refuses(self):
        with self.assertRaises(RuntimeError):
            self._bot(0, int(pb.MT5_MAGIC) + 1)._check_netting_hedge()

    def test_its_own_position_passes(self):
        self._bot(0, int(pb.MT5_MAGIC))._check_netting_hedge()

    def test_a_hedging_account_passes(self):
        self._bot(2, int(pb.MT5_MAGIC) + 1)._check_netting_hedge()


class EodCloseTest(unittest.TestCase):
    """EOD_CLOSE_AT: from the close time, rounds of the order size, each
    checked on both legs before the next; no entries until the MT5 symbol
    reopens after its daily break."""

    def setUp(self):
        from zoneinfo import ZoneInfo
        self._orig = (pb._EOD, pb.LIVE_TRADING, pb.EOD_ROUND_TIMEOUT_S)
        pb._EOD = (22, 30, ZoneInfo("Europe/Prague"))
        self._roll = pb._ROLL
        pb._ROLL = (23, 0, ZoneInfo("Europe/Prague"))
        self._eodf = pb.EOD_FILE
        pb.EOD_FILE = Path(tempfile.gettempdir()) / "atjte_test_no_eod_state.json"
        pb.LIVE_TRADING = True
        pb.EOD_ROUND_TIMEOUT_S = 10.0
        from datetime import timezone
        self.close = datetime(2026, 10, 14, 20, 30, tzinfo=timezone.utc).timestamp()  # 22:30 CEST

    def tearDown(self):
        pb._EOD, pb.LIVE_TRADING, pb.EOD_ROUND_TIMEOUT_S = self._orig
        pb.EOD_FILE = self._eodf
        pb._ROLL = self._roll

    def _bot(self, pos=-2.0):
        bot = make_bot([])
        bot.venue_pos_units = pos
        bot._clip_units = lambda: 1.0
        bot._session_reopen_t = None
        state = {"venue": pos, "mt5": -pos}
        bot.venue.read_position = lambda: setattr(bot.venue, "position_units", state["venue"])
        bot._read_mt5_net_units = lambda: state["mt5"]
        return bot, state

    def test_outside_the_window_nothing_happens(self):
        bot, _ = self._bot()
        self.assertIsNone(bot._eod_window(self.close - 60))

    def test_rounds_of_the_order_size_each_checked_first(self):
        bot, state = self._bot(-2.0)
        t = self.close + 5
        o = bot._eod_orders(t)
        self.assertEqual([(d.key, d.side, d.size, d.purpose) for d in o],
                         [(pb.EOD_KEY, "buy", 1.0, "exit")])
        # the round fills: the books say -1, the check is now due
        bot.venue_pos_units = -1.0
        bot._eod_round_sent(t)
        self.assertEqual(bot._eod_orders(t + 0.5), [])        # not checked yet
        state["venue"], state["mt5"] = -1.0, 1.0               # both legs moved
        self.assertEqual(bot._eod_orders(t + 1.5), [])        # checked, but 5 s apart
        self.assertIsNone(bot._eod_pending)
        o = bot._eod_orders(t + 5.0)
        self.assertEqual([d.size for d in o], [1.0])           # next round

    def test_a_round_that_does_not_check_out_stops_the_close(self):
        bot, state = self._bot(-2.0)
        t = self.close + 5
        bot._eod_orders(t)
        bot.venue_pos_units = -1.0
        bot._eod_round_sent(t)
        state["venue"], state["mt5"] = -1.0, 2.0              # the hedge did not follow
        self.assertEqual(bot._eod_orders(t + 2), [])
        self.assertEqual(bot._eod_orders(t + 11), [])
        self.assertIsNotNone(bot._eod_failed)
        self.assertIsNotNone(bot._recheck_at)
        self.assertEqual(bot._eod_orders(t + 60), [])          # stopped for the day

    def test_a_fill_the_anchor_left_out_still_checks_out(self):
        """2026-11-30 22:30: the round's fill came within the read-settle
        window, the anchor stayed at +50, and the check expected +50 for a
        venue rightly at +49 - the close stopped with 49 oz left."""
        bot, state = self._bot(50.0)
        t = self.close + 5
        bot._eod_orders(t)
        bot._eod_round_sent(t, 50.0 - 1.0)                     # anchor still +50
        state["venue"], state["mt5"] = 49.0, -49.0
        bot._eod_orders(t + 1.5)
        self.assertIsNone(bot._eod_failed)
        self.assertIsNone(bot._eod_pending)                    # checked
        self.assertEqual(bot.venue_pos_units, 49.0)

    def test_the_last_round_is_checked_too(self):
        bot, state = self._bot(-1.0)
        t = self.close + 5
        bot._eod_orders(t)
        bot.venue_pos_units = 0.0
        bot._eod_round_sent(t)                                 # the books say flat
        state["venue"], state["mt5"] = 0.0, 1.0               # the hedge did not follow
        bot._eod_orders(t + 11)
        self.assertIsNotNone(bot._eod_failed)                  # caught, not "flat"

    def test_entries_wait_for_the_reopen_and_a_late_restart_is_not_held(self):
        bot, _ = self._bot(0.0)
        self.assertIsNotNone(bot._eod_window(self.close + 600))    # flat, still no entries
        bot._session_reopen_t = self.close + 5400                  # the daily break ends
        self.assertIsNone(bot._eod_window(self.close + 5500))
        fresh, _ = self._bot(0.0)                                   # restarted next morning
        self.assertIsNone(fresh._eod_window(self.close + 12 * 3600))

    def test_a_restart_after_the_reopen_closes_nothing(self):
        orig = pb.EOD_FILE
        try:
            with tempfile.TemporaryDirectory() as d:
                pb.EOD_FILE = Path(d) / "eod_state.json"
                pb.EOD_FILE.write_text(json.dumps({"reopen_t": self.close + 5460}),
                                       encoding="utf-8")      # 00:01, seen by the last run
                bot, _ = self._bot(-5.0)                         # a fresh process at 00:24
                self.assertIsNone(bot._eod_window(self.close + 6840))
        finally:
            pb.EOD_FILE = orig

    def test_a_late_start_before_the_rollover_still_closes(self):
        bot, _ = self._bot(-2.0)
        t = self.close + 15 * 60                                 # 22:45, rollover 23:00
        self.assertTrue(bot._eod_closing(t))
        self.assertEqual([d.key for d in bot._eod_orders(t)], [pb.EOD_KEY])

    def test_past_the_rollover_nothing_is_closed_and_a_tick_ends_the_hold(self):
        bot, _ = self._bot(-5.0)
        t = self.close + 45 * 60                                 # 23:15, in the break
        self.assertIsNotNone(bot._eod_window(t))                 # entries held ...
        self.assertEqual(bot._eod_orders(t), [])                 # ... nothing closed
        self.assertFalse(bot._eod_closing(t))
        bot._mt5_tick_t = self.close + 5460                      # IC ticks at 00:01
        self.assertIsNone(bot._eod_window(self.close + 5500))    # trading again

    def test_a_fresh_bot_after_the_break_trades_on_its_first_tick(self):
        bot, _ = self._bot(-5.0)                                 # started 00:24
        bot._mt5_tick_t = self.close + 6845                      # its first live tick
        self.assertIsNone(bot._eod_window(self.close + 6846))

    def test_the_close_time_follows_the_zone(self):
        start = pb._eod_start(self.close + 3600)
        self.assertEqual(start, self.close)


class CloseOnlySignalTest(unittest.TestCase):
    """close_only.signal: a live entry gate, lifted by deleting the file."""

    def test_the_file_gates_entries_and_its_removal_lifts_it(self):
        orig = pb.CLOSE_ONLY_FILE
        try:
            with tempfile.TemporaryDirectory() as d:
                pb.CLOSE_ONLY_FILE = Path(d) / "close_only.signal"
                bot = make_bot([])
                bot._update_gate_reasons()
                self.assertEqual(bot.close_only_reasons, [])
                pb.CLOSE_ONLY_FILE.write_text("monitor: drift -1 on two checks\n",
                                              encoding="utf-8")
                bot._update_gate_reasons()
                self.assertEqual(len(bot.close_only_reasons), 1)
                self.assertIn("drift -1", bot.close_only_reasons[0])
                pb.CLOSE_ONLY_FILE.unlink()
                bot._update_gate_reasons()
                self.assertEqual(bot.close_only_reasons, [])
        finally:
            pb.CLOSE_ONLY_FILE = orig


class BrokerMarginTest(unittest.TestCase):
    """An MT5 quote leg's margin is the broker's rate, never LEVERAGE (the
    engine default 1 counted the whole notional and refused every entry)."""

    def setUp(self):
        self._orig = (pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY)
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = 1, 1.0

    def tearDown(self):
        pb.LEVERAGE, pb.PLACE_MARGIN_SAFETY = self._orig

    def test_the_broker_rate_wins(self):
        bot = make_bot([])
        bot.venue.im_rate = 0.10
        bot.venue.client = types.SimpleNamespace(broker_margin=True)
        self.assertAlmostEqual(bot._entry_margin(1.0, 4093.0), 409.3)

    def test_a_crypto_venue_keeps_leverage(self):
        bot = make_bot([])
        bot.venue.im_rate = 0.10
        bot.venue.client = types.SimpleNamespace()
        self.assertAlmostEqual(bot._entry_margin(1.0, 4093.0), 4093.0)

    def test_a_margin_skip_is_logged_once_while_the_figures_move(self):
        # was: one line per pass, the needed margin moving with every tick
        bot = make_bot([])
        bot.venue.im_rate = 0.10
        bot.venue.client = types.SimpleNamespace()
        bot.venue.available_margin = 100.0
        bot._margin_read_error, bot._venue_margin_t, bot._bal_dirty = None, time.time(), False
        bot._entry_pause_until = 0.0
        orig = pb.LIVE_TRADING
        pb.LIVE_TRADING = True
        self.addCleanup(setattr, pb, "LIVE_TRADING", orig)
        logged = []
        with mock.patch.object(pb, "_log", logged.append):
            for px in (4093.0, 4094.0, 4095.0):
                t = {"amount": 1.0, "price": px, "purpose": "entry", "side": "buy"}
                self.assertIsNone(bot._placeable_amount("grid-entry-L1", t))
        self.assertEqual(len([m for m in logged if "skip grid-entry-L1" in m]), 1)


class SamePlatformTest(unittest.TestCase):
    """An MT5 quote leg on the hedge's own gateway: two symbols of one
    account, two magics — refused at start otherwise."""

    def setUp(self):
        self._orig = (pb.VENUE_CLIENT_OPTIONS, pb.MT5_CLIENT_OPTIONS, pb.MT5_MAGIC,
                      pb.SYMBOL_VENUE, pb.SYMBOL_MT5)
        pb.VENUE_CLIENT_OPTIONS = {"gateway_port": 5623, "magic": 77016}
        pb.MT5_CLIENT_OPTIONS = {"gateway_port": 5623}
        pb.MT5_MAGIC, pb.SYMBOL_VENUE, pb.SYMBOL_MT5 = 77015, "XAUUSD247.i", "XAUUSD.i"

    def tearDown(self):
        (pb.VENUE_CLIENT_OPTIONS, pb.MT5_CLIENT_OPTIONS, pb.MT5_MAGIC,
         pb.SYMBOL_VENUE, pb.SYMBOL_MT5) = self._orig

    def _bot(self):
        bot = make_bot([])
        bot.venue.client = types.SimpleNamespace(market_orders=True)
        return bot

    def test_two_magics_two_symbols_start(self):
        self._bot()._check_same_platform()

    def test_one_magic_on_both_legs_is_refused(self):
        pb.VENUE_CLIENT_OPTIONS = {"gateway_port": 5623, "magic": 77015}
        with self.assertRaises(RuntimeError) as cm:
            self._bot()._check_same_platform()
        self.assertIn("must differ from MT5_MAGIC", str(cm.exception))

    def test_one_symbol_on_both_legs_is_refused(self):
        pb.SYMBOL_VENUE = "XAUUSD.i"
        with self.assertRaises(RuntimeError):
            self._bot()._check_same_platform()

    def test_two_platforms_are_not_checked(self):
        pb.MT5_CLIENT_OPTIONS = {"gateway_port": 5621}
        pb.VENUE_CLIENT_OPTIONS = {"gateway_port": 5623, "magic": 77015}
        self._bot()._check_same_platform()


class InferredFillTimeTest(unittest.TestCase):
    """An inferred fill is recorded at the time it was BOOKED, not when the
    record is written: a venue with no trade stream (an MT5 quote leg) never
    confirms it, so it was written INFERRED_FILL_WAIT_S later and stamped
    then - 30 s after its own hedge, which no chart could pair (2026-11-18:
    deal 09:32:50.1, hedge 09:32:49.99, fill record 09:33:21)."""

    def _bot(self):
        bot = make_bot([])
        rows = []
        bot.reporter = types.SimpleNamespace(record_fill=lambda r: rows.append(r) or False)
        rec = OrderRec(key="bsm-entry-L1", side="buy", purpose="entry", level_index=1,
                       level=-9.67, order_id="63195324", price=3760.37, amount=5.0,
                       taker=True)
        return bot, rec, rows

    def test_stamped_at_the_booking(self):
        bot, rec, rows = self._bot()
        rec.inferred_t = 1_794_992_196.9
        bot._report_fill(rec, 5.0, "place")
        self.assertEqual(rows[0]["ts"], 1_794_992_196.9)
        self.assertTrue(rows[0]["inferred"])

    def test_no_booking_time_is_now(self):
        bot, rec, rows = self._bot()
        t0 = time.time()
        bot._report_fill(rec, 5.0, "settle")
        self.assertGreaterEqual(rows[0]["ts"], t0)


class EntryWaitsForThePositionTest(unittest.TestCase):
    """No entry pair while the position figure is unconfirmed - a fill
    landed by a position read, so the anchor may not hold it yet (2026-11-18
    09:56:42: L1 sized from +5 oz while +10 was held). Exits still go."""

    def _bot(self):
        bot = make_bot([])
        bot._pair_latched = None
        bot._anchor_uncertain = True
        bot.hedger = None
        bot.venue = types.SimpleNamespace(
            place_market=lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent")))
        bot._basis_armed["k"] = True
        return bot

    def test_an_entry_waits_and_is_disarmed(self):
        bot = self._bot()
        bot._fire_pair("k", {"side": "buy", "purpose": "entry", "amount": 1.0,
                             "price": 3760.0, "level": -9.8})
        self.assertNotIn("k", bot._basis_armed)
        self.assertIn("entry_unconfirmed", bot._last_msgs)

    def test_a_dry_run_exit_is_not_held_back(self):
        bot = self._bot()
        bot._placeable_amount = lambda key, t: None      # stop right after the guard
        bot._fire_pair("k", {"side": "sell", "purpose": "exit", "amount": 1.0,
                             "price": 3760.0, "level": -8.9})
        self.assertNotIn("entry_unconfirmed", bot._last_msgs)
        self.assertNotIn("exit_unconfirmed", bot._last_msgs)

    def test_a_live_exit_waits_too(self):
        """2026-11-18 19:02:08: the fill of 19:02:03 was left out of the
        position (it landed by a read), the forced exit sold the +1 that was
        already gone and opened -1. Live, an exit waits for the read."""
        bot = self._bot()
        bot._placeable_amount = lambda key, t: self.fail("sized")
        with mock.patch.object(pb, "LIVE_TRADING", True):
            bot._fire_pair("k", {"side": "sell", "purpose": "exit", "amount": 1.0,
                                 "price": 3760.0, "level": -8.9})
        self.assertIn("exit_unconfirmed", bot._last_msgs)
        self.assertTrue(bot._bal_dirty)

    def test_a_live_exit_closes_nothing_the_venue_reads_flat(self):
        bot = self._bot()
        bot._anchor_uncertain = False
        bot._venue_read_units, bot._venue_read_t, bot._last_fill_t = 0.0, 200.0, 100.0
        bot._position_units = lambda: 1.0                 # the bot's own figure
        bot._placeable_amount = lambda key, t: self.fail("sized")
        with mock.patch.object(pb, "LIVE_TRADING", True):
            bot._fire_pair("k", {"side": "sell", "purpose": "exit", "amount": 1.0,
                                 "price": 3760.0, "level": -8.9})
        self.assertTrue(any(k.startswith("exit_contra_k") for k in bot._last_msgs))


class DeriskConfirmTest(unittest.TestCase):
    """One threshold reading arms nothing: a balance read at least
    DERISK_CONFIRM_S later must still breach it (2026-11-18 18:59:56: the IC
    account's margin level read 138% while its figures said ~54,000%)."""

    def setUp(self):
        self._orig = (pb.DERISK_MT5_MARGIN_LEVEL, pb.DERISK_VENUE_AVAILABLE_MARGIN_USD,
                      pb.DERISK_VENUE_LIQ_DISTANCE_PCT, pb.DERISK_MT5_FREE_MARGIN, pb._log)
        pb.DERISK_VENUE_AVAILABLE_MARGIN_USD = pb.DERISK_VENUE_LIQ_DISTANCE_PCT = None
        pb.DERISK_MT5_FREE_MARGIN = None
        pb.DERISK_MT5_MARGIN_LEVEL = 150.0

    def tearDown(self):
        (pb.DERISK_MT5_MARGIN_LEVEL, pb.DERISK_VENUE_AVAILABLE_MARGIN_USD,
         pb.DERISK_VENUE_LIQ_DISTANCE_PCT, pb.DERISK_MT5_FREE_MARGIN, pb._log) = self._orig

    def _bot(self, logs):
        bot = DeriskWiringTest._armed(26.0)
        pb._log = lambda m, _a=logs: _a.append(m)
        bot._bal_t = 1000.0
        bot.mt5_margin_level = 138.0
        return bot

    def test_a_second_read_later_arms_it(self):
        logs = []
        bot = self._bot(logs)
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)
        self.assertTrue(any("re-reading before acting" in m for m in logs))
        bot._bal_t = 1002.0                  # a read too soon confirms nothing
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)
        bot._bal_t = 1006.0
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        self.assertEqual((bot.derisk_side, bot.derisk_total_units), ("sell", 26.0))
        self.assertTrue(any("hedge: level 138.00%" in m for m in logs))

    def test_a_reading_not_repeated_arms_nothing(self):
        logs = []
        bot = self._bot(logs)
        bot._update_derisk()
        bot._bal_t, bot.mt5_margin_level = 1006.0, 54000.0
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)
        self.assertTrue(any("not confirmed" in m for m in logs))
        self.assertIsNone(bot._derisk_seen)


class DeriskDirectionTest(unittest.TestCase):
    """The forced exit trades one way, at most what it set out to close
    (+ one order of slack); anything else STOPS it (2026-11-18 19:02-19:39:
    it sold 26 oz, then flip-flopped 1 oz for 40 minutes)."""

    def setUp(self):
        self._log = pb._log

    def tearDown(self):
        pb._log = self._log

    def _bot(self, logs, pos=26.0):
        bot = DeriskWiringTest._armed(pos)
        pb._log = lambda m, _a=logs: _a.append(m)
        bot.derisk_active, bot.derisk_side = True, "sell"
        bot.derisk_total_units, bot.derisk_done_units = 26.0, 0.0
        bot.derisk_stopped = None
        bot.feed = types.SimpleNamespace(get_book=lambda: None)
        return bot

    def test_a_reversal_stops_it(self):
        logs = []
        bot = self._bot(logs, pos=-1.0)          # the figure says short: a buy
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "LIVE_TRADING", True):
            self.assertEqual(bot._flatten_orders(), [])
        self.assertIn("reverse", bot.derisk_stopped)
        self.assertTrue(any("ERROR: LIQUIDATION THRESHOLD exit STOPPED" in m for m in logs))
        bot.venue_pos_units = 5.0                # stopped stays stopped
        bot._exit_chunk_t = None
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "LIVE_TRADING", True):
            self.assertEqual(bot._flatten_orders(), [])

    def test_past_its_total_stops_it(self):
        bot = self._bot([], pos=1.0)
        bot.derisk_done_units = 27.0             # 26 + one order of slack, all sold
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "LIVE_TRADING", True):
            self.assertEqual(bot._flatten_orders(), [])
        self.assertIn("still reads +1", bot.derisk_stopped)

    def test_within_its_total_it_goes(self):
        bot = self._bot([], pos=3.0)
        bot.derisk_done_units = 23.0
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "LIVE_TRADING", True):
            (o,) = bot._flatten_orders()
        self.assertEqual((o.side, o.size), ("sell", 1.0))
        self.assertIsNone(bot.derisk_stopped)

    def test_the_maker_exit_is_guarded_too(self):
        bot = self._bot([], pos=-2.0)
        with mock.patch.object(pb, "MARKET_PAIR", False), \
                mock.patch.object(pb, "LIQUIDATION_EXIT_MODE", "maker-pegged"):
            self.assertEqual(bot._flatten_orders(), [])
        self.assertIn("reverse", bot.derisk_stopped)

    def test_no_chunk_while_the_last_fill_is_unconfirmed(self):
        """19:02:03: the fill landed by a read and was left out of the
        position; the next chunk must wait for the read, not sell again."""
        bot = self._bot([], pos=1.0)
        bot._anchor_uncertain = True
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "LIVE_TRADING", True):
            self.assertEqual(bot._flatten_orders(), [])
        self.assertTrue(bot._bal_dirty)
        self.assertIsNone(bot.derisk_stopped)


class PositionReadOwedTest(unittest.TestCase):
    """A position read skipped in a market pair's settle is OWED, not
    dropped (2026-11-18 19:02: the fill's re-read was spent on the skip and
    the position went 18 s unread), and the position is synced at least
    every POSITION_SYNC_S."""

    def test_a_skipped_read_is_owed(self):
        bot = make_bot([])
        bot.venue = types.SimpleNamespace(read_position=lambda: self.fail("read"))
        with mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "_is_paper", lambda: False), \
                mock.patch.object(pb.time, "time", return_value=1001.0):
            bot._last_fire_t = 1000.0
            bot._read_venue_position()
        self.assertTrue(bot._pos_read_owed)

    @staticmethod
    def _refresh_ran(bot, now):
        ran = []

        def margin():
            ran.append(1)
            raise ConnectionError("stop here")
        bot.mt5 = types.SimpleNamespace(get_margin=margin)
        bot._read_venue_position = lambda settle=True: None
        bot._parity_watch = lambda now: None
        try:
            bot._refresh_balances(now)
        except Exception:                                   # noqa: BLE001
            pass
        return bool(ran)

    def test_the_owed_read_is_made_once_the_settle_is_over(self):
        bot = make_bot([])
        bot._bal_dirty, bot._bal_t = False, 1000.0
        bot._last_fire_t, bot._pos_read_owed = 1000.0, True
        bot._venue_read_t = 1000.0
        with mock.patch.object(pb, "MARKET_PAIR", True):
            self.assertFalse(self._refresh_ran(bot, 1002.0))     # still settling
            self.assertTrue(self._refresh_ran(bot, 1003.5))

    def test_the_position_is_synced_every_few_seconds(self):
        bot = make_bot([])
        bot._bal_dirty, bot._bal_t, bot._venue_read_t = False, 1000.0, 1000.0
        with mock.patch.object(pb, "LIVE_TRADING", True), \
                mock.patch.object(pb, "MARKET_PAIR", True), \
                mock.patch.object(pb, "_is_paper", lambda: False):
            self.assertFalse(self._refresh_ran(bot, 1005.0))
            self.assertTrue(self._refresh_ran(bot, 1000.0 + pb.POSITION_SYNC_S + 0.1))

    def test_a_resting_quote_bot_reads_as_before(self):
        """Hyperliquid & co: no extra reads (request weight) - fills and
        BALANCE_REFRESH_S drive them, as before."""
        bot = make_bot([])
        bot._bal_dirty, bot._bal_t, bot._venue_read_t = False, 1000.0, 1000.0
        with mock.patch.object(pb, "LIVE_TRADING", True), \
                mock.patch.object(pb, "MARKET_PAIR", False), \
                mock.patch.object(pb, "_is_paper", lambda: False):
            self.assertFalse(self._refresh_ran(bot, 1000.0 + pb.POSITION_SYNC_S + 0.1))

    def test_a_threshold_reading_is_re_read_once_after_the_confirm_delay(self):
        bot = make_bot([])
        bot._bal_dirty, bot._bal_t = False, 1000.0
        bot._derisk_seen = (1000.0, ["x"])
        bot.derisk_active = False
        self.assertFalse(self._refresh_ran(bot, 1002.0))
        self.assertTrue(self._refresh_ran(bot, 1000.0 + pb.DERISK_CONFIRM_S + 0.1))


class DirectionLockTest(unittest.TestCase):
    """Close-only is ONE direction, and under it the exposure may only go
    down: an order the other way is refused, a read that shows the position
    grown or crossed zero HALTS the bot (2026-11-18 19:02-19:39: the forced
    exit flip-flopped 1 oz for 40 minutes)."""

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (pb.LIVE_TRADING, pb._log)
        pb.LIVE_TRADING = True
        self.logs = []
        pb._log = lambda m, _a=self.logs: _a.append(m)

    def tearDown(self):
        pb.LIVE_TRADING, pb._log = self._orig
        self._tmp.cleanup()

    def _bot(self, pos=26.0):
        bot = make_bot([])
        pb._log = lambda m, _a=self.logs: _a.append(m)     # make_bot takes _log over
        bot.venue_pos_units = pos
        bot._anchor_uncertain = False
        bot.risk_reasons = []
        bot.derisk_active = False
        bot._pair_latched = None
        bot.venue = types.SimpleNamespace(cost_min=0.0, amount_min=1.0)
        return bot

    def test_close_only_takes_the_reducing_side(self):
        bot = self._bot(26.0)
        out = bot._update_direction_lock(["MT5 margin level 120% < 150%"])
        self.assertEqual(bot.dir_lock["side"], "sell")
        self.assertEqual(out, ["MT5 margin level 120% < 150%"])
        self.assertTrue(bot._direction_blocked("k", "buy"))
        self.assertFalse(bot._direction_blocked("k", "sell"))
        self.assertTrue(any("SELL-ONLY" in m for m in self.logs))
        short = self._bot(-3.0)
        short._update_direction_lock(["x"])
        self.assertEqual(short.dir_lock["side"], "buy")

    def test_a_flat_or_unconfirmed_position_decides_nothing_yet(self):
        bot = self._bot(0.0)
        bot._update_direction_lock(["x"])
        self.assertIsNone(bot.dir_lock["side"])
        self.assertFalse(bot._direction_blocked("k", "buy"))
        bot.venue_pos_units, bot._anchor_uncertain = 5.0, True
        bot._update_direction_lock(["x"])
        self.assertIsNone(bot.dir_lock["side"])
        bot._anchor_uncertain = False
        bot._update_direction_lock(["x"])
        self.assertEqual(bot.dir_lock["side"], "sell")

    def test_an_ordinary_lock_releases_with_close_only(self):
        bot = self._bot(26.0)
        bot._update_direction_lock(["MT5 margin read failed (x)"])
        self.assertEqual(bot._update_direction_lock([]), [])
        self.assertIsNone(bot.dir_lock)

    def test_a_volume_cap_makes_it_sticky_until_restart(self):
        bot = self._bot(26.0)
        bot.day = pb.DayBook(date=pb._day())
        bot.day.venue_volume_latched = True
        bot._update_direction_lock(["daily the quote exchange volume limit hit (x)"])
        self.assertTrue(bot.dir_lock["sticky"])
        bot.day = pb.DayBook(date="2099-01-01")          # the day roll clears the cap...
        out = bot._update_direction_lock([])
        self.assertEqual(bot.dir_lock["side"], "sell")   # ... the lock holds
        self.assertTrue(any("close-only until restart" in r for r in out))
        for latch in ("derisk_active", "_pair_latched"):
            b = self._bot(2.0)
            setattr(b, latch, True)
            b._update_direction_lock(["x"])
            self.assertTrue(b.dir_lock["sticky"], latch)

    def test_the_loss_limit_lock_releases_when_the_pnl_recovers(self):
        """2026-11-18, the operator's rule: the max daily loss follows the
        CURRENT PnL - close-only (one direction) while the loss stands,
        trading normally again once it is back inside the limit."""
        bot = self._bot(26.0)
        bot.day = pb.DayBook(date=pb._day())
        bot.risk_reasons = ["daily loss limit hit (today -510.00 USD <= -500)"]
        bot._update_direction_lock(list(bot.risk_reasons))
        self.assertEqual(bot.dir_lock["side"], "sell")
        self.assertFalse(bot.dir_lock["sticky"])
        bot.risk_reasons = []
        self.assertEqual(bot._update_direction_lock([]), [])
        self.assertIsNone(bot.dir_lock)

    def test_twice_the_max_daily_loss_pauses_until_it_recovers(self):
        """The operator's choice (2026-11-18): past 2x the max daily loss the
        bot keeps running but sends nothing - exits included - and resumes
        by itself once the loss is back above 2x."""
        bot = self._bot(1.0)
        bot._loss_hard_stop(-999.0, 500.0)
        self.assertIsNone(getattr(bot, "_loss_paused", None))
        bot._loss_hard_stop(-1000.0, 500.0)
        self.assertIn("2x the max daily loss", bot._loss_paused)
        self.assertIsNone(getattr(bot, "_halt_reason", None))       # not a halt
        self.assertTrue(bot._direction_blocked("k", "sell"))        # exits too
        self.assertEqual(bot._desired_orders(), [])
        self.assertTrue(any("CRITICAL: PAUSED" in m for m in self.logs))
        bot._loss_hard_stop(-990.0, 500.0)
        self.assertIsNone(bot._loss_paused)
        self.assertFalse(bot._direction_blocked("k", "sell"))
        self.assertTrue(any("PAUSE lifted" in m for m in self.logs))

    def _locked(self, pos=26.0):
        bot = self._bot(pos)
        bot._update_direction_lock(["x"])
        bot.dir_lock["settle_until"] = 0.0          # the settle is over
        return bot

    def test_crossing_zero_halts(self):
        bot = self._locked(26.0)
        bot._check_exposure(-1.0, "test read")
        self.assertIn("crossed zero", bot._halt_reason)
        self.assertTrue(any("CRITICAL: TRADING HALTED" in m for m in self.logs))
        self.assertTrue(bot._direction_blocked("k", "sell"))   # nothing more at all

    def test_exposure_growing_halts_and_shrinking_ratchets(self):
        bot = self._locked(26.0)
        bot._check_exposure(20.0, "read")
        bot._check_exposure(20.3, "read")           # within the tolerance (0.5 here)
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        bot._check_exposure(10.0, "read")
        self.assertEqual(bot.dir_lock["floor"], 10.0)
        bot._check_exposure(12.0, "read")
        self.assertIn("GREW from 10", bot._halt_reason)

    def test_orders_in_flight_may_fill_in_the_settle(self):
        bot = self._bot(26.0)
        bot._update_direction_lock(["x"])           # settle_until = now + LOCK_SETTLE_S
        bot._check_exposure(27.0, "read")           # an entry already on its way
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        self.assertEqual(bot.dir_lock["floor"], 27.0)

    def test_an_order_sent_before_a_stale_lock_read_is_not_growth(self):
        """2026-12-03 08:44: a pair's venue buy timed out (it filled); reads
        failed, the lock took +39 from the read BEFORE the buy, and the +40
        read after the settle HALTED a bot at parity. The first read after
        such a lock is the floor; growth after it still halts."""
        import time as _t
        bot = self._bot(39.0)
        bot._venue_read_t = _t.time() - 40.0        # the last good read
        bot._last_fire_t = _t.time() - 30.0         # the buy sent after it
        bot._update_direction_lock(["mt5 position read failed (timeout)"])
        self.assertTrue(bot.dir_lock["stale"])
        bot.dir_lock["settle_until"] = 0.0          # the settle is over
        bot._check_exposure(40.0, "read")
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        self.assertEqual(bot.dir_lock["floor"], 40.0)
        bot._check_exposure(41.0, "read")
        self.assertIn("GREW from 40", bot._halt_reason)

    def test_a_lock_from_a_fresh_read_judges_at_once(self):
        import time as _t
        bot = self._bot(39.0)
        bot._last_fire_t = _t.time() - 30.0
        bot._venue_read_t = _t.time() - 1.0         # read after the last order
        bot._update_direction_lock(["x"])
        self.assertFalse(bot.dir_lock["stale"])
        bot.dir_lock["settle_until"] = 0.0
        bot._check_exposure(40.0, "read")
        self.assertIn("GREW from 39", bot._halt_reason)

    def test_a_dry_run_never_halts(self):
        bot = self._locked(26.0)
        pb.LIVE_TRADING = False
        bot._check_exposure(-5.0, "read")
        self.assertIsNone(getattr(bot, "_halt_reason", None))

    def test_a_halt_keeps_the_bot_running_with_trading_off(self):
        """The operator's rule (2026-11-18): a halt never stops the bot - it
        keeps running, nothing rests, nothing is sent or amended."""
        bot = self._locked(26.0)
        bot._check_exposure(-1.0, "read")
        self.assertEqual(bot._desired_orders(), [])
        self.assertEqual(bot._amend(types.SimpleNamespace(key="k", side="sell"), {}), "resting")
        self.assertTrue(bot._direction_blocked("k", "sell"))
        out = bot._update_direction_lock(["x"])
        bot._margin_reasons, bot.risk_reasons = [], []
        bot._update_gate_reasons()
        self.assertTrue(any("TRADING HALTED" in r for r in bot.close_only_reasons))

    def test_both_send_paths_refuse_the_wrong_side(self):
        bot = self._locked(26.0)
        bot._placeable_amount = lambda key, t: self.fail("sized")
        bot._place("k", {"side": "buy", "purpose": "exit", "amount": 1.0, "price": 1.0})
        bot._fire_pair("k", {"side": "buy", "purpose": "exit", "amount": 1.0, "price": 1.0,
                             "level": 0.0})
        self.assertIn("dir_lock_k_buy", bot._last_msgs)

    def test_a_wrong_side_fill_halts_at_once(self):
        bot = self._locked(26.0)
        bot._check_fill_side("sell", 1.0, "risk-flatten")          # the right way
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        bot._check_fill_side("buy", 1.0, "risk-flatten")
        self.assertIn("FILLED a buy", bot._halt_reason)

    def test_a_fill_past_what_the_read_left_halts_at_that_fill(self):
        """19:02:08 replayed per fill: the read said +1, a 1 oz sell took it
        to 0, the next 1 oz sell crossed zero - halted on that fill."""
        bot = self._locked(26.0)
        bot._check_exposure(1.0, "read")
        bot._check_fill_side("sell", 1.0, "risk-flatten")
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        bot._check_fill_side("sell", 1.0, "risk-flatten")
        self.assertIn("crossed zero", bot._halt_reason)

    def test_a_fill_by_a_read_is_not_counted_twice(self):
        bot = self._locked(26.0)
        bot._check_exposure(1.0, "read")       # may already hold the next fill
        bot._anchor_uncertain = True
        bot._check_fill_side("sell", 1.0, "risk-flatten")
        bot._check_fill_side("sell", 1.0, "risk-flatten")
        self.assertIsNone(getattr(bot, "_halt_reason", None))

    def test_a_wrong_side_fill_in_the_settle_is_an_order_in_flight(self):
        bot = self._bot(26.0)
        bot._update_direction_lock(["x"])
        bot._check_fill_side("buy", 1.0, "bsm-entry-L1")
        self.assertIsNone(getattr(bot, "_halt_reason", None))

    def test_the_19_02_sequence_halts_at_the_first_overshoot(self):
        """The replay: the forced exit armed on +26, sold down; the read after
        19:02:08 showed -1. The bot halts there instead of buying it back."""
        bot = self._bot(26.0)
        bot.derisk_active = True
        bot._update_direction_lock(["liquidation threshold hit (sticky until restart): x"])
        bot.dir_lock["settle_until"] = 0.0
        for read in (25.0, 12.0, 3.0, 1.0, 0.0):
            bot._check_exposure(read, "mt5's position read")
        self.assertIsNone(getattr(bot, "_halt_reason", None))
        bot._check_exposure(-1.0, "mt5's position read")
        self.assertIn("crossed zero under the SELL-ONLY lock", bot._halt_reason)


class VolumeCapTest(unittest.TestCase):
    """The daily volume caps, per order: a market order RESERVES its notional
    before it is sent, a limit entry is placed only while everything resting
    could fill under the cap, the cap is checked on every fill, and the
    broker's deals are the floor of the count (a reject that filled anyway
    is never uncounted)."""

    def setUp(self):
        self._orig = (pb.MAX_DAILY_VENUE_VOLUME_USD, pb.MAX_DAILY_MT5_VOLUME_USD, pb._log,
                      pb.VOL_RES_SETTLE_S)
        pb.MAX_DAILY_VENUE_VOLUME_USD = pb.MAX_DAILY_MT5_VOLUME_USD = 10_000.0

    def tearDown(self):
        (pb.MAX_DAILY_VENUE_VOLUME_USD, pb.MAX_DAILY_MT5_VOLUME_USD, pb._log,
         pb.VOL_RES_SETTLE_S) = self._orig

    def _bot(self):
        bot = make_bot([])
        self.logs = []
        pb._log = lambda m, _a=self.logs: _a.append(m)
        bot._limit = lambda name, value: value
        bot.day = pb.DayBook(date=pb._day())
        return bot

    def test_an_entry_is_refused_past_the_cap_an_exit_never(self):
        bot = self._bot()
        bot.day.venue_volume_usd = 9_000.0
        self.assertIsNotNone(bot._vol_reserve("venue", 900.0, "entry", "L1"))
        self.assertIsNone(bot._vol_reserve("venue", 200.0, "entry", "L1"))   # 10,100
        self.assertIn("venue", bot._vol()["hit"])
        self.assertTrue(any("CLOSE-ONLY" in m for m in self.logs))
        self.assertIsNotNone(bot._vol_reserve("venue", 5_000.0, "exit", "x"))
        self.assertIsNotNone(bot._vol_reserve("mt5", 50_000.0, "hedge", "hedge"))

    def test_the_count_is_the_larger_of_bot_and_broker_plus_reservations(self):
        bot = self._bot()
        bot.day.mt5_volume_usd = 3_000.0
        v = bot._vol()
        v["broker"]["mt5"], v["broker_day"] = 4_000.0, bot.day.date
        bot._vol_reserve("mt5", 500.0, "hedge", "hedge")
        self.assertEqual(bot._vol_counted("mt5"), 4_500.0)
        v["broker_day"] = "1999-01-01"                       # yesterday's deals: no floor
        self.assertEqual(bot._vol_counted("mt5"), 3_500.0)

    def test_a_fill_settles_the_reservation_a_reject_keeps_it(self):
        bot = self._bot()
        full = bot._vol_reserve("venue", 1_000.0, "entry", "L1")
        bot._vol_settle(full, 1_000.0)
        part = bot._vol_reserve("venue", 1_000.0, "entry", "L1")
        bot._vol_settle(part, 400.0)
        rej = bot._vol_reserve("venue", 1_000.0, "entry", "L1")
        bot._vol_settle(rej, 0.0)
        res = bot._vol()["res"]
        self.assertNotIn(full, res)
        self.assertAlmostEqual(res[part]["usd"], 600.0)
        self.assertEqual(res[rej]["usd"], 1_000.0)

    def test_a_filled_hedge_is_released_when_it_is_booked(self):
        bot = self._bot()
        tok = bot._vol_reserve("mt5", 3_700.0, "hedge", "hedge")
        bot._vol_settle(tok, 3_700.0, order_id=77)
        self.assertIn(tok, bot._vol()["res"])                # booked yet? not yet
        bot._vol_booked("mt5", 77)
        self.assertNotIn(tok, bot._vol()["res"])

    def test_an_unsettled_reservation_waits_for_a_broker_read(self):
        bot = self._bot()
        tok = bot._vol_reserve("mt5", 3_700.0, "hedge", "hedge")
        v = bot._vol()
        v["res"][tok]["t"] = 1000.0
        v["broker"]["mt5"], v["broker_t"]["mt5"] = 0.0, 1003.0   # read too soon after
        bot._vol_expire(1000.0 + pb.VOL_RES_SETTLE_S + 1)
        self.assertIn(tok, v["res"])
        v["broker_t"]["mt5"] = 1010.0                         # a read that would show it
        bot._vol_expire(1000.0 + pb.VOL_RES_SETTLE_S + 1)
        self.assertNotIn(tok, v["res"])

    def test_every_fill_checks_the_cap(self):
        bot = self._bot()
        bot.day.venue_volume_usd = 10_000.0
        bot._vol_after_fill("venue")
        self.assertTrue(any("daily the quote exchange volume cap" in r
                            for r in bot._vol_reasons()))

    def test_a_limit_entry_needs_room_for_everything_resting(self):
        bot = self._bot()
        bot.day.venue_volume_usd = 5_000.0
        bot._resting_entry_units = lambda side: 2.0 if side == "buy" else 0.0
        # 5,000 + 4,000 resting + 2,000 = 11,000 > 10,000: held, not close-only
        self.assertTrue(bot._vol_entry_blocked("L2", 1.0, 2_000.0, resting=True))
        self.assertNotIn("venue", bot._vol()["hit"])
        self.assertFalse(bot._vol_entry_blocked("L2", 1.0, 900.0, resting=True))
        # the entry alone passes the cap: close-only
        self.assertTrue(bot._vol_entry_blocked("L2", 3.0, 2_000.0, resting=False))
        self.assertIn("venue", bot._vol()["hit"])

    def test_twice_the_cap_halts(self):
        import tempfile
        with mock.patch.object(pb, "LIVE_TRADING", True):
            bot = self._bot()
            bot.day.mt5_volume_usd = 19_000.0
            bot._vol_after_fill("mt5")
            self.assertIsNone(getattr(bot, "_halt_reason", None))   # close-only only
            bot.day.mt5_volume_usd = 20_000.0
            bot._vol_after_fill("mt5")
            self.assertIn("the hard stop", bot._halt_reason)

    def test_the_broker_floor_and_a_mismatch(self):
        bot = self._bot()
        bot.contract_size = 100.0
        bot._clip_units = lambda: 1.0
        bot.mark_px = 3700.0
        bot._mt5_quote_client = lambda: None
        now = time.time()
        deal = lambda lots, price, **k: {"kind": "deal", "symbol": pb.SYMBOL_MT5,
                                         "magic": pb.MT5_MAGIC, "ts": now, "lots": lots,
                                         "price": price, "entry": 0, **k}
        deals = [deal(0.01, 3700.0), deal(0.01, 3700.0),
                 deal(0.01, 3700.0, entry=3),                  # close-by: not traded
                 deal(0.0, 0.0, adjust="swap"),
                 deal(0.01, 3700.0, magic=1),                  # another magic
                 deal(0.01, 3700.0, ts=now - 3 * 86400)]       # another day
        rep = types.SimpleNamespace(deals=lambda: deals, venue_deals=lambda: [])
        bot.day.mt5_volume_usd = 7_400.0
        bot._sync_broker_volume(rep)
        self.assertAlmostEqual(bot._vol()["broker"]["mt5"], 7_400.0)
        self.assertEqual(bot._vol_reasons(), [])
        bot.day.mt5_volume_usd = 0.0                           # the bot booked none
        bot._sync_broker_volume(rep)
        self.assertTrue(any("VOLUME MISMATCH" in m for m in self.logs))
        self.assertTrue(any("never counted" in r for r in bot._vol_reasons()))

    def test_a_hedge_is_reserved_before_it_is_sent(self):
        bot = self._bot()
        bot.contract_size, bot.xau_ask, bot.xau_bid = 100.0, 3700.0, 3699.0
        seen = []

        def place_order(*a, **k):
            seen.append(bot._vol_counted("mt5"))              # counted BEFORE the send
            return types.SimpleNamespace(filled=0.0, order_id=None, raw={"retcode": 10006})
        bot.mt5 = types.SimpleNamespace(place_order=place_order)
        bot._mt5_market(pb.OrderSide.BUY, 0.01)
        self.assertAlmostEqual(seen[0], 3_700.0)
        self.assertAlmostEqual(bot._vol_counted("mt5"), 3_700.0)  # a reject stays counted


class SeedLedgersTest(unittest.TestCase):
    """At startup a risk ledger off the venue's real position by HALF a size
    step or more is re-seeded (2026-11-18: Blueberry's minimum and step are
    1 oz, and a phantom -1 oz short - exactly one minimum - survived every
    restart and was marked into the day's PnL, which slid while flat)."""

    def _bot(self, venue_ledger_units, venue_units, mt5_ledger_units=0.0, mt5_units=0.0):
        bot = make_bot([])
        self.logs = []
        pb._log = lambda m, _a=self.logs: _a.append(m)
        bot.venue = types.SimpleNamespace(amount_min=1.0, amount_step=1.0)
        bot.venue_ledger.seed(venue_ledger_units, 3732.45)
        bot.mt5_ledger.seed(mt5_ledger_units, 3742.0)
        bot.venue_pos_units = venue_units
        bot.venue_entry_px, bot.mark_px, bot.venue_ticker = None, 3730.0, None
        bot._read_mt5_book = lambda: (mt5_units, 3742.0)
        bot.volume_min, bot.volume_step, bot.contract_size = 0.01, 0.01, 100.0
        bot.day = pb.DayBook(date=pb._day())
        return bot

    def test_a_ledger_one_minimum_off_is_re_seeded(self):
        bot = self._bot(-1.0, 0.0)
        bot._seed_ledgers()
        self.assertEqual(bot.venue_ledger.inv_units, 0.0)
        self.assertTrue(any("re-seeded" in m and "perp -1.0000 -> +0.0000" in m
                            for m in self.logs))

    def test_a_matching_ledger_keeps_its_basis(self):
        bot = self._bot(5.0, 5.2)                 # inside half a step (0.5)
        bot._seed_ledgers()
        self.assertEqual(bot.venue_ledger.inv_units, 5.0)
        self.assertEqual(bot.venue_ledger.avg_cost, 3732.45)
        self.assertFalse(any("re-seeded" in m for m in self.logs))

    def test_the_hedge_ledger_one_min_lot_off_is_re_seeded(self):
        bot = self._bot(0.0, 0.0, mt5_ledger_units=1.0, mt5_units=0.0)   # 0.01 lot = 1 oz
        bot._seed_ledgers()
        self.assertEqual(bot.mt5_ledger.inv_units, 0.0)


class VenueSwapTermsTest(unittest.TestCase):
    """An MT5 quote leg's own swap terms are read for the report (2026-11-18:
    XAUUSD247.i's annualized rate was blank); a failed read keeps the last."""

    def _bot(self, raw):
        bot = make_bot([])
        gw = types.SimpleNamespace(get_symbol_specs=lambda sym: {"raw": raw})
        bot._mt5_quote_client = lambda: types.SimpleNamespace(gateway=gw)
        return bot

    def test_read_from_the_quote_terminal(self):
        bot = self._bot({"swap_mode": 1, "swap_long": -60.0, "swap_short": 10.0,
                         "point": 0.01})
        bot._refresh_venue_swap()
        self.assertEqual((bot.venue_swap["mode"], bot.venue_swap["long"]), (1, -60.0))

    def test_a_failed_read_keeps_the_last(self):
        bot = self._bot({})
        bot.venue_swap = {"mode": 1, "long": -1.0}
        def boom(sym):
            raise ConnectionError("down")
        bot._mt5_quote_client().gateway.get_symbol_specs = boom
        bot._mt5_quote_client = (lambda gw=types.SimpleNamespace(get_symbol_specs=boom):
                                 types.SimpleNamespace(gateway=gw))
        bot._refresh_venue_swap()
        self.assertEqual(bot.venue_swap, {"mode": 1, "long": -1.0})


class IocModeTest(unittest.TestCase):
    """EXECUTION_MODE 'ioc' (2026-11-30, silver on Hyperliquid vs SIL): an
    armed level fires an IOC LIMIT at the level's own price for what it
    still needs; nothing is hedged at the fire — each fill reaches the
    event hedger from the fills stream — and the record is settled once
    the IOC is over. A dry run fills the book's depth at the level or
    better, on paper."""

    def setUp(self):
        self._orig = (pb.MARKET_PAIR, pb.IOC_MODE, pb.LIVE_TRADING, pb.STRATEGY_DIR,
                      pb.PAPER_FILE)
        self._tmp = tempfile.TemporaryDirectory()
        pb.MARKET_PAIR, pb.IOC_MODE, pb.LIVE_TRADING = True, True, True
        pb.STRATEGY_DIR = Path(self._tmp.name)
        pb.PAPER_FILE = Path(self._tmp.name) / "paper_state.json"

    def tearDown(self):
        (pb.MARKET_PAIR, pb.IOC_MODE, pb.LIVE_TRADING, pb.STRATEGY_DIR,
         pb.PAPER_FILE) = self._orig
        self._tmp.cleanup()

    @staticmethod
    def _t(side="buy", amount=1000.0, price=43.50):
        return {"side": side, "purpose": "entry", "level_index": 1, "level": -0.30,
                "grid_level": -0.30, "price": price, "amount": amount, "taker": True}

    def _bot(self, error=None):
        bot = make_bot([])
        bot.hedger = _PairHedger()
        bot.hedge_ok = True
        bot._recheck_at = None
        bot._persist_position = lambda: None
        bot.xau_bid, bot.xau_ask = 43.80, 43.81
        bot.venue_ticker = types.SimpleNamespace(bid=43.49, ask=43.50, mid=43.495)
        self.sent = []

        def place_ioc(side, units, price, reduce_only=False):
            if error is not None:
                raise error
            self.sent.append((side, units, price, reduce_only))
            return StubOrder(0.0, order_id="i1", status=OrderStatus.OPEN)
        bot.venue.place_ioc = place_ioc
        return bot

    def test_an_ioc_goes_out_at_the_level_price_and_hedges_nothing_itself(self):
        bot = self._bot()
        bot._fire_pair("grid-entry-L1", self._t())
        self.assertEqual(self.sent, [("buy", 1000.0, 43.50, False)])
        self.assertEqual(bot.hedger.submitted, [])           # fills hedge as they arrive
        rec = bot.orders["grid-entry-L1"]
        self.assertTrue(rec.ioc and rec.taker)
        self.assertEqual((rec.order_id, rec.amount), ("i1", 1000.0))
        self.assertAlmostEqual(bot.pos_units, 0.0)           # nothing booked from the reply

    def test_a_level_with_an_ioc_unsettled_is_not_fired_again(self):
        bot = self._bot()
        bot._fire_pair("grid-entry-L1", self._t())
        bot._fired_t["grid-entry-L1"] = 0.0                  # past the re-fire guard
        bot._fire_pair("grid-entry-L1", self._t())
        self.assertEqual(len(self.sent), 1)

    def test_the_ioc_is_settled_after_its_window_and_frees_the_level(self):
        bot = self._bot()
        bot.venue._order = StubOrder(240.0, order_id="i1", status=OrderStatus.CANCELED)
        bot._fire_pair("grid-entry-L1", self._t())
        bot._settle_iocs()
        self.assertIn("grid-entry-L1", bot.orders)            # not yet: the venue may still answer
        bot.orders["grid-entry-L1"].placed_t -= 1.0
        bot._settle_iocs()
        self.assertNotIn("grid-entry-L1", bot.orders)
        self.assertAlmostEqual(bot.pos_units, 240.0)          # what filled, once

    def test_a_refused_ioc_holds_the_level_and_latches_nothing(self):
        bot = self._bot(error=RuntimeError("Insufficient margin to place order"))
        bot._pause_entries = lambda t: setattr(bot, "_paused", True)
        bot._fire_pair("grid-entry-L1", self._t())
        self.assertNotIn("grid-entry-L1", bot.orders)
        self.assertTrue(getattr(bot, "_paused", False))
        self.assertIsNone(bot._pair_latched)
        self.assertEqual(bot.hedger.parity, [])               # no hedge went out to undo

    def test_paper_takes_the_depth_at_the_level_or_better(self):
        bot = self._bot()
        bot.feed = types.SimpleNamespace(get_book=lambda: {
            "asks": [[43.48, 300.0], [43.49, 500.0], [43.50, 400.0], [43.51, 9000.0]],
            "bids": [[43.47, 100.0]]})
        got = bot._paper_ioc_fill("buy", 1000.0, 43.50)
        self.assertAlmostEqual(got[0], 1000.0)               # 300 + 500 + 200 of the 400
        self.assertAlmostEqual(got[1], (300 * 43.48 + 500 * 43.49 + 200 * 43.50) / 1000)
        self.assertIsNone(bot._paper_ioc_fill("buy", 1000.0, 43.40))   # nothing that cheap
        part = bot._paper_ioc_fill("sell", 1000.0, 43.45)
        self.assertAlmostEqual(part[0], 100.0)                # only the bid at/above the level


class InverseLotUnitsTest(unittest.TestCase):
    """An INVERSE hedge (IbkrHedgeInverseGatewayClient, 2026-11-30): one
    contract hedges M x p**2 venue units, so the engine re-reads it and
    re-sizes the hedge on a real move, not on every wiggle."""

    def _bot(self, upl):
        bot = make_bot([])
        self.upl = upl
        bot.mt5 = types.SimpleNamespace(units_per_lot=lambda sym: self.upl)
        bot.fx_rate = 1.0
        bot._broker_contract = 52.66
        bot.contract_size = 52.66
        bot.hedger = types.SimpleNamespace(contract_size=52.66)
        bot._rederive_lot_gates = lambda: setattr(bot, "_gates", True)
        bot._hedge_dirty = False
        bot._lot_units_t = 0.0
        return bot

    def test_a_real_move_re_sizes_the_hedge(self):
        bot = self._bot(54.0)                   # yen weaker: one contract covers more
        bot._refresh_lot_units(1000.0)
        self.assertAlmostEqual(bot.contract_size, 54.0)
        self.assertAlmostEqual(bot.hedger.contract_size, 54.0)
        self.assertTrue(bot._hedge_dirty and bot._gates)

    def test_a_wiggle_and_a_too_early_read_change_nothing(self):
        bot = self._bot(52.67)                  # 0.02 %: under LOT_UNITS_MOVE
        bot._refresh_lot_units(1000.0)
        self.assertAlmostEqual(bot.contract_size, 52.66)
        self.upl = 60.0
        bot._refresh_lot_units(1010.0)          # inside LOT_UNITS_POLL_S
        self.assertAlmostEqual(bot.contract_size, 52.66)
        self.assertFalse(bot._hedge_dirty)

    def test_a_plain_hedge_client_is_never_asked(self):
        bot = make_bot([])
        bot.mt5 = types.SimpleNamespace()
        bot.contract_size = 100.0
        bot._refresh_lot_units(1000.0)
        self.assertEqual(bot.contract_size, 100.0)


class OneOrderPerPairTest(unittest.TestCase):
    """A pair that REDUCES the position is at most the oldest ticket it
    closes, so its quote leg is one broker order (2026-11-17 20:24: each
    10 oz exit closed two 5 oz tickets, two orders ~0.2 s apart)."""

    def _bot(self, pos, ticket):
        bot = make_bot([])
        bot._position_units = lambda: pos
        bot.venue = types.SimpleNamespace(
            amount_min=1.0, single_close_units=lambda side: ticket,
            amount_to_precision=lambda x: round(x, 2))
        return bot

    def test_an_exit_is_cut_to_the_oldest_ticket(self):
        self.assertEqual(self._bot(90.0, 5.0)._one_order_amount("k", "sell", 10.0), 5.0)
        self.assertEqual(self._bot(-90.0, 5.0)._one_order_amount("k", "buy", 10.0), 5.0)

    def test_a_ticket_as_large_as_the_order_leaves_it(self):
        self.assertEqual(self._bot(90.0, 10.0)._one_order_amount("k", "sell", 10.0), 10.0)
        self.assertEqual(self._bot(90.0, 30.0)._one_order_amount("k", "sell", 10.0), 10.0)

    def test_an_entry_and_other_connectors_are_untouched(self):
        self.assertEqual(self._bot(90.0, 5.0)._one_order_amount("k", "buy", 10.0), 10.0)   # adds
        self.assertEqual(self._bot(0.0, 5.0)._one_order_amount("k", "sell", 10.0), 10.0)   # flat
        self.assertEqual(self._bot(90.0, None)._one_order_amount("k", "sell", 10.0), 10.0) # no tickets

    def test_a_dust_ticket_does_not_shrink_the_order(self):
        self.assertEqual(self._bot(90.0, 0.5)._one_order_amount("k", "sell", 10.0), 10.0)

    def test_no_ticket_to_close_is_not_sent(self):
        """2026-11-18 19:02: the bot counted +1, Blueberry held nothing; the
        'exit' sell opened a -1 short. No opposite ticket = it would open
        a position, so it is not sent."""
        bot = self._bot(1.0, 0.0)
        self.assertIsNone(bot._one_order_amount("k", "sell", 1.0))
        self.assertIn("no_ticket_k_sell", bot._last_msgs)
        self.assertTrue(bot._bal_dirty)
        # an entry is not a reducing order: it goes
        self.assertEqual(self._bot(1.0, 0.0)._one_order_amount("k", "buy", 1.0), 1.0)


class FiredLevelHoldTest(unittest.TestCase):
    """A level that fired a market pair is HELD - not judged, so not armed -
    until MIN_ORDER_INTERVAL_S has passed and the trigger reads only samples
    taken after the fire; then it arms on the strict test alone (2026-11-17
    17:26: re-armed in the same second on the samples that had just fired,
    the 5 s pause held only the order, and the next clip went out on the
    release slack at -13.21 against a -13.2161 level)."""

    T = 1000.0

    def setUp(self):
        self._orig = (pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE,
                      pb.MIN_ORDER_INTERVAL_S, pb.BASIS_WINDOW_S, pb.BASIS_MID_WINDOW_S)
        pb.BASIS_TRIGGER, pb.BASIS_RELEASE, pb.MIN_ORDER_INTERVAL_S = True, 0.1, 5.0
        pb.BASIS_WINDOW_S, pb.BASIS_MID_WINDOW_S = 3.0, 60.0

    def tearDown(self):
        (pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE, pb.MIN_ORDER_INTERVAL_S,
         pb.BASIS_WINDOW_S, pb.BASIS_MID_WINDOW_S) = self._orig

    @staticmethod
    def _buy():
        return DesiredOrder(key="b", side="buy", purpose="entry", level_index=1,
                            level=-13.0, size=1.0)

    def _bot(self, buy_basis, t_from, t_to):
        bot = make_bot([])
        bot._basis_samples = deque()
        t = t_from
        while t <= t_to + 1e-9:
            bot._push_basis(t, buy_basis, buy_basis - 0.4)
            t += 0.5
        bot._basis_hold = {"b": self.T}            # "b" fired at T
        return bot

    def _gate(self, bot, now):
        with mock.patch("time.time", return_value=now):
            return [d.key for d in bot._basis_gate([self._buy()])]

    def test_min_max_held_through_the_pause_and_the_fired_window(self):
        pb.BASIS_TRIGGER_MODE = "min/max"
        bot = self._bot(-13.3, self.T - 70.0, self.T + 1.0)   # through the level all along
        self.assertEqual(self._gate(bot, self.T + 1.0), [])    # inside the 5 s pause
        self.assertFalse(bot._basis_armed.get("b"))
        bot = self._bot(-13.3, self.T - 70.0, self.T + 2.0)
        # past the pause, but the window still reaches back to the fire
        bot._basis_samples = deque(s for s in bot._basis_samples)
        bot._basis_samples.appendleft((self.T - 1.0, -13.3, -13.7))
        self.assertEqual(self._gate(bot, self.T + 6.0), [])
        # a whole window after the fire: arms and goes
        bot = self._bot(-13.3, self.T + 2.0, self.T + 6.0)
        self.assertEqual(self._gate(bot, self.T + 6.0), ["b"])
        self.assertNotIn("b", bot._basis_hold)

    def test_after_the_hold_only_the_strict_test_arms(self):
        pb.BASIS_TRIGGER_MODE = "min/max"
        # within the 0.1 release of the level but not through it: an ARMED
        # level would stay live; a held one, released, must not arm
        bot = self._bot(-12.95, self.T + 2.0, self.T + 6.0)
        bot._basis_armed["b"] = True
        self.assertEqual(self._gate(bot, self.T + 6.0), [])
        self.assertFalse(bot._basis_armed.get("b"))

    def test_mid_live_waits_for_a_sample_after_the_pause(self):
        pb.BASIS_TRIGGER_MODE = "mid+live"
        bot = self._bot(-13.3, self.T - 70.0, self.T + 4.5)   # 60 s mid through
        self.assertEqual(self._gate(bot, self.T + 4.9), [])    # in the pause
        self.assertEqual(self._gate(bot, self.T + 5.2), [])    # newest sample before T+5
        bot._push_basis(self.T + 5.5, -13.3, -13.7)
        self.assertEqual(self._gate(bot, self.T + 5.5), ["b"])

    def test_a_market_pair_reuses_the_active_window_after_the_pause(self):
        # market + market: held for MIN_ORDER_INTERVAL_S only, then judged on
        # the SAME active window - no wait for a fully refreshed one
        pb.BASIS_TRIGGER_MODE = "min/max"
        with mock.patch.object(pb, "MARKET_PAIR", True):
            bot = self._bot(-13.3, self.T - 70.0, self.T + 1.0)   # through all along
            self.assertEqual(self._gate(bot, self.T + 1.0), [])    # inside the pause
            # past the pause, the window still reaching back before the fire
            bot._basis_samples.appendleft((self.T - 1.0, -13.3, -13.7))
            self.assertEqual(self._gate(bot, self.T + 5.5), ["b"])
            self.assertNotIn("b", bot._basis_hold)

    def test_a_market_pair_rearms_only_on_the_strict_test(self):
        # within the 0.1 release but not through the level: no clip, even
        # though the level was armed when it fired (2026-11-17 17:26)
        pb.BASIS_TRIGGER_MODE = "min/max"
        with mock.patch.object(pb, "MARKET_PAIR", True):
            bot = self._bot(-12.95, self.T - 70.0, self.T + 6.0)
            bot._basis_armed["b"] = True
            self.assertEqual(self._gate(bot, self.T + 6.0), [])
            self.assertFalse(bot._basis_armed.get("b"))

    def test_a_level_never_fired_is_not_held(self):
        pb.BASIS_TRIGGER_MODE = "min/max"
        bot = self._bot(-13.3, self.T - 70.0, self.T + 1.0)
        bot._basis_hold = {}
        self.assertEqual(self._gate(bot, self.T + 1.0), ["b"])


class BasisMidLiveTest(unittest.TestCase):
    """BASIS_TRIGGER_MODE 'mid+live': an order arms only while BOTH the
    BASIS_MID_WINDOW_S average of the mid-mid basis AND the latest sample's
    side basis are through its level; held within BASIS_RELEASE of it."""

    def setUp(self):
        self._orig = (pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE,
                      pb.BASIS_MID_WINDOW_S)
        pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE = True, "mid+live", 0.1
        pb.BASIS_MID_WINDOW_S = 60.0

    def tearDown(self):
        (pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE,
         pb.BASIS_MID_WINDOW_S) = self._orig

    @staticmethod
    def _buy(level=-13.0):
        return DesiredOrder(key="b", side="buy", purpose="entry", level_index=1,
                            level=level, size=1.0)

    @staticmethod
    def _sell(level=-11.0):
        return DesiredOrder(key="s", side="sell", purpose="entry", level_index=1,
                            level=level, size=1.0)

    def _bot(self, mid, half=0.2, seconds=61, t0=100.0):
        """A bot fed one sample a second for ``seconds``: buy basis =
        mid + half (venue ask - hedge bid), sell basis = mid - half."""
        bot = make_bot([])
        bot._basis_samples = deque()
        for i in range(seconds):
            bot._push_basis(t0 + i, mid + half, mid - half)
        return bot

    def _push(self, bot, mid, half=0.2):
        t = bot._mid_samples[-1][0] + 1.0
        bot._push_basis(t, mid + half, mid - half)

    def test_the_mid_average_is_the_mean_of_buy_and_sell_basis(self):
        bot = self._bot(-13.5)
        self.assertAlmostEqual(bot.basis_mid_avg, -13.5)

    def test_no_mid_average_before_a_full_window(self):
        bot = self._bot(-14.0, seconds=30)
        self.assertIsNone(bot.basis_mid_avg)
        self.assertEqual(bot._basis_gate([self._buy()]), [])

    def test_both_through_arms(self):
        bot = self._bot(-13.5)                  # mid -13.5, buy basis -13.3
        self.assertEqual([d.key for d in bot._basis_gate([self._buy()])], ["b"])

    def test_the_mid_average_through_but_the_buy_basis_not(self):
        # mid -13.1 (through -13.0), but the buy basis pays the spread: -12.9
        bot = self._bot(-13.1)
        self.assertEqual(bot._basis_gate([self._buy()]), [])

    def test_the_live_basis_through_but_the_mid_average_not(self):
        # a minute at -12.5, then one sample far through: the average is not
        bot = self._bot(-12.5)
        self._push(bot, -15.0)
        self.assertGreater(bot.basis_mid_avg, -13.0)
        self.assertEqual(bot._basis_gate([self._buy()]), [])

    def test_a_sell_mirrors(self):
        bot = self._bot(-10.5)                  # mid -10.5, sell basis -10.7 >= -11
        self.assertEqual([d.key for d in bot._basis_gate([self._sell()])], ["s"])
        bot = self._bot(-10.9)                  # sell basis -11.1 < -11
        self.assertEqual(bot._basis_gate([self._sell()]), [])

    def test_held_within_the_release_then_released(self):
        bot = self._bot(-13.5)
        self.assertEqual(len(bot._basis_gate([self._buy()])), 1)      # armed
        self._push(bot, -13.15)        # buy basis -12.95: past the level, within 0.1
        self.assertEqual(len(bot._basis_gate([self._buy()])), 1)
        self._push(bot, -12.95)        # buy basis -12.75: 0.25 back inside
        self.assertEqual(bot._basis_gate([self._buy()]), [])
        self.assertFalse(bot._basis_armed.get("b"))

    def test_a_sampling_gap_restarts_the_mid_window(self):
        bot = self._bot(-14.0)
        self.assertIsNotNone(bot.basis_mid_avg)
        t = bot._mid_samples[-1][0] + pb.BASIS_MID_GAP_S + 5.0
        bot._push_basis(t, -13.8, -14.2)
        self.assertIsNone(bot.basis_mid_avg)
        self.assertEqual(bot._basis_gate([self._buy()]), [])

    def test_the_heartbeat_names_the_mid_average(self):
        bot = self._bot(-13.5)
        self.assertAlmostEqual(bot.basis_mid_avg, -13.5)
        self.assertEqual(pb.BASIS_MID_WINDOW_S, 60.0)


class BasisTriggerModeTest(unittest.TestCase):
    """BASIS_TRIGGER_MODE 'min/max': an order arms only when the WHOLE window
    is through its level (buy: the highest bid basis, sell: the lowest ask
    basis) and is released on the average as in 'avg'."""

    def setUp(self):
        self._orig = (pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE)
        pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE = True, "min/max", 0.25

    def tearDown(self):
        pb.BASIS_TRIGGER, pb.BASIS_TRIGGER_MODE, pb.BASIS_RELEASE = self._orig

    @staticmethod
    def _buy(level=-1.0):
        return DesiredOrder(key="b", side="buy", purpose="entry", level_index=1,
                            level=level, size=1.0)

    @staticmethod
    def _sell(level=1.0):
        return DesiredOrder(key="s", side="sell", purpose="entry", level_index=1,
                            level=level, size=1.0)

    def _bot(self, bids, asks):
        """A bot whose window holds these bid/ask basis samples, evenly
        spread over one full window."""
        bot = make_bot([])
        bot._basis_samples = deque()
        step = pb.BASIS_WINDOW_S / (len(bids) - 1)
        for i, (b, a) in enumerate(zip(bids, asks)):
            bot._push_basis(100.0 + i * step, b, a)
        return bot

    def test_extremes_are_published_with_the_averages(self):
        bot = self._bot([-2.0, -1.5, 0.5, -2.0, -2.0], [2.0, 2.0, -0.5, 1.5, 2.0])
        self.assertAlmostEqual(bot.basis_max_bid, 0.5)
        self.assertAlmostEqual(bot.basis_min_ask, -0.5)
        self.assertLess(bot.basis_avg_bid, -1.0)          # the average alone would arm

    def test_a_blip_through_the_average_does_not_arm(self):
        # one sample in the window is NOT through the buy's level: 'avg' arms
        # (average -1.4 <= -1), 'min/max' must not
        bot = self._bot([-2.0, -2.0, 0.5, -2.0, -1.5], [2.0] * 5)
        self.assertEqual(bot._basis_gate([self._buy()]), [])
        pb.BASIS_TRIGGER_MODE = "avg"
        self.assertEqual([d.key for d in bot._basis_gate([self._buy()])], ["b"])

    def test_the_whole_window_through_arms_both_sides(self):
        bot = self._bot([-1.2, -1.1, -1.5, -1.0, -1.3], [1.0, 1.4, 1.1, 1.2, 1.0])
        kept = bot._basis_gate([self._buy(), self._sell()])
        self.assertEqual({d.key for d in kept}, {"b", "s"})

    def test_a_sell_needs_the_lowest_ask_basis(self):
        bot = self._bot([0.0] * 5, [1.5, 1.5, 0.9, 1.5, 1.5])
        self.assertEqual(bot._basis_gate([self._sell()]), [])

    def test_armed_orders_release_on_the_average(self):
        bot = self._bot([-1.5] * 5, [2.0] * 5)
        self.assertEqual(len(bot._basis_gate([self._buy()])), 1)      # armed
        # one sample above the level: the max is through it, but the average
        # stays inside level + release -> still live
        bot._push_basis(100.0 + pb.BASIS_WINDOW_S + 0.25, -0.5, 2.0)
        self.assertGreater(bot.basis_max_bid, -1.0)
        self.assertEqual(len(bot._basis_gate([self._buy()])), 1)
        # the average itself retreats past level + release -> released
        for i in range(2, 30):
            bot._push_basis(100.0 + pb.BASIS_WINDOW_S + 0.25 * i, 0.0, 2.0)
        self.assertEqual(bot._basis_gate([self._buy()]), [])
        self.assertFalse(bot._basis_armed.get("b"))

    def test_no_coverage_no_extremes(self):
        bot = make_bot([])
        bot._basis_samples = deque()
        bot._push_basis(100.0, -2.0, 2.0)
        self.assertIsNone(bot.basis_max_bid)
        self.assertEqual(bot._basis_gate([self._buy()]), [])


class LimitOffsetTest(unittest.TestCase):
    """OPTIMIZE_LIMIT_OFFSET: an order (entry or exit) the basis average is
    already through is priced the offset inside the average, never past its
    own level; a missing average and None keep the level."""

    def setUp(self):
        self._orig = (pb.OPTIMIZE_LIMIT_OFFSET, pb.BASIS_TRIGGER, pb.BUY_MAX_SPREAD,
                      pb.SELL_MIN_SPREAD, pb.FUNDING_RATE_MAX_ABS, pb.LIVE_TRADING)
        pb.OPTIMIZE_LIMIT_OFFSET = 0.25
        pb.BASIS_TRIGGER = False
        pb.BUY_MAX_SPREAD = pb.SELL_MIN_SPREAD = pb.FUNDING_RATE_MAX_ABS = None
        pb.LIVE_TRADING = False

    def tearDown(self):
        (pb.OPTIMIZE_LIMIT_OFFSET, pb.BASIS_TRIGGER, pb.BUY_MAX_SPREAD,
         pb.SELL_MIN_SPREAD, pb.FUNDING_RATE_MAX_ABS, pb.LIVE_TRADING) = self._orig

    @staticmethod
    def _d(side, purpose, level):
        return DesiredOrder(key=f"{side}-{purpose[0]}", side=side, purpose=purpose,
                            level_index=1, level=level, size=1.0)

    def test_buy_entry_through_the_market_is_priced_off_the_average(self):
        bot = make_bot([])
        bot.basis_avg_bid = -10.0
        self.assertAlmostEqual(bot._quote_level(self._d("buy", "entry", -8.0)), -9.75)
        bot.basis_avg_bid = -8.1                   # through, but by < the offset
        self.assertAlmostEqual(bot._quote_level(self._d("buy", "entry", -8.0)), -8.0)
        bot.basis_avg_bid = -7.0                   # not through: the level
        self.assertAlmostEqual(bot._quote_level(self._d("buy", "entry", -8.0)), -8.0)

    def test_sell_entry_mirrors(self):
        bot = make_bot([])
        bot.basis_avg_ask = 10.0
        self.assertAlmostEqual(bot._quote_level(self._d("sell", "entry", 8.0)), 9.75)
        bot.basis_avg_ask = 8.1
        self.assertAlmostEqual(bot._quote_level(self._d("sell", "entry", 8.0)), 8.0)
        bot.basis_avg_ask = 7.0
        self.assertAlmostEqual(bot._quote_level(self._d("sell", "entry", 8.0)), 8.0)

    def test_exits_follow_the_same_rule(self):
        bot = make_bot([])
        # a long's take-profit SELL at −6 while the ask basis averages −4:
        # priced 0.25 inside the average, never below its level
        bot.basis_avg_ask = -4.0
        self.assertAlmostEqual(bot._quote_level(self._d("sell", "exit", -6.0)), -4.25)
        bot.basis_avg_ask = -5.9
        self.assertAlmostEqual(bot._quote_level(self._d("sell", "exit", -6.0)), -6.0)
        # a short's cover BUY at +6 while the bid basis averages +4
        bot.basis_avg_bid = 4.0
        self.assertAlmostEqual(bot._quote_level(self._d("buy", "exit", 6.0)), 4.25)

    def test_no_average_and_off_keep_the_level(self):
        bot = make_bot([])
        bot.basis_avg_bid = bot.basis_avg_ask = None
        self.assertEqual(bot._quote_level(self._d("buy", "entry", -8.0)), -8.0)
        self.assertEqual(bot._quote_level(self._d("sell", "exit", -6.0)), -6.0)
        pb.OPTIMIZE_LIMIT_OFFSET = None
        bot.basis_avg_bid, bot.basis_avg_ask = -10.0, -4.0
        self.assertEqual(bot._quote_level(self._d("buy", "entry", -8.0)), -8.0)
        self.assertEqual(bot._quote_level(self._d("sell", "exit", -6.0)), -6.0)

    def test_sync_quotes_prices_the_intent_off_the_offset_level(self):
        pb.OPTIMIZE_LIMIT_OFFSET = 0.3
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        bot.venue.price_tick = 0.1
        bot.xau_bid, bot.xau_ask = 4460.0, 4460.2
        # the ask well above the offset price, so the maker clamp is idle
        bot.venue_ticker = types.SimpleNamespace(mid=4450.5, bid=4450.4, ask=4450.6)
        bot.basis_avg_bid = -10.0
        bot._target_orders = lambda: [self._d("buy", "entry", -8.0)]
        bot._sync_quotes()
        it = bot.intents["buy-e"]
        self.assertAlmostEqual(it["level"], -9.7)          # avg −10 + 0.3
        self.assertAlmostEqual(it["grid_level"], -8.0)     # the grid's own level
        self.assertAlmostEqual(it["price"], 4450.3)        # MT5 bid − 9.7
        self.assertIn("priced off the basis avg", bot._offset_note(it))
        self.assertEqual(bot._offset_note({**it, "level": -8.0}), "")

    # OPTIMIZE_LIMIT_TAKER = False: a taker order is priced AT its level, to
    # cross and fill there (2026-09-28, xyz:EUR: a taker S2 sell at level
    # +0.0006 rested at the +0.0007 average, unfilled, the spread at +0.00057)
    def test_a_taker_order_can_keep_its_level(self):
        orig = pb.OPTIMIZE_LIMIT_TAKER
        try:
            bot = make_bot([])
            bot.basis_avg_ask = 10.0
            d = self._d("sell", "entry", 8.0)
            pb.OPTIMIZE_LIMIT_TAKER = True                   # the default: as before
            self.assertAlmostEqual(bot._quote_level(d, taker=True), 9.75)
            pb.OPTIMIZE_LIMIT_TAKER = False
            self.assertAlmostEqual(bot._quote_level(d, taker=True), 8.0)   # the level
            self.assertAlmostEqual(bot._quote_level(d, taker=False), 9.75) # makers: still
        finally:
            pb.OPTIMIZE_LIMIT_TAKER = orig

    def test_sync_quotes_prices_a_taker_entry_at_its_level(self):
        orig = (pb.OPTIMIZE_LIMIT_TAKER, pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT)
        try:
            pb.OPTIMIZE_LIMIT_OFFSET, pb.OPTIMIZE_LIMIT_TAKER = 0.3, False
            pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT = True, False
            bot = make_bot([])
            bot.venue = StubVenue(StubExchange())
            bot.venue.price_tick = 0.1
            bot.xau_bid, bot.xau_ask = 4460.0, 4460.2
            bot.venue_ticker = types.SimpleNamespace(mid=4450.5, bid=4450.4, ask=4450.6)
            bot.basis_avg_bid, bot.basis_avg_ask = -10.0, 4.0
            bot._target_orders = lambda: [self._d("buy", "entry", -8.0),   # taker
                                          self._d("sell", "exit", -6.0)]   # maker
            bot._sync_quotes()
            entry, exit_ = bot.intents["buy-e"], bot.intents["sell-e"]
            self.assertTrue(entry["taker"])
            self.assertAlmostEqual(entry["level"], -8.0)       # its level, not −9.7
            self.assertEqual(bot._offset_note(entry), "")
            self.assertFalse(exit_["taker"])
            self.assertAlmostEqual(exit_["level"], 3.7)        # maker: avg 4 − 0.3
        finally:
            pb.OPTIMIZE_LIMIT_TAKER, pb.ALLOW_TAKER_ENTRY, pb.ALLOW_TAKER_EXIT = orig


class LoopTest(unittest.TestCase):
    """The event-loop turn (_loop_once): a fill is hedged and re-quoted at
    once, price events run the quote pass under a QUOTE_THROTTLE_S coalescing
    throttle, and a quiet market still gets the QUOTE_REFRESH_INTERVAL_S
    fallback pass. Wall-clock is faked; the wake flag is always set so no
    turn sleeps."""

    def setUp(self):
        self._orig = (pb.QUOTE_THROTTLE_S, pb.QUOTE_REFRESH_INTERVAL_S,
                      pb.MT5_TICK_POLL_S, pb.TICK_INTERVAL_S)
        pb.QUOTE_THROTTLE_S, pb.QUOTE_REFRESH_INTERVAL_S = 0.05, 0.1
        pb.MT5_TICK_POLL_S, pb.TICK_INTERVAL_S = 0.01, 1e9
        self.clock = [100.0]
        self._clock_patch = mock.patch("time.time", side_effect=lambda: self.clock[0])
        self._clock_patch.start()

    def tearDown(self):
        self._clock_patch.stop()
        (pb.QUOTE_THROTTLE_S, pb.QUOTE_REFRESH_INTERVAL_S,
         pb.MT5_TICK_POLL_S, pb.TICK_INTERVAL_S) = self._orig

    def _bot(self):
        bot = make_bot([])
        bot._wake = threading.Event()
        bot.fill_q = queue.Queue()
        bot._bbo_seen = 0
        bot._last_pass_t = 0.0
        bot._pass_pending = False
        bot._pass_due_t = 0.0
        bot._tick_t = 0.0
        bot._mt5_sig = None
        bot.feed = types.SimpleNamespace(counters={"tickers": 0})
        bot.mt5_tick = [4460.0, 4460.2]
        bot.mt5 = types.SimpleNamespace(get_ticker=lambda sym: types.SimpleNamespace(
            bid=bot.mt5_tick[0], ask=bot.mt5_tick[1],
            raw={"time_msc": int(bot.mt5_tick[0] * 1000)}))
        bot.passes, bot.fills = [], []

        def fast_pass(now, xau=None):          # the real one stores the sig
            bot.passes.append(now)
            bot._mt5_sig = (xau.bid, xau.ask, xau.raw["time_msc"])
        bot.fast_pass = fast_pass
        bot._process_fill_events = lambda first: bot.fills.append(first)
        bot.tick = lambda now: None
        return bot

    def _turn(self, bot, t):
        self.clock[0] = t
        bot._wake.set()                        # never block in the tests
        bot._loop_once()

    def test_in_event_mode_a_fill_goes_to_the_hedger_first_and_the_loop_only_verifies(self):
        """HEDGE_MODE = 'event': the feed callback hands the fill to the
        hedger before the loop wakes; the loop's own hedge on that fill
        does not send anything — it books what the hedger executed and
        arms the reconciler's re-check (the deferred parity check)."""
        bot = make_bot()
        submitted, placed = [], []
        bot.hedger = types.SimpleNamespace(submit=submitted.append,
                                           status=lambda: {"idle": True})
        bot.fill_q = queue.Queue()
        bot._wake = threading.Event()
        bot._hedge_results = queue.Queue()
        bot._recheck_at = None
        bot._next_check_at = 0.0
        bot.hedge_ok = False                   # a latch from an earlier failure...
        bot.mt5 = types.SimpleNamespace(place_order=lambda *a, **k: placed.append(a))
        bot.venue.read_position = lambda: placed.append("VENUE READ")
        bot.day, bot.mt5_ledger = pb.DayBook(), pb.Ledger()
        bot.contract_size, bot.xau_bid, bot.xau_ask = 100.0, 4300.0, 4300.5
        bot.volume_step, bot.volume_min = 0.01, 0.01
        bot._report_deals_dirty = False
        bot.counters["hedges"] = 0
        bot.mt5_net_units = 3.0
        tr = types.SimpleNamespace(trade_id="t1", symbol="BASE/USD:USD")
        bot._on_ws_fill(tr)
        self.assertEqual(submitted, [tr])       # the hedger saw it first
        self.assertIs(bot.fill_q.get_nowait(), tr)
        # the hedger reports an executed order; the loop's fill hedge books it
        order = types.SimpleNamespace(order_id="T1", raw={"price": 4300.0})
        bot._on_event_hedge(pb.OrderSide.SELL, 0.02, order, -2.0, 12.0, 1)
        bot._hedge_dirty = True
        bot._hedge(source="fill")
        self.assertEqual(placed, [], "the loop hedged (or read the venue) on a fill in event mode")
        self.assertEqual(bot.counters["hedges"], 1)
        self.assertTrue(bot.hedge_ok)           # ...lifted by the booked hedge
        self.assertIsNotNone(bot._recheck_at)  # the deferred parity check is armed
        self.assertAlmostEqual(bot._recheck_at - time.time(), pb.RECONCILE_RECHECK_DELAY_S, delta=1.0)
        self.assertFalse(bot._hedge_dirty)
        # booking armed the settle: the pairing and the cached net follow on
        # the loop once the terminal lists the ticket — never on the hedger
        self.assertTrue(bot._mt5_settle_until)
        self.assertEqual(bot._mt5_settle_prev, 3.0)
        # a failure on the hedger's thread latches exactly as the parity hedge does
        bot._on_event_hedge_failed(RuntimeError("no money"))
        self.assertFalse(bot.hedge_ok)
        # startup / reconcile still hedge by PARITY through the same method
        bot.hedger = None
        bot.mt5.get_positions = lambda sym: []
        pb.LIVE_TRADING, live = False, pb.LIVE_TRADING
        try:
            bot.mt5_net_units = 0.0
            bot.venue_pos_units = -3.0
            bot._hedge(source="reconcile")     # dry: logs what it would do, no send
        finally:
            pb.LIVE_TRADING = live
        self.assertEqual(placed, [])

    def test_fill_is_hedged_and_requoted_at_once(self):
        bot = self._bot()
        self._turn(bot, 100.0)                 # first turn: the tick is new
        self.assertEqual(bot.passes, [100.0])
        bot.fill_q.put("fill-1")
        self._turn(bot, 100.01)                # 10 ms later: inside the throttle
        self.assertEqual(bot.fills, ["fill-1"])
        self.assertEqual(bot.passes, [100.0, 100.01])   # unthrottled re-quote

    def test_price_events_are_throttled_and_coalesced(self):
        bot = self._bot()
        self._turn(bot, 100.0)
        bot.mt5_tick[0] = 4460.1               # MT5 tick 20 ms later: deferred
        self._turn(bot, 100.02)
        self.assertEqual(bot.passes, [100.0])
        self.assertTrue(bot._pass_pending)
        bot.feed.counters["tickers"] += 1      # a BBO push joins the pending pass
        self._turn(bot, 100.03)
        self.assertEqual(bot.passes, [100.0])
        self._turn(bot, 100.05)                # the throttle lapses: one pass
        self.assertEqual(bot.passes, [100.0, 100.05])
        self.assertFalse(bot._pass_pending)
        self._turn(bot, 100.06)                # nothing new: no pass
        self.assertEqual(bot.passes, [100.0, 100.05])

    def test_bbo_push_after_the_throttle_runs_at_once(self):
        bot = self._bot()
        self._turn(bot, 100.0)
        bot.feed.counters["tickers"] += 1
        self._turn(bot, 100.07)
        self.assertEqual(bot.passes, [100.0, 100.07])

    def test_quiet_market_gets_the_fallback_pass(self):
        bot = self._bot()
        self._turn(bot, 100.0)
        for t in (100.02, 100.05, 100.08):     # no tick, no push: nothing
            self._turn(bot, t)
        self.assertEqual(bot.passes, [100.0])
        self._turn(bot, 100.11)                # QUOTE_REFRESH_INTERVAL_S later
        self.assertEqual(bot.passes, [100.0, 100.11])


class SpreadSamplingTest(unittest.TestCase):
    """The engine's 1 s spread sampler — every strategy's dashboard series
    (and the Bollinger bands) come from these samples."""

    def _bot(self):
        bot = make_bot()
        bot._samples = deque(maxlen=1000)
        bot._sample_t = 0.0
        bot._samples_persist_t = time.time()   # no persist unless forced
        bot.spread_now = -5.0
        return bot

    def test_one_sample_per_second(self):
        bot = self._bot()
        t0 = time.time()
        bot._sample_spread(t0)
        bot._sample_spread(t0 + 0.1)           # same second: deduped
        bot._sample_spread(t0 + 1.05)
        self.assertEqual(len(bot._samples), 2)
        self.assertAlmostEqual(bot._samples[-1][1], -5.0)

    def test_persist_and_reload_round_trip(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(pb, "SAMPLES_FILE", tmp / "spread_1s.json"):
            bot = self._bot()
            t0 = time.time()
            bot._sample_spread(t0)
            bot._samples_persist_t = 0.0       # force the periodic persist
            bot._sample_spread(t0 + 1.0)
            self.assertTrue((tmp / "spread_1s.json").exists())
            bot2 = self._bot()
            bot2._samples.clear()
            bot2._load_samples()
            self.assertEqual(len(bot2._samples), 2)
            self.assertAlmostEqual(bot2._samples[-1][1], -5.0)

    def test_the_bid_and_ask_basis_ride_with_each_sample_and_survive_a_restart(self):
        """The chart draws the bid / ask basis instead of the mid: each 1 s
        sample stores the latest pair, when it is fresh, beside the mid."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(pb, "SAMPLES_FILE", tmp / "spread_1s.json"):
            bot = self._bot()
            bot._basis_1s = deque(maxlen=1000)
            t0 = time.time()
            bot._basis_now = (t0, 8.86, 9.07)               # what _push_basis keeps
            bot._sample_spread(t0)
            bot._basis_now = (t0 - 60.0, 1.0, 2.0)          # a stale pair
            bot._sample_spread(t0 + 1.0)
            self.assertEqual(list(bot._basis_1s), [(t0, 8.86, 9.07)])
            self.assertEqual(len(bot._samples), 2)          # the mid always
            bot._persist_samples()
            data = json.loads((tmp / "spread_1s.json").read_text(encoding="utf-8"))
            self.assertEqual(data["basis"], [[round(t0, 2), 8.86, 9.07]])
            self.assertEqual(data["basis_mode"], pb.BASIS_MODE)
            bot2 = self._bot()
            bot2._samples.clear()
            bot2._load_samples()
            self.assertEqual([(b, a) for _t, b, a in bot2._basis_1s], [(8.86, 9.07)])
            with mock.patch.object(pb, "BASIS_MODE", "mid-mid"):   # another mode:
                bot3 = self._bot()                                  # not reloaded
                bot3._samples.clear()
                bot3._load_samples()
                self.assertEqual(list(bot3.__dict__.get("_basis_1s") or []), [])
                self.assertEqual(len(bot3._samples), 2)


class EntryCapacityTest(unittest.TestCase):
    """How much a NEW entry may be — the one calculation that differs
    fundamentally between a perpetual and spot (venue.py)."""

    def test_perp_sizes_to_available_margin(self):
        # 4400 USD/unit x 2 % IM x safety 2 = 176 USD of margin per unit
        v = StubVenue(kind="swap", available_margin=176.0)
        self.assertAlmostEqual(v.entry_capacity("buy", 4400.0, 2.0), 1.0)
        v.available_margin = 88.0
        self.assertAlmostEqual(v.entry_capacity("buy", 4400.0, 2.0), 0.5)
        v.available_margin = 0.0
        self.assertAlmostEqual(v.entry_capacity("buy", 4400.0, 2.0), 0.0)
        v.available_margin = None                    # unknown: the venue judges
        self.assertIsNone(v.entry_capacity("buy", 4400.0, 2.0))

    def test_spot_buys_off_the_quote_balance(self):
        v = StubVenue(kind="spot", free_quote=8800.0)
        self.assertAlmostEqual(v.entry_capacity("buy", 4400.0, 1.0), 2.0)
        self.assertAlmostEqual(v.entry_capacity("buy", 4400.0, 2.0), 1.0)  # safety
        v.free_quote = None
        self.assertIsNone(v.entry_capacity("buy", 4400.0, 1.0))

    def test_spot_sells_only_what_it_holds(self):
        v = StubVenue(kind="spot", free_base=0.75)
        self.assertAlmostEqual(v.entry_capacity("sell", 4400.0, 2.0), 0.75)
        v.free_base = 0.0
        self.assertAlmostEqual(v.entry_capacity("sell", 4400.0, 1.0), 0.0)

    def test_a_placed_entry_reduces_the_cached_head_room(self):
        v = StubVenue(kind="swap", available_margin=1000.0)
        v.note_entry_placed(1.0, 4400.0)             # 4400 x 2 % = 88 USD
        self.assertAlmostEqual(v.available_margin, 912.0)
        s = StubVenue(kind="spot", free_quote=10_000.0)
        s.note_entry_placed(1.0, 4400.0)
        self.assertAlmostEqual(s.free_quote, 5600.0)

    def test_a_spot_sell_entry_locks_base_not_quote(self):
        s = StubVenue(kind="spot", free_base=10_000.0, free_quote=5_000.0)
        s.note_entry_placed(4_000.0, 0.925, side="sell")
        self.assertAlmostEqual(s.free_base, 6_000.0)
        self.assertAlmostEqual(s.free_quote, 5_000.0)
        s.note_entry_released(4_000.0, 0.925, side="sell")   # cancelled unfilled
        self.assertAlmostEqual(s.free_base, 10_000.0)

    def test_a_spot_fill_frees_what_it_received_at_once(self):
        # 2026-12-04 OKX USDC/EUR: an exit bought back 10,000 USDC and the
        # short re-entry a second later was skipped on the pre-fill 6.4e-07
        s = StubVenue(kind="spot", free_base=6.4e-07, free_quote=100.0)
        s.note_spot_fill("buy", 10_000.0, 0.92579)
        self.assertAlmostEqual(s.entry_capacity("sell", 0.9258, 1.05), 10_000.0, places=3)
        s.note_spot_fill("sell", 10_000.0, 0.9258)            # sold: EUR comes in
        self.assertAlmostEqual(s.free_quote, 100.0 + 9_258.0)
        s.taker_fee = 0.001                                    # net of the larger fee
        s.note_spot_fill("buy", 1_000.0, 0.9258)
        self.assertAlmostEqual(s.free_base, 10_000.0 + 6.4e-07 + 999.0, places=3)
        p = StubVenue(kind="swap", available_margin=1000.0)     # a perp: untouched
        p.note_spot_fill("buy", 1.0, 4400.0)
        self.assertAlmostEqual(p.available_margin, 1000.0)

    def test_spot_has_no_reduce_only_or_funding(self):
        self.assertFalse(StubVenue(kind="spot").supports_reduce_only)
        self.assertFalse(StubVenue(kind="spot").supports_funding)
        self.assertTrue(StubVenue(kind="swap").supports_reduce_only)
        self.assertTrue(StubVenue(kind="swap").supports_funding)


class HedgerHandOffTest(unittest.TestCase):
    """The parity path keeps the event hedger's residue in step (hedger.py,
    TWO BOOKS), and the MT5 book is read only once the terminal lists a
    hedge it just sent."""

    def _bot(self, logs=None):
        bot = make_bot(logs)
        calls = []
        bot.hedger = types.SimpleNamespace(
            rebase=lambda units, why: calls.append(("rebase", round(units, 6), why)),
            parity_sent=lambda units, why: calls.append(("sent", round(units, 6), why)),
            quiet=lambda now=None: bot._hedger_quiet,
            status=lambda: {"idle": True})
        bot._hedger_quiet = True
        bot.contract_size, bot.volume_step, bot.volume_min = 100.0, 0.01, 0.01
        bot.mt5 = types.SimpleNamespace(place_order=lambda *a, **k: None)
        bot._read_mt5_net_units = lambda: 2.0
        bot.hedge_ok = False
        return bot, calls

    def test_startup_parity_seeds_the_residue_and_a_reconcile_hedge_is_relative(self):
        bot, calls = self._bot()
        pb.LIVE_TRADING, live = False, pb.LIVE_TRADING   # dry: nothing sent, hand-offs still made
        try:
            bot.venue_pos_units = -2.511                   # the 2026-09-22 15:58 restart
            bot._hedge(source="startup")
            self.assertEqual(calls, [("rebase", 0.511, "startup parity")])
            self.assertTrue(bot.hedge_ok)
            calls.clear()
            bot.venue_pos_units = -3.511                   # startup with a lot to send: seed = what is LEFT
            bot._hedge(source="startup")
            self.assertEqual(calls, [("rebase", 0.511, "startup parity")])
            calls.clear()
            bot._hedge(source="reconcile")                 # the reconciler: relative only
            self.assertEqual(calls, [("sent", 1.0, "reconcile hedge")])
            calls.clear()
            bot.venue_pos_units = -2.511
            bot._hedge(source="reconcile")                 # sub-lot from the reconciler: no hand-off
            self.assertEqual(calls, [])
        finally:
            pb.LIVE_TRADING = live

    def test_a_parity_read_rebases_the_hedger_only_while_it_is_quiet(self):
        bot, calls = self._bot()
        bot._parity_drift_units = lambda settle=True: -0.004
        bot._recheck_at = None
        bot._next_check_at = 0.0
        bot.counters["reconcile_checks"] = 0
        bot._reconcile(time.time())                         # periodic: in sync
        self.assertEqual(calls, [("rebase", 0.004, "periodic parity")])
        self.assertTrue(bot.hedge_ok)
        calls.clear()
        bot._hedger_quiet = False                           # a fill could be in flight: skipped
        bot._recheck_at = time.time() - 1.0
        bot._reconcile(time.time())                         # re-check: drift cleared
        self.assertEqual(calls, [])
        bot._hedger_quiet = True
        bot._recheck_at = time.time() - 1.0
        bot._reconcile(time.time())
        self.assertEqual(calls, [("rebase", 0.004, "re-check parity")])

    def test_the_mt5_book_settles_once_the_terminal_lists_the_hedge(self):
        logs = []
        bot, _calls = self._bot(logs)
        reads = deque([3.0, 3.0, 2.0, 2.0])
        bot._read_mt5_net_units = lambda: reads[0] if len(reads) == 1 else reads.popleft()
        compactions = []
        bot._compact_mt5_book = lambda: compactions.append(1)
        bot.mt5_net_units = 3.0
        t0 = time.time()
        bot._arm_mt5_settle(3.0)
        bot._settle_mt5_book(t0)                            # terminal still shows 3.0: wait
        bot._settle_mt5_book(t0 + 0.05)
        self.assertEqual(compactions, [])
        self.assertEqual(bot.mt5_net_units, 3.0)
        self.assertTrue(bot._mt5_settle_until)
        bot._settle_mt5_book(t0 + 0.1)                      # the ticket is listed: pair + cache
        self.assertEqual(compactions, [1])
        self.assertEqual(bot.mt5_net_units, 2.0)
        self.assertFalse(bot._mt5_settle_until)
        bot._settle_mt5_book(t0 + 0.2)                      # nothing armed: no read, no work
        self.assertEqual(compactions, [1])
        # the wait is bounded: past it the book is compacted and cached as read
        reads.clear(); reads.extend([2.0, 2.0])
        bot._arm_mt5_settle(2.0)
        bot._settle_mt5_book(time.time() + pb.MT5_SETTLE_WAIT_S + 1.0)
        self.assertEqual(compactions, [1, 1])
        self.assertFalse(bot._mt5_settle_until)
        self.assertTrue(any("MT5 net still" in m for m in logs))


class DailyLimitWiringTest(unittest.TestCase):
    """The engine side of the daily limits: fills and hedges feed the day's
    book, a breach composes into the entry gate, and the gate's two sources
    (margin, daily limits) never overwrite each other."""

    def setUp(self):
        self._orig = (pb.MAX_DAILY_LOSS_USD, pb.MAX_DAILY_VENUE_VOLUME_USD,
                      pb.MAX_DAILY_MT5_VOLUME_USD, pb.BASIS_TRIGGER,
                      pb.BUY_MAX_SPREAD, pb.SELL_MIN_SPREAD,
                      pb.FUNDING_RATE_MAX_ABS)
        pb.MAX_DAILY_LOSS_USD = pb.MAX_DAILY_VENUE_VOLUME_USD = None
        pb.MAX_DAILY_MT5_VOLUME_USD = None
        pb.BASIS_TRIGGER = False
        pb.BUY_MAX_SPREAD = pb.SELL_MIN_SPREAD = pb.FUNDING_RATE_MAX_ABS = None

    def tearDown(self):
        (pb.MAX_DAILY_LOSS_USD, pb.MAX_DAILY_VENUE_VOLUME_USD,
         pb.MAX_DAILY_MT5_VOLUME_USD, pb.BASIS_TRIGGER, pb.BUY_MAX_SPREAD,
         pb.SELL_MIN_SPREAD, pb.FUNDING_RATE_MAX_ABS) = self._orig

    def test_booked_fill_feeds_the_perp_ledger_and_the_days_volume(self):
        bot = make_bot([])
        rec = resting(key="boll-entry", side="buy", purpose="entry", amount=2.0)
        rec.price = 4400.0
        rec.ws_cum = 2.0
        bot._book(rec, "ws")
        self.assertAlmostEqual(bot.day.venue_volume_usd, 8800.0)
        self.assertAlmostEqual(bot.venue_ledger.inv_units, 2.0)
        self.assertEqual(bot.day.realized_venue_usd, 0.0)      # opening: nothing realized
        out = resting(key="boll-exit", side="sell", purpose="exit", amount=1.0)
        out.price, out.ws_cum = 4410.0, 1.0
        bot._book(out, "ws")
        self.assertAlmostEqual(bot.day.realized_venue_usd, 10.0)
        self.assertAlmostEqual(bot.day.venue_volume_usd, 8800.0 + 4410.0)

    def test_hedge_execution_feeds_the_mt5_ledger_in_usd(self):
        bot = make_bot([])
        bot.contract_size = 100.0
        order = types.SimpleNamespace(raw={"price": 4405.0}, order_id="m1")
        bot._book_hedge(pb.OrderSide.SELL, 0.02, order)       # 2 units short hedge
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 2 * 4405.0)
        self.assertAlmostEqual(bot.mt5_ledger.inv_units, -2.0)
        back = types.SimpleNamespace(raw={"price": 4395.0}, order_id="m2")
        bot._book_hedge(pb.OrderSide.BUY, 0.01, back)         # cover 1 units lower
        self.assertAlmostEqual(bot.day.realized_mt5_usd, 10.0)

    def test_swap_terms_are_re_read_periodically(self):
        """Brokers revise swaps: the terms are re-read every SWAP_REFRESH_S,
        a failed read keeps the last ones."""
        bot = make_bot([])
        bot.mt5_swap = {"mode": 1, "long": -5.0, "short": 1.0, "point": 0.01,
                        "rollover3days": 3}
        info = {"swap_mode": 1, "swap_long": -6.5, "swap_short": 1.5, "point": 0.01,
                "swap_rollover3days": 3}
        bot.mt5 = types.SimpleNamespace(get_symbol_specs=lambda sym: {"raw": info})
        bot._refresh_swap(1000.0)                    # first call: the start's read stands
        self.assertEqual(bot.mt5_swap["long"], -5.0)
        bot._refresh_swap(1000.0 + pb.SWAP_REFRESH_S - 1)
        self.assertEqual(bot.mt5_swap["long"], -5.0)
        bot._refresh_swap(1000.0 + pb.SWAP_REFRESH_S)
        self.assertEqual((bot.mt5_swap["long"], bot.mt5_swap["short"]), (-6.5, 1.5))

        def boom(sym):
            raise ConnectionError("terminal busy")
        bot.mt5.get_symbol_specs = boom
        bot._refresh_swap(1000.0 + 2 * pb.SWAP_REFRESH_S)
        self.assertEqual(bot.mt5_swap["long"], -6.5)

    def test_a_hedge_priced_in_another_currency_is_booked_in_usd(self):
        """xyz:JPY vs USDJPY: the hedge is sized through the FX rate
        (contract_size = 100,000 / 150 venue units a lot), so the day's
        volume and realized PnL — what the USD caps judge — come out in USD
        with no second division by the rate (they were 150x too small)."""
        bot = make_bot([])
        bot.fx_rate = 150.0                                     # JPY per USD
        bot.contract_size = 100_000.0 / (pb.HEDGE_RATIO * bot.fx_rate)
        bot._book_hedge(pb.OrderSide.SELL, 0.02,
                        types.SimpleNamespace(raw={"price": 150.0}, order_id="j1"))
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 2_000.0)       # 0.02 lot = 2,000 USD
        bot._book_hedge(pb.OrderSide.BUY, 0.01,
                        types.SimpleNamespace(raw={"price": 149.0}, order_id="j2"))
        # 1,000 USD short covered 1 JPY lower = 1,000 JPY = 6.67 USD
        self.assertAlmostEqual(bot.day.realized_mt5_usd, 1_000.0 / 150.0)

    def test_hedge_without_a_venue_price_falls_back_to_the_tick(self):
        bot = make_bot([])
        bot.contract_size = 100.0
        bot.xau_bid, bot.xau_ask = 4400.0, 4400.5
        bot._book_hedge(pb.OrderSide.SELL, 0.01, types.SimpleNamespace(raw={}))
        self.assertAlmostEqual(bot.mt5_ledger.avg_cost, 4400.0)   # sold at the bid

    def test_the_startup_hedge_is_booked_from_a_fresh_tick(self):
        """2026-12-01: at startup no MT5 tick is cached and the order had no
        price - the 0.17 lot startup hedge was missing from the day's volume."""
        bot = make_bot([])
        bot.contract_size = 100.0
        bot.xau_bid = bot.xau_ask = None
        bot.mt5 = types.SimpleNamespace(
            get_ticker=lambda s: types.SimpleNamespace(bid=4400.0, ask=4400.5))
        bot._book_hedge(pb.OrderSide.SELL, 0.01, types.SimpleNamespace(raw={}))
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 4400.0)
        self.assertAlmostEqual(bot._mt5_px(pb.OrderSide.BUY), 4400.5)

    def _eur_quoted(self, bot, eurusd=1.08):
        bot.venue = types.SimpleNamespace(quote="EUR")
        bot.mt5 = types.SimpleNamespace(
            get_ticker=lambda s: (types.SimpleNamespace(bid=eurusd, ask=eurusd)
                                  if s == "EURUSD" else None))
        bot.__dict__.pop("_q2usd_hit", None)

    def test_a_eur_quoted_venue_counts_its_pnl_and_volume_in_usd(self):
        """USDC/EUR: the ledgers book in EUR price numbers; the day's book
        (what the USD limits judge) takes them to USD at EURUSD."""
        bot = make_bot([])
        self._eur_quoted(bot)
        self.assertAlmostEqual(bot._q2usd(), 1.08)
        bot.contract_size = 1000.0
        bot._book_hedge(pb.OrderSide.SELL, 1.0, types.SimpleNamespace(raw={"price": 0.92}))
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 1000.0 * 0.92 * pb.HEDGE_RATIO * 1.08)
        bot._book_hedge(pb.OrderSide.BUY, 1.0, types.SimpleNamespace(raw={"price": 0.91}))
        self.assertAlmostEqual(bot.day.realized_mt5_usd, 1000.0 * 0.01 * pb.HEDGE_RATIO * 1.08)

    def test_a_usd_quote_or_no_rate_leaves_figures_as_they_are(self):
        bot = make_bot([])
        bot.venue = types.SimpleNamespace(quote="USDC")
        self.assertEqual(bot._q2usd(), 1.0)
        self._eur_quoted(bot)
        bot.mt5 = types.SimpleNamespace(get_ticker=lambda s: None)    # no EURUSD
        self.assertEqual(bot._q2usd(), 1.0)

    def test_loss_limit_latches_the_entry_gate_and_exits_survive(self):
        pb.MAX_DAILY_LOSS_USD = 100.0
        bot = make_bot([])
        bot.day.date = pb._day()
        bot.day.realized_venue_usd = -150.0
        bot.mark_px, bot.xau_mid = 4400.0, 4400.0
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_pnl_usd, -150.0)
        self.assertTrue(bot.day.loss_latched)
        self.assertTrue(any("daily loss limit" in r for r in bot.close_only_reasons))
        bot._target_orders = _orders
        self.assertEqual({d.key for d in bot._desired_orders()}, {"sell-x", "buy-x"})

    def test_volume_limit_latches_on_the_venue_that_breached(self):
        pb.MAX_DAILY_VENUE_VOLUME_USD = 10_000.0
        bot = make_bot([])
        bot.day.date = pb._day()
        bot.day.venue_volume_usd = 12_000.0
        bot.day.mt5_volume_usd = 12_000.0
        bot.mark_px = bot.xau_mid = 4400.0
        bot._refresh_risk(time.time())
        self.assertEqual(len(bot.risk_reasons), 1)
        self.assertIn("the quote exchange", bot.risk_reasons[0])
        self.assertTrue(bot.day.venue_volume_latched)
        self.assertFalse(bot.day.mt5_volume_latched)

    def test_an_open_drawdown_trips_the_loss_limit(self):
        # marked to market (2026-10-19): the open position's move since the
        # day began counts; the unrealized it carried in does not
        pb.MAX_DAILY_LOSS_USD = 100.0
        bot = make_bot([])
        bot.day.date = pb._day()
        bot.venue_ledger.seed(1.0, 4900.0)
        bot.mark_px = bot.xau_mid = 4400.0
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_unrealized_usd, -500.0)
        self.assertEqual(bot.day.unrealized_open_usd, -500.0)     # the baseline
        self.assertEqual(bot.risk_pnl_usd, 0.0)                   # carried in: not today's
        self.assertFalse(bot.day.loss_latched)
        bot.mark_px = 4350.0                                      # today: -50
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_pnl_usd, -50.0)
        self.assertFalse(bot.day.loss_latched)
        bot.mark_px = 4290.0                                      # today: -110
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_pnl_usd, -110.0)
        self.assertTrue(bot.day.loss_latched)
        self.assertTrue(any("daily loss" in r for r in bot.close_only_reasons))
        bot.mark_px = 4900.0                                      # a recovery re-opens
        bot._refresh_risk(time.time())                            # (2026-11-18: it follows
        self.assertFalse(bot.day.loss_latched)                    #  the current PnL)
        self.assertFalse(any("daily loss" in r for r in bot.close_only_reasons))

    def test_the_day_roll_takes_the_baseline_and_a_lost_mark_keeps_the_move(self):
        pb.MAX_DAILY_LOSS_USD = 1000.0
        bot = make_bot([])
        bot.venue_ledger.seed(1.0, 4400.0)
        bot.mark_px = bot.xau_mid = 4380.0
        bot.day.date = "1999-01-01"
        bot._roll_day()
        self.assertAlmostEqual(bot.day.unrealized_open_usd, -20.0)
        bot.mark_px = 4330.0
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_pnl_usd, -50.0)
        bot.mark_px = None
        bot.venue_ticker = None
        bot._refresh_risk(time.time())
        self.assertAlmostEqual(bot.risk_pnl_usd, -50.0)           # last priced move kept

    def test_gate_sources_are_composed_not_overwritten(self):
        bot = make_bot([])
        bot._margin_reasons = ["MT5 margin level 150% < 200%"]
        bot.risk_reasons = ["daily loss limit hit (today -120.00 USD <= -100)"]
        bot.derisk_active = True
        bot.derisk_reasons = ["liquidation distance 2.00% < 5%"]
        bot._update_gate_reasons()
        self.assertEqual(len(bot.close_only_reasons), 3)
        self.assertTrue(any("liquidation threshold hit" in r for r in bot.close_only_reasons))

    def test_a_new_day_clears_the_latches(self):
        bot = make_bot([])
        bot.day.date = "1999-01-01"
        bot.day.loss_latched = True
        bot.day.venue_volume_usd = 5e5
        bot._roll_day()
        self.assertEqual(bot.day.date, pb._day())
        self.assertFalse(bot.day.loss_latched)
        self.assertEqual(bot.day.venue_volume_usd, 0.0)

    def test_the_risk_day_rolls_in_the_acp_timezone(self):
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        ts = datetime(2026, 1, 15, 23, 30, tzinfo=timezone.utc).timestamp()
        orig = pb.RISK_TZ
        try:
            pb.RISK_TZ = ZoneInfo("Asia/Tokyo")              # 08:30 the next day
            self.assertEqual(pb._day(ts), "2026-01-16")
            pb.RISK_TZ = timezone.utc
            self.assertEqual(pb._day(ts), "2026-01-15")
        finally:
            pb.RISK_TZ = orig

    def test_settled_funding_moves_into_the_days_realized(self):
        bot = make_bot([])
        bot.day.date = pb._day()
        bot.next_funding_ms, bot.venue_ufunding = 1_000, -0.4
        bot._accrue_funding()                       # first sighting: nothing settles
        self.assertEqual(bot.day.funding_usd, 0.0)
        bot.next_funding_ms = 2_000                 # the period rolled
        bot._accrue_funding()
        self.assertAlmostEqual(bot.day.funding_usd, -0.4)
        self.assertTrue(bot._bal_dirty)             # re-read: the accrual restarted


class GatewayHistoryTest(unittest.TestCase):
    """History and funding PAYMENTS through the gateways (2026-09-29): the
    bot fills its report's 1 m bars from them, and books the funding a venue
    pays as cash with no accrual on the position (Hyperliquid)."""

    class _Exchange:
        def __init__(self, funding=(), candles=()):
            self.has = {"fetchFundingHistory": True}
            self.funding, self.candles, self.asked = list(funding), list(candles), []

        def fetch_funding_history(self, symbol, since=None):
            self.asked.append(since)
            return list(self.funding)

        def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None):
            rows = [c for c in self.candles if c[0] >= since][:limit]
            self.asked.append((since, limit))
            return rows

    class _Reporter:
        def __init__(self):
            self.seen, self.records = set(), []

        def record_funding(self, rec):
            if rec.get("id") in self.seen:
                return False
            self.seen.add(rec.get("id"))
            self.records.append(rec)
            return True

    def _bot(self, ex):
        bot = make_bot([])
        bot.day.date = pb._day()
        bot.venue = types.SimpleNamespace(exchange=ex, is_perp=True)
        bot.venue_ufunding = None
        bot.reporter = self._Reporter()
        bot._funding_poll_t, bot._funding_since = 0.0, None
        return bot

    def test_hyperliquid_funding_payments_are_booked_once(self):
        now = time.time()
        pay = [{"symbol": pb.SYMBOL_VENUE, "timestamp": int((now - 60) * 1000), "amount": -0.42},
               {"symbol": pb.SYMBOL_VENUE, "timestamp": int((now - 3660) * 1000),
                "amount": 0.10},
               {"symbol": "OTHER/USDC:USDC", "timestamp": int(now * 1000), "amount": 9.0}]
        ex = self._Exchange(funding=pay)
        bot = self._bot(ex)
        bot._poll_funding_history(now)
        self.assertEqual(len(bot.reporter.records), 2)          # not the other market's
        if pb._day(now - 3660) == bot.day.date:
            self.assertAlmostEqual(bot.day.funding_usd, -0.32)
        bot._poll_funding_history(now + 1)                      # inside FUNDING_POLL_S
        self.assertEqual(len(ex.asked), 1)
        bot._poll_funding_history(now + pb.FUNDING_POLL_S + 1)  # re-read with an overlap
        self.assertEqual(len(bot.reporter.records), 2)          # nothing booked twice
        self.assertLess(ex.asked[1], (now + pb.FUNDING_POLL_S) * 1000)

    def test_the_accrual_path_keeps_a_venue_that_has_it(self):
        ex = self._Exchange(funding=[{"symbol": pb.SYMBOL_VENUE,
                                      "timestamp": int(time.time() * 1000), "amount": -1.0}])
        bot = self._bot(ex)
        bot.venue_ufunding = -0.2                  # Kraken Futures' unrealizedFunding
        bot._poll_funding_history(time.time())
        self.assertEqual(bot.reporter.records, [])

    def test_the_server_offset_comes_from_an_advancing_tick_near_a_half_hour(self):
        """The first tick the bot sees is the gateway's last, of any age: a
        20-min-old one would snap UTC+3 to +2.5 and key the backfilled MT5
        history 30 min late. Only a tick that ADVANCED sets the offset, and
        only within SRV_OFFSET_TOL_S of a half hour."""
        class Stop(Exception):
            pass
        bot = self._bot(self._Exchange())
        bot._srv_offset_s, bot._mt5_sig, bot._pending_marks = None, None, []
        bot._session_was_open, bot._mt5_change_t = None, 0.0
        bot.feed = types.SimpleNamespace(get_ticker=lambda: (_ for _ in ()).throw(Stop()))
        now = 1_800_000_000.0

        def tick(server_ts, bid):
            xau = types.SimpleNamespace(bid=bid, ask=bid + 0.2, mid=bid + 0.1,
                                        raw={"time_msc": int(server_ts * 1000)})
            try:
                bot.fast_pass(now, xau)
            except Stop:
                pass
        tick(now + 3 * 3600 - 20 * 60, 4100.0)         # the gateway's stale last tick
        self.assertIsNone(bot._srv_offset_s)
        tick(now + 3 * 3600 - 20 * 60 + 1, 4100.5)     # advanced, but still lagging
        self.assertIsNone(bot._srv_offset_s)
        tick(now + 3 * 3600 - 0.4, 4101.0)             # live
        self.assertEqual(bot._srv_offset_s, 3 * 3600.0)
        self.assertEqual(pb.CrossExchangeEngine._live_srv_offset(now + 2.5 * 3600 + 30, now), 2.5 * 3600)

    def test_history_comes_through_the_gateways_paged(self):
        t0 = 1_800_000_000
        candles = [[(t0 + 60 * i) * 1000, 0, 0, 0, 100.0 + i, 0] for i in range(10)]
        ex = self._Exchange(candles=candles)
        bot = self._bot(ex)
        bot._srv_offset_s = 3 * 3600.0
        asked = []

        def rates(symbol, frm, to, tf):
            asked.append((frm.timestamp(), tf))
            return [{"time": t0 + 3 * 3600 + 60 * i, "close": 200.0 + i} for i in range(3)]
        bot.mt5 = types.SimpleNamespace(rates=rates)
        with mock.patch.object(pb, "HISTORY_PAGE", 4):
            venue, mt5 = bot.history_closes(t0, t0 + 600)
        self.assertEqual(venue[t0 + 540], 109.0)                 # all 10, in 3 pages
        self.assertEqual(len(venue), 10)
        self.assertEqual(mt5, {t0: 200.0, t0 + 60: 201.0, t0 + 120: 202.0})   # server -> UTC
        self.assertEqual(asked, [(t0 + 3 * 3600.0, "M1")])

    def test_a_leg_without_history_is_empty_not_an_error(self):
        class NoCandles(self._Exchange):
            def fetch_ohlcv(self, *a, **k):
                raise RuntimeError("DirectVenueCall")
        bot = self._bot(NoCandles())
        bot._srv_offset_s = 0.0
        bot.mt5 = types.SimpleNamespace(rates=lambda *a: [])
        self.assertEqual(bot.history_closes(0.0, 60.0), ({}, {}))

    def test_an_empty_page_is_a_closed_market_not_the_end(self):
        """A 24 h window that opens on a Sunday starts on a closed CME: the
        first page is empty, and the read must page on to the session
        (2026-11-09: it stopped, and the venue leg of the day stayed empty)."""
        t0 = 1_800_000_000
        page = 4
        candles = [[(t0 + 60 * (2 * page + i)) * 1000, 0, 0, 0, 100.0 + i, 0]
                   for i in range(3)]                   # nothing in the first 2 pages
        ex = self._Exchange(candles=candles)
        ex.fetch_ohlcv = lambda symbol, tf, since=None, limit=None: (
            ex.asked.append((since, limit)) or
            [c for c in candles if since <= c[0] < since + limit * 60_000])
        bot = self._bot(ex)
        bot._srv_offset_s = 0.0
        bot.mt5 = types.SimpleNamespace(rates=lambda *a: [])
        with mock.patch.object(pb, "HISTORY_PAGE", page):
            venue, _ = bot.history_closes(t0, t0 + 60 * 4 * page)
        self.assertEqual(sorted(venue), [t0 + 60 * (2 * page + i) for i in range(3)])
        self.assertEqual([s for s, _ in ex.asked][:3],
                         [t0 * 1000, (t0 + 60 * page) * 1000, (t0 + 120 * page) * 1000])

    def test_the_history_read_never_blocks_the_housekeeping_pass(self):
        """Databento-priced candles take 15-30 s: the read runs on a thread
        of its own with a long reply timeout, and a later pass applies it."""
        from atjte.gateways.fix import client as fc
        bot = self._bot(self._Exchange())
        bot._srv_offset_s, bot._history_backfilled = 0.0, False
        applied, seen_timeout = [], []
        bot.reporter = types.SimpleNamespace(
            backfill_bars=lambda v, m, now: applied.append((v, m)) or 1)
        gate = threading.Event()

        def slow(since, now):
            seen_timeout.append(getattr(fc._thread_timeout, "s", None))
            gate.wait(5.0)
            return {60: 1.0}, {60: 2.0}
        bot.history_closes = slow
        t = 1_800_000_000.0
        t_call = time.time()
        bot._backfill_report_bars(t)                    # starts the read, returns
        self.assertLess(time.time() - t_call, 0.5)
        bot._backfill_report_bars(t + 2)                # still reading: nothing yet
        self.assertEqual(applied, [])
        gate.set()
        bot._history_job.done.wait(3.0)
        bot._backfill_report_bars(t + 4)
        self.assertEqual(applied, [({60: 1.0}, {60: 2.0})])
        self.assertEqual(seen_timeout, [pb.HISTORY_READ_TIMEOUT_S])
        self.assertTrue(bot._history_backfilled)
        self.assertIsNone(getattr(fc._thread_timeout, "s", None))   # this thread's own

    @mock.patch.object(pb, "HISTORY_IN_THREAD", False)
    def test_an_empty_leg_is_asked_again_and_the_retries_are_capped(self):
        """An MT5 terminal answers copy_rates_range with nothing while it is
        still downloading the symbol's M1 history: one empty read must not
        leave the chart's day without its MT5 closes until the next restart."""
        bot = self._bot(self._Exchange())
        bot._srv_offset_s = 0.0
        bot._history_backfilled = False
        bot.reporter = types.SimpleNamespace(backfill_bars=lambda v, m, now: len(v))
        reads = iter([({60: 1.0}, {}), ({60: 1.0}, {60: 2.0})])
        asked = []
        bot.history_closes = lambda since, now: (asked.append(now), next(reads))[1]
        t = 1_800_000_000.0
        bot._backfill_report_bars(t)
        bot._backfill_report_bars(t + 10)                        # inside the retry delay
        self.assertEqual(asked, [t])
        bot._backfill_report_bars(t + pb.HISTORY_RETRY_S + 1)    # the MT5 leg arrives
        bot._backfill_report_bars(t + 10 * pb.HISTORY_RETRY_S)   # done: no more reads
        self.assertEqual(asked, [t, t + pb.HISTORY_RETRY_S + 1])

        bot2 = self._bot(self._Exchange())                       # a leg that never comes
        bot2._srv_offset_s, bot2._history_backfilled = 0.0, False
        bot2.reporter = types.SimpleNamespace(backfill_bars=lambda v, m, now: 0)
        n = []
        bot2.history_closes = lambda since, now: (n.append(now), ({60: 1.0}, {}))[1]
        for k in range(20):
            bot2._backfill_report_bars(t + k * (pb.HISTORY_RETRY_S + 1))
        self.assertEqual(len(n), 1 + pb.HISTORY_RETRIES)


class BlackoutWiringTest(unittest.TestCase):
    """The engine side of the blackouts: a scheduled window and the session
    reopen both suspend quoting, the de-risk exit is exempt, and the
    exposure work is never suspended."""

    def setUp(self):
        self._orig = (pb.DAILY_SPECS, pb.EVENT_SPECS, pb.REOPEN_BLACKOUT_S,
                      pb.MT5_STALE_S)
        pb.DAILY_SPECS, pb.EVENT_SPECS, pb.REOPEN_BLACKOUT_S = [], [], 0.0

    def tearDown(self):
        (pb.DAILY_SPECS, pb.EVENT_SPECS, pb.REOPEN_BLACKOUT_S,
         pb.MT5_STALE_S) = self._orig

    @staticmethod
    def _at(hhmm: str, day="2026-09-05") -> float:
        return datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").replace(
            tzinfo=pb.BLACKOUT_ZONE).timestamp()

    def test_off_by_default(self):
        bot = make_bot([])
        self.assertIsNone(bot._blackout_reason(time.time()))
        self.assertFalse(bot._quotes_blocked(time.time()))

    def test_a_scheduled_event_suspends_quoting_either_side_of_it(self):
        pb.EVENT_SPECS = pb._blackout.parse_events(
            [("2026-09-05 12:30", "US NFP")], 2.0, 2.0, pb.BLACKOUT_ZONE)
        bot = make_bot([])
        bot._refresh_blackout(self._at("12:27"))
        self.assertFalse(bot._quotes_blocked(self._at("12:27")))
        bot._refresh_blackout(self._at("12:29"))
        self.assertTrue(bot._quotes_blocked(self._at("12:29")))     # 1 min before
        self.assertIn("US NFP", bot._blackout_reason(self._at("12:29")))
        self.assertTrue(bot._quotes_blocked(self._at("12:31")))     # 1 min after
        bot._refresh_blackout(self._at("12:33"))
        self.assertFalse(bot._quotes_blocked(self._at("12:33")))

    def test_a_window_entered_between_slow_ticks_still_blocks(self):
        # the pass checks the CACHED next window too, so the boundary is
        # honoured to the pass rather than to the 2 s tick
        pb.EVENT_SPECS = pb._blackout.parse_events(
            [("2026-09-05 12:30", "US NFP")], 2.0, 2.0, pb.BLACKOUT_ZONE)
        bot = make_bot([])
        bot._refresh_blackout(self._at("12:27"))       # last tick before it opens
        self.assertIsNone(bot.blackout)
        self.assertTrue(bot._quotes_blocked(self._at("12:29")))

    def test_the_derisk_exit_out_ranks_a_blackout(self):
        pb.EVENT_SPECS = pb._blackout.parse_events(
            [("2026-09-05 12:30", "US NFP")], 2.0, 2.0, pb.BLACKOUT_ZONE)
        bot = make_bot([])
        bot._refresh_blackout(self._at("12:30"))
        self.assertTrue(bot._quotes_blocked(self._at("12:30")))
        bot.derisk_active = True
        self.assertFalse(bot._quotes_blocked(self._at("12:30")))

    def test_the_quote_gate_watches_the_ORDER_transport_too(self):
        """A healthy price feed says nothing about whether an order can reach
        the venue. On FIX that is the dangerous direction: cancel-on-disconnect
        has already emptied the book, so quoting on would leave the bot
        believing it rests orders it does not — and _desired_orders would not
        replace them."""
        bot = make_bot([])
        bot.feed = types.SimpleNamespace(
            get_ticker=lambda: types.SimpleNamespace(bid=1.0, ask=1.1, mid=1.05),
            ticker_age_s=0.0, ticker_error=None, public_ok=True,
            private_enabled=True, private_ok=True, private_reason="",
            get_extra=lambda: {})
        self.assertIsNone(bot._ws_gate())            # everything up

        bot.venue.order_ops = "fix (down)"
        bot.venue.order_transport_ready = False
        bot.venue.order_transport_reason = "reconnecting"
        reason = bot._ws_gate()
        self.assertIsNotNone(reason)
        self.assertIn("order transport", reason)
        self.assertIn("fix (down)", reason)
        self.assertIn("reconnecting", reason)

        bot.venue.order_transport_ready = True       # and it comes back
        self.assertIsNone(bot._ws_gate())

    def test_session_reopen_guard_arms_on_the_edge_only(self):
        pb.REOPEN_BLACKOUT_S = 120.0
        pb.MT5_STALE_S = 300.0
        bot = make_bot([])
        bot.mt5 = types.SimpleNamespace(get_ticker=lambda s: types.SimpleNamespace(
            bid=4460.0, ask=4460.2, mid=4460.1, raw={"time_msc": 1}))
        bot.feed = types.SimpleNamespace(get_ticker=lambda: None, ticker_age_s=0.0,
                                         get_extra=lambda: {})
        bot._pending_marks = []
        bot._mt5_sig = None
        bot._ws_gate = lambda: "no ticker (test)"      # stop the pass early
        now = 1000.0
        bot._mt5_change_t = now
        bot.fast_pass(now)                             # first pass: NOT a reopen
        self.assertTrue(bot.session_open)
        self.assertIsNone(bot._session_reopen_t)
        self.assertFalse(bot._quotes_blocked(now))
        bot._mt5_change_t = now - 400                  # the quote froze: closed
        bot.fast_pass(now + 1)
        self.assertFalse(bot.session_open)
        bot._mt5_change_t = now + 2                    # ... and ticks again
        bot.fast_pass(now + 2)
        self.assertTrue(bot.session_open)
        self.assertEqual(bot._session_reopen_t, now + 2)
        self.assertTrue(bot._quotes_blocked(now + 3))
        self.assertIn("session reopen", bot._blackout_reason(now + 3))
        self.assertFalse(bot._quotes_blocked(now + 2 + 121))    # guard lapsed

    # ── a start: the first MT5 read is never a live quote ───────────────────
    # 2026-12-05 (a member's XYZ-SILVER grid): restarted on a Saturday, the
    # bot took Friday's XAGUSD close for a live quote for MT5_STALE_S, quoted
    # an exit against it, was filled, and the hedge was refused "Market
    # closed" — naked until the Sunday reopen.
    def _started_bot(self, logs=None):
        pb.REOPEN_BLACKOUT_S = 120.0
        pb.MT5_STALE_S = 300.0
        bot = make_bot([] if logs is None else logs)
        bot.feed = types.SimpleNamespace(get_ticker=lambda: None, ticker_age_s=0.0,
                                         get_extra=lambda: {})
        bot._pending_marks = []
        bot._ws_gate = lambda: "no ticker (test)"      # stop the pass early
        bot._mt5_sig = bot._mt5_change_t = bot._mt5_first_t = None
        bot.session_open, bot._tick_t = False, 5.0
        return bot

    @staticmethod
    def _xau(bid, msc):
        return types.SimpleNamespace(bid=bid, ask=bid + 0.05, mid=bid + 0.025,
                                     raw={"time_msc": msc})

    def test_a_start_on_a_frozen_quote_never_opens_the_session(self):
        bot = self._started_bot()
        friday = self._xau(46.31, 1_000_000)           # the terminal's last tick
        for dt in (0.0, 1.0, 14.6, 120.0, 299.0):      # the old rule: open for 300 s
            bot.fast_pass(1000.0 + dt, friday)
            self.assertFalse(bot.session_open, dt)
            self.assertIsNone(bot._session_was_open)   # waiting, not yet "closed"
        self.assertEqual((bot.xau_bid, bot.xau_ask), (46.31, 46.36))   # the report's mark
        self.assertIsNone(bot.mt5_quote_age(1299.0))
        bot.fast_pass(1000.0 + 301.0, friday)          # the wait is MT5_STALE_S long:
        self.assertIs(bot._session_was_open, False)    # ... the market IS closed
        self.assertFalse(bot.session_open)
        # the Sunday reopen: the first tick opens it, behind the reopen blackout
        bot.fast_pass(90_000.0, self._xau(46.80, 1_000_000 + 172_800_000))
        self.assertTrue(bot.session_open)
        self.assertEqual(bot._session_reopen_t, 90_000.0)
        self.assertTrue(bot._quotes_blocked(90_001.0))
        self.assertEqual(bot._tick_t, 0.0)             # the slow tick runs this turn

    def test_a_start_in_an_open_market_opens_on_the_first_tick_no_blackout(self):
        logs = []
        bot = self._started_bot(logs)
        bot.fast_pass(1000.0, self._xau(46.31, 1_000_000))
        self.assertFalse(bot.session_open)
        bot.fast_pass(1000.4, self._xau(46.32, 1_000_350))     # it ticked
        self.assertTrue(bot.session_open)
        self.assertIsNone(bot._session_reopen_t)               # a start is not a reopen
        self.assertFalse(bot._quotes_blocked(1000.5))
        self.assertEqual(bot._tick_t, 0.0)
        self.assertEqual(bot._mt5_tick_t, 1000.4)
        self.assertAlmostEqual(bot.mt5_quote_age(1001.4), 1.0)
        self.assertTrue(any("is ticking" in m for m in logs), logs)

    def test_a_start_just_before_the_open_is_a_reopen(self):
        """Started 30 s before the Sunday open: the first tick's own stamp
        is two days after the one the bot started on."""
        bot = self._started_bot()
        bot.fast_pass(1000.0, self._xau(46.31, 1_000_000))
        bot.fast_pass(1030.0, self._xau(46.80, 1_000_000 + 172_800_000))
        self.assertTrue(bot.session_open)
        self.assertEqual(bot._session_reopen_t, 1030.0)
        self.assertTrue(bot._quotes_blocked(1031.0))

    def test_a_change_that_does_not_advance_is_not_the_first_tick(self):
        """A terminal still loading hands out an empty tick, then its old
        one: the quote CHANGED, nothing ticked."""
        bot = self._started_bot()
        bot.fast_pass(1000.0, self._xau(0.0, 0))
        bot.fast_pass(1001.0, self._xau(46.31, 1_000_000))     # Friday's, again
        self.assertFalse(bot.session_open)
        bot.fast_pass(1002.0, self._xau(46.30, 999_000))       # an older stamp
        self.assertFalse(bot.session_open)
        bot.fast_pass(1003.0, self._xau(46.32, 1_000_200))     # a tick
        self.assertTrue(bot.session_open)

    def test_a_connector_without_tick_times_opens_on_the_first_change(self):
        bot = self._started_bot()
        bot.fast_pass(1000.0, self._xau(46.31, None))
        bot.fast_pass(1001.0, self._xau(46.31, None))
        self.assertFalse(bot.session_open)
        bot.fast_pass(1002.0, self._xau(46.32, None))
        self.assertTrue(bot.session_open)
        self.assertIsNone(bot._session_reopen_t)

    def test_the_slow_tick_says_which_wait_it_is(self):
        logs = []
        bot = self._started_bot(logs)
        bot._equity_snapshot = bot._check_mt5_health = lambda *a, **k: None
        bot._auto_inventory = lambda now: False
        bot._retire_all_quotes = bot._report = lambda *a, **k: None
        bot.dump_state = lambda: None
        friday = self._xau(46.31, 1_000_000)
        bot.fast_pass(1000.0, friday)
        bot.tick(1000.0)
        self.assertTrue(any("no live tick since the start" in m for m in logs), logs)
        self.assertFalse(any("market closed" in m for m in logs), logs)
        bot.fast_pass(1301.0, friday)
        bot.tick(1301.0)
        self.assertTrue(any("market closed" in m for m in logs), logs)

    def test_the_tick_retires_quotes_but_keeps_the_exposure_work(self):
        pb.EVENT_SPECS = pb._blackout.parse_events(
            [("2026-09-05 12:30", "US NFP")], 2.0, 2.0, pb.BLACKOUT_ZONE)
        logs = []
        bot = make_bot(logs)
        ran = []
        bot.session_open = True
        bot.hedge_ok = True
        bot.feed = types.SimpleNamespace(
            private_enabled=False, private_ok=True, private_reason="",
            private_reconnect_last=None, ticker_age_s=0.0,
            counters={}, last_error=None, status=lambda: {})
        bot._ws_gate = lambda: None
        bot._retire_all_quotes = lambda reason: ran.append(("retire", reason))
        bot._poll_orders = lambda now: ran.append(("poll", now))
        bot._reconcile = lambda now: ran.append(("reconcile", now))
        bot._refresh_balances = lambda now: ran.append(("balances", now))
        bot._refresh_risk = lambda now: ran.append(("risk", now))
        bot._reconcile_position = lambda now: ran.append(("pos", now))
        bot.dump_state = lambda: ran.append(("dump",))
        bot.tick(self._at("12:30"))
        kinds = [r[0] for r in ran]
        self.assertIn("retire", kinds)
        self.assertIn("US NFP", [r[1] for r in ran if r[0] == "retire"][0])
        for phase in ("poll", "reconcile", "balances", "risk", "pos", "dump"):
            self.assertIn(phase, kinds, f"{phase} must keep running in a blackout")
        self.assertTrue(any("BLACKOUT" in m for m in logs))


class HeartbeatRiskBlockTest(unittest.TestCase):
    """dump_state() must serialize, and must carry what the dashboard reads
    out of the risk block (a typo here is invisible until a live run)."""

    def test_risk_block_round_trips_through_json(self):
        import json
        bot = make_bot([])
        bot.feed = types.SimpleNamespace(
            ticker_age_s=0.5, counters={"tickers": 1}, last_error=None,
            status=lambda: {"alive_s": 1.0})
        for name, value in (("mt5_net_units", -3.0), ("hedge_ok", True),
                            ("session_open", True), ("venue_source", "ws"),
                            ("ws_ok", True), ("ws_sleep_reason", None),
                            ("venue_entry_px", 4400.0), ("venue_upnl", 1.0),
                            ("index_px", 4450.0), ("funding_rate", 0.0001),
                            ("funding_rate_pred", 0.0001),
                            ("venue_margin_equity", 5000.0), ("venue_portfolio_value", 5100.0),
                            ("venue_initial_margin", 300.0),
                            ("venue_initial_margin_orders", 350.0),
                            ("venue_maintenance_margin", 150.0),
                            ("venue_unrealized_funding", -0.2),
                            ("venue_total_unrealized", 1.0), ("venue_pnl", 12.0),
                            ("_next_check_at", time.time() + 60),
                            ("_recheck_at", None), ("reconcile_last", None),
                            ("_started_utc", pb.datetime.now(pb.timezone.utc)),
                            ("_shutdown", False)):
            setattr(bot, name, value)
        bot._basis_samples = deque()
        bot.venue_pos_units = 3.0
        bot.mark_px = 4450.0
        bot.venue_liq_px = 4200.0
        bot.day.date = pb._day()
        bot.day.realized_venue_usd = -42.0
        bot.day.venue_volume_usd = 13_200.0
        bot.venue_ledger.seed(3.0, 4400.0)
        bot._refresh_risk(time.time())

        written = {}
        with mock.patch.object(pb, "_atomic_write",
                               lambda path, obj: written.update(obj)):
            bot.dump_state()
        state = json.loads(json.dumps(written, default=str))   # must serialize
        r = state["risk"]
        self.assertEqual(r["day"], bot.day.date)
        self.assertFalse(r["realized_only"])
        self.assertAlmostEqual(r["pnl_usd"], -42.0)            # first mark = the baseline
        self.assertAlmostEqual(r["realized_pnl_usd"], -42.0)
        self.assertAlmostEqual(r["open_change_usd"], 0.0)
        self.assertAlmostEqual(r["unrealized_open_usd"], 150.0)
        self.assertAlmostEqual(r["realized_venue_usd"], -42.0)
        self.assertAlmostEqual(r["venue_volume_usd"], 13_200.0)
        self.assertAlmostEqual(r["unrealized_usd"], 150.0)
        self.assertAlmostEqual(r["venue_ledger"]["inv_units"], 3.0)
        self.assertIn("mt5_ledger", r)
        self.assertFalse(r["derisk"]["active"])
        # the default base: the entry -> liquidation cushion (here in profit)
        self.assertEqual(pb.LIQ_DISTANCE_BASE, "entry")
        self.assertAlmostEqual(r["derisk"]["liq_distance_pct"], 125.0, places=3)
        self.assertIn("venue_available_margin_usd", r["derisk"]["thresholds"])


class BasisWindowCoverageTest(unittest.TestCase):
    """The rolling basis average must not flicker off over a ~1 s stall.

    Measured 2026-09-25 on Hyperliquid: every websocket order op blocked the
    loop ~1 s; a stall that aged to the window's old edge read as missing
    coverage, the average went None, the gate pulled the live quote (another
    ~1 s op) — a place/cancel loop every 2-3 s."""

    W = pb.BASIS_WINDOW_S

    def _bot(self):
        bot = make_bot([])
        bot._basis_samples = deque()
        bot.venue_ticker = types.SimpleNamespace(bid=1.1405, ask=1.1407)
        bot.xau_bid, bot.xau_ask = 1.1400, 1.1400      # HEDGE_RATIO 1 in the fixture
        return bot

    def _run(self, bot, times):
        out = []
        for t in times:
            bot._sample_basis(t)
            out.append(bot.basis_avg_ask)
        return out

    @staticmethod
    def _grid(start, stop, step=0.2):
        n = int(round((stop - start) / step))
        return [start + i * step for i in range(n + 1)]

    def test_a_short_stall_does_not_blank_the_average(self):
        bot = self._bot()
        times = self._grid(0.0, 3.0) + self._grid(4.4, 12.0)   # a 1.4 s stall at t=3
        avgs = self._run(bot, times)
        after_warmup = [a for t, a in zip(times, avgs) if t >= self.W]
        self.assertTrue(all(a is not None for a in after_warmup), after_warmup)

    def test_warm_up_still_needs_most_of_a_window(self):
        bot = self._bot()
        avgs = self._run(bot, self._grid(0.0, 3.8))
        self.assertTrue(all(a is None for a in avgs))
        self.assertIsNotNone(self._run(bot, [4.2])[0])

    def test_a_long_gap_still_reads_as_no_coverage(self):
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))
        # sampling stops for 4 s (longer than half a window beyond it)
        self.assertIsNone(self._run(bot, [10.0])[0])

    def test_the_average_is_the_basis(self):
        bot = self._bot()
        avgs = self._run(bot, self._grid(0.0, 6.0))
        self.assertAlmostEqual(avgs[-1], 0.0007, places=9)


class BasisFillerTest(BasisWindowCoverageTest):
    """While the LOOP blocks (a slow venue read or order op), the filler
    keeps the window fed from the live caches. Measured 2026-09-28 on a
    Hyperliquid HIP-3 sub-account: ~3 s per placement (a 1.7 s pre-place
    margin read + the op), past the half-window the anchor absorbs — every
    placement blanked the average and the gate pulled the order."""

    def _bot(self):
        bot = super()._bot()
        bot.ws_ok, bot.session_open = True, True
        self.age = 0.1
        self.tick = types.SimpleNamespace(bid=1.1405, ask=1.1407)
        self.xau = types.SimpleNamespace(bid=1.1400, ask=1.1400, raw={"time_msc": 1})
        case = self

        class Feed:                     # the feed's cache: ticker + its age
            def get_ticker(self):
                return case.tick

            @property
            def ticker_age_s(self):
                return case.age
        bot.feed = Feed()
        bot.mt5 = types.SimpleNamespace(via_gateway=True, get_ticker=lambda _s: self.xau)
        bot._mt5_sig, bot._mt5_change_t = None, 0.0
        return bot

    def _stall(self, bot, start, stop, filler=True):
        """The loop is stuck from start to stop; the filler ticks meanwhile."""
        out = []
        for t in self._grid(start, stop, bot.BASIS_FILL_EVERY_S):
            if filler:
                bot._basis_fill_once(t)
            else:           # no filler: nothing samples, the next pass sees the gap
                pass
            out.append(bot.basis_avg_ask)
        return out

    def test_a_3s_stall_keeps_the_average(self):
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))                 # warm, averaging
        during = self._stall(bot, 6.25, 9.25)                # the loop blocks 3 s
        after = self._run(bot, [9.3])
        self.assertTrue(all(a is not None for a in during + after), during + after)

    def test_without_the_filler_the_same_stall_blanks_it(self):
        # the failure the filler removes: the next pass reads a 3 s gap
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))
        self._stall(bot, 6.25, 9.25, filler=False)
        self.assertIsNone(self._run(bot, [9.3])[0])

    def test_it_samples_only_while_the_loop_is_silent(self):
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))
        self.assertFalse(bot._basis_fill_once(6.0 + bot.BASIS_FILL_AFTER_S - 0.1))
        self.assertTrue(bot._basis_fill_once(6.0 + bot.BASIS_FILL_AFTER_S + 0.1))

    def test_it_never_starts_a_window(self):
        bot = self._bot()                                     # nothing sampled yet
        self.assertFalse(bot._basis_fill_once(10.0))
        self.assertEqual(len(bot._basis_samples), 0)

    def test_it_stands_down_on_every_unfit_feed(self):
        # the loop's verdicts and the caches' own freshness, each on its own
        for spoil in (lambda b: setattr(b, "ws_ok", False),
                      lambda b: setattr(b, "session_open", False),
                      lambda b: setattr(b, "_mt5_change_t", None),   # no live tick yet
                      lambda b: setattr(self, "age", pb.VENUE_TICKER_STALE_S + 1),
                      lambda b: setattr(self, "tick", None),
                      lambda b: setattr(b.mt5, "via_gateway", False),
                      lambda b: setattr(b.mt5, "get_ticker",
                                        lambda _s: (_ for _ in ()).throw(ConnectionError())),
                      # the MT5 quote has not changed for longer than MT5_STALE_S
                      lambda b: (setattr(b, "_mt5_sig", (1.14, 1.14, 1)),
                                 setattr(self, "xau", types.SimpleNamespace(
                                     bid=1.14, ask=1.14, raw={"time_msc": 1})),
                                 setattr(b, "_mt5_change_t", 7.0 - pb.MT5_STALE_S - 1))):
            bot = self._bot()
            self._run(bot, self._grid(0.0, 6.0))
            spoil(bot)
            self.assertFalse(bot._basis_fill_once(7.0))

    def test_a_pass_that_started_before_a_filler_sample_stays_in_order(self):
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))
        bot._basis_fill_once(7.0)
        bot._sample_basis(6.9)          # a pass whose `now` predates that sample
        ts = [s[0] for s in bot._basis_samples]
        self.assertEqual(ts, sorted(ts))

    def test_a_ws_sleep_clear_is_not_refilled(self):
        bot = self._bot()
        self._run(bot, self._grid(0.0, 6.0))
        bot.ws_ok = False
        with bot._basis_lock:
            bot._basis_samples.clear()
        self.assertFalse(bot._basis_fill_once(7.0))


class CrossCurrencyHedgeTest(unittest.TestCase):
    """FX_CONVERSION_SYMBOL: legs priced in different currencies are hedged
    by VALUE at the hourly H1 open. Measured 2026-09-25: xyz:JP225 66,576
    USD vs the broker's JP225 in JPY (contract 1, min lot 1), USDJPY 157.7."""

    class Mt5:
        def __init__(self, profit="JPY", fx_open=157.7):
            self.profit, self.fx_open = profit, fx_open

        def get_symbol_specs(self, sym):
            if sym == "USDJPY":
                return {"contract_size": 100000.0, "raw": {"currency_base": "USD",
                                                           "currency_profit": "JPY"}}
            return {"contract_size": 1.0, "raw": {"currency_profit": self.profit}}

        def bar_open(self, sym, tf="H1"):
            return self.fx_open

    def setUp(self):
        self._orig = pb.FX_CONVERSION_SYMBOL

    def tearDown(self):
        pb.FX_CONVERSION_SYMBOL = self._orig

    def _bot(self, mt5, fx_symbol, logs=None):
        pb.FX_CONVERSION_SYMBOL = fx_symbol
        bot = make_bot([] if logs is None else logs)
        bot.mt5 = mt5
        bot.venue = types.SimpleNamespace(quote="USDC")
        bot.fx_rate, bot._fx_orient, bot._fx_t = 1.0, 1, 0.0
        return bot

    def _size(self, bot):
        specs = bot.mt5.get_symbol_specs("JP225")
        bot._setup_fx(specs)
        bot._broker_contract = specs["contract_size"]
        bot.contract_size = bot._broker_contract / (pb.HEDGE_RATIO * bot.fx_rate)

    def test_a_jpy_cfd_without_the_pair_refuses_to_start(self):
        bot = self._bot(self.Mt5("JPY"), None)
        with self.assertRaises(RuntimeError) as cm:
            self._size(bot)
        self.assertIn("FX_CONVERSION_SYMBOL = 'USDJPY'", str(cm.exception))

    def test_a_usd_cfd_with_a_pair_refuses_to_start(self):
        bot = self._bot(self.Mt5("USD"), "USDJPY")
        with self.assertRaises(RuntimeError):
            self._size(bot)

    def test_the_hedge_is_sized_by_value_and_warned_about(self):
        logs = []
        bot = self._bot(self.Mt5("JPY"), "USDJPY", logs)
        self._size(bot)
        self.assertAlmostEqual(bot.fx_rate, 157.7)
        # one venue contract ($66.5k) is hedged by ~158 JP225 units, not 1
        self.assertAlmostEqual(1.0 / bot.contract_size, 157.7)
        self.assertEqual(bot.mt5_contract_size, 1.0)        # the broker's, unscaled
        self.assertTrue(any("CROSS-CURRENCY" in m for m in logs))

    def test_same_currency_legs_are_untouched(self):
        bot = self._bot(self.Mt5("USD"), None)
        self._size(bot)
        self.assertEqual((bot.fx_rate, bot.contract_size), (1.0, 1.0))

    def test_a_new_hour_resizes_the_hedge_once(self):
        mt5 = self.Mt5("JPY", 157.7)
        bot = self._bot(mt5, "USDJPY")
        self._size(bot)
        bot.hedger = types.SimpleNamespace(contract_size=bot.contract_size)
        bot._refresh_fx(bot._fx_t + 30)                   # inside the poll: nothing
        self.assertFalse(bot._hedge_dirty)
        bot._refresh_fx(bot._fx_t + 61)                   # same hour: same open
        self.assertFalse(bot._hedge_dirty)
        mt5.fx_open = 158.2                               # the next H1 bar
        bot._refresh_fx(bot._fx_t + 61)
        self.assertAlmostEqual(bot.fx_rate, 158.2)
        self.assertAlmostEqual(1.0 / bot.contract_size, 158.2)
        self.assertEqual(bot.hedger.contract_size, bot.contract_size)
        self.assertTrue(bot._hedge_dirty)                 # the parity check re-sizes

    def test_a_missing_rate_keeps_the_last_one(self):
        mt5 = self.Mt5("JPY", 157.7)
        bot = self._bot(mt5, "USDJPY")
        self._size(bot)
        mt5.fx_open = None
        bot._refresh_fx(bot._fx_t + 61)
        self.assertAlmostEqual(bot.fx_rate, 157.7)
        self.assertFalse(bot._hedge_dirty)


class RatioFitTest(unittest.TestCase):
    """HEDGE_RATIO_FIT_SYMBOL (2026-11-19, MGC vs GLD): k fitted from the
    hedge gateway's bars at start and re-fitted daily, re-sizing the hedge."""

    class Mt5:
        def __init__(self, k=10.9, n=200):
            self.k, self.n, self.calls = k, n, 0

        def rates(self, symbol, frm, to, timeframe="M1"):
            self.calls += 1
            xs = [(1_700_000_000 + i * 3600, 340.0 + (i % 11)) for i in range(self.n)]
            if symbol == "XAUUSD":
                return [{"time": t, "close": self.k * c} for t, c in xs]
            return [{"time": t, "close": c} for t, c in xs]

    NAMES = ("HEDGE_RATIO", "HEDGE_RATIO_FIT_SYMBOL", "HEDGE_RATIO_FIT_MIN",
             "HEDGE_RATIO_FIT_MAX_CHANGE", "HEDGE_RATIO_FIT_MIN_BARS", "RATIO_FIT_FILE",
             "SYMBOL_MT5")

    def setUp(self):
        self._orig = {n: getattr(pb, n) for n in self.NAMES}
        self._tmp = tempfile.TemporaryDirectory()
        pb.RATIO_FIT_FILE = Path(self._tmp.name) / "ratio_fit.json"
        pb.HEDGE_RATIO = 10.0                       # the operator's expected k
        pb.HEDGE_RATIO_FIT_SYMBOL = "XAUUSD"
        pb.HEDGE_RATIO_FIT_MIN = 21 * 60 + 15
        pb.HEDGE_RATIO_FIT_MAX_CHANGE = 0.02
        pb.HEDGE_RATIO_FIT_MIN_BARS = 50
        pb.SYMBOL_MT5 = "GLD"

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(pb, n, v)
        self._tmp.cleanup()

    def _bot(self, mt5, logs=None):
        bot = make_bot([] if logs is None else logs)
        bot.mt5 = mt5
        bot.fx_rate, bot._broker_contract = 1.0, 1.0       # a share a lot
        return bot

    def test_start_fits_k_and_saves_it(self):
        bot = self._bot(self.Mt5(10.9))
        bot._setup_ratio_fit()
        self.assertAlmostEqual(pb.HEDGE_RATIO, 10.9, places=9)
        saved = json.loads(pb.RATIO_FIT_FILE.read_text(encoding="utf-8"))
        self.assertAlmostEqual(saved["k"], 10.9, places=6)
        self.assertEqual((saved["y"], saved["x"], saved["n"]), ("XAUUSD", "GLD", 200))

    def test_a_restart_before_the_next_fit_reuses_the_saved_k(self):
        self._bot(self.Mt5(10.9))._setup_ratio_fit()
        mt5 = self.Mt5(10.8)
        pb.HEDGE_RATIO = 10.0
        self._bot(mt5)._setup_ratio_fit()
        self.assertEqual(mt5.calls, 0)
        self.assertAlmostEqual(pb.HEDGE_RATIO, 10.9, places=6)

    def test_no_bars_refuses_to_start(self):
        with self.assertRaises(RuntimeError) as cm:
            self._bot(self.Mt5(10.9, n=10))._setup_ratio_fit()
        self.assertIn("refusing to start", str(cm.exception))
        self.assertEqual(pb.HEDGE_RATIO, 10.0)

    def _run_refit(self, bot, now):
        bot._refresh_ratio_fit(now)                 # starts the thread
        bot._ratio_job["thread"].join(5)
        bot._refresh_ratio_fit(now + 1)             # takes the result

    def test_the_daily_refit_resizes_the_hedge(self):
        bot = self._bot(self.Mt5(10.9))
        bot._setup_ratio_fit()
        bot.contract_size = 1.0 / pb.HEDGE_RATIO
        bot.hedger = types.SimpleNamespace(contract_size=bot.contract_size)
        bot.mt5.k = 10.95
        with mock.patch.object(CrossExchangeEngine, "_rederive_lot_gates") as gates:
            bot._refresh_ratio_fit(bot.ratio_fit["ts"] + 60)   # not due: nothing
            self.assertIsNone(bot._ratio_job)
            due = bot._ratio_fit_due(bot.ratio_fit["ts"])
            self._run_refit(bot, due + 1)
        self.assertAlmostEqual(pb.HEDGE_RATIO, 10.95, places=9)
        self.assertAlmostEqual(1.0 / bot.contract_size, 10.95, places=9)
        self.assertEqual(bot.hedger.contract_size, bot.contract_size)
        self.assertTrue(bot._hedge_dirty)
        gates.assert_called_once()

    def test_a_refit_too_far_off_is_not_taken(self):
        logs = []
        bot = self._bot(self.Mt5(10.9), logs)
        bot._setup_ratio_fit()
        bot.contract_size = 1.0 / pb.HEDGE_RATIO
        bot.mt5.k = 11.5                                    # +5.5%
        due = bot._ratio_fit_due(bot.ratio_fit["ts"])
        self._run_refit(bot, due + 1)
        self.assertAlmostEqual(pb.HEDGE_RATIO, 10.9, places=9)
        self.assertFalse(bot._hedge_dirty)
        self.assertIn("not taken", bot.ratio_fit_note)
        self.assertTrue(any("not taken" in m for m in logs))

    def test_a_failed_refit_keeps_k_and_retries(self):
        bot = self._bot(self.Mt5(10.9))
        bot._setup_ratio_fit()
        bot.mt5.n = 5
        due = bot._ratio_fit_due(bot.ratio_fit["ts"])
        self._run_refit(bot, due + 1)
        self.assertAlmostEqual(pb.HEDGE_RATIO, 10.9, places=9)
        self.assertGreater(bot._ratio_retry_t, due + 500)

    def test_the_fit_is_due_at_the_utc_time(self):
        day = 1_763_510_400.0                               # a UTC midnight
        self.assertEqual(CrossExchangeEngine._ratio_fit_due(day + 3600), day + 21 * 3600 + 900)
        self.assertEqual(CrossExchangeEngine._ratio_fit_due(day + 22 * 3600),
                         day + 86400 + 21 * 3600 + 900)


class SessionExitsOutsideTest(unittest.TestCase):
    """SESSION_EXITS_OUTSIDE (2026-11-19, MGC vs GLD): outside the entry
    sessions the bot is close-only within the hedge's hours, quiet beyond."""

    NAMES = ("SESSION_EXITS_OUTSIDE", "SESSION_EXITS_RANGES", "BLACKOUT_ZONE")

    def setUp(self):
        from zoneinfo import ZoneInfo
        self._orig = {n: getattr(pb, n) for n in self.NAMES}
        pb.SESSION_EXITS_OUTSIDE = True
        pb.SESSION_EXITS_RANGES = [(4 * 60 + 5, 19 * 60 + 55)]
        pb.BLACKOUT_ZONE = ZoneInfo("America/New_York")
        self.ny = pb.BLACKOUT_ZONE

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(pb, n, v)

    def _bot(self, kind="session"):
        from atjte.engines.common.blackout import Window
        bot = make_bot()
        bot._session_reopen_t = None
        bot.mt5_ok = True
        bot.ratio_reason = None
        bot.blackout = Window(0.0, 4e9, "outside trading sessions", kind)
        bot.blackout_next = None
        return bot

    def _at(self, y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=self.ny).timestamp()

    def test_after_the_close_exits_rest(self):
        bot = self._bot()
        t = self._at(2026, 11, 19, 17, 30)              # a Thursday, after 15:55
        self.assertTrue(bot._session_exits_only(t))
        self.assertFalse(bot._quotes_blocked(t))

    def test_outside_the_hedge_hours_or_a_weekend_it_is_quiet(self):
        bot = self._bot()
        for t in (self._at(2026, 11, 19, 21, 0), self._at(2026, 11, 20, 3, 0),
                  self._at(2026, 11, 21, 12, 0)):       # night, early, Saturday
            self.assertFalse(bot._session_exits_only(t))
            self.assertTrue(bot._quotes_blocked(t))

    def test_another_blackout_still_takes_everything_down(self):
        bot = self._bot(kind="event")
        t = self._at(2026, 11, 19, 17, 30)
        self.assertFalse(bot._session_exits_only(t))
        self.assertTrue(bot._quotes_blocked(t))

    def test_off_by_default(self):
        pb.SESSION_EXITS_OUTSIDE = False
        bot = self._bot()
        self.assertTrue(bot._quotes_blocked(self._at(2026, 11, 19, 17, 30)))


class PriceDecimalsTest(unittest.TestCase):
    """xyz:EUR vs EURUSD, 2026-09-25: FILL-MARK logged "spread +0.00" and
    fill_marks.csv kept 4 decimals (one pip) — the spread was not visible."""

    def test_the_scale_sets_the_decimals(self):
        self.assertEqual(pb._price_nd(1.1411), 5)
        self.assertEqual(pb._price_nd(4450.0), 2)
        self.assertEqual(pb._price_nd(66576.5), 2)
        self.assertEqual(pb._price_nd(None), 2)


class PanelLeaseTest(unittest.TestCase):
    """A bot the control panel STARTED exits cleanly once the panel's
    heartbeat is older than PANEL_LEASE_S; a bot started on its own (no
    ATJ_PANEL_HEARTBEAT) never looks."""

    def setUp(self):
        self._orig = (pb.PANEL_HEARTBEAT_FILE, pb.PANEL_LEASE_S)
        self._td = tempfile.TemporaryDirectory()
        self.hb = Path(self._td.name) / "acp_heartbeat.json"

    def tearDown(self):
        pb.PANEL_HEARTBEAT_FILE, pb.PANEL_LEASE_S = self._orig
        self._td.cleanup()

    def _beat(self, ts):
        self.hb.write_text(json.dumps({"ts": ts, "pid": 1}), encoding="utf-8")

    def _bot(self, watching=True, lease=60.0):
        pb.PANEL_HEARTBEAT_FILE = self.hb if watching else None
        pb.PANEL_LEASE_S = lease
        return make_bot([])

    def test_a_bot_started_on_its_own_never_exits_on_the_panel(self):
        bot = self._bot(watching=False)
        self._beat(0.0)                                    # ancient
        self.assertIsNone(bot._panel_lease_lapsed(10_000.0))

    def test_a_fresh_heartbeat_keeps_it_and_a_stale_one_ends_it(self):
        bot = self._bot()
        self._beat(1000.0)                                   # the panel beats, then starts it
        self.assertIsNone(bot._panel_lease_lapsed(1000.5))   # first loop pass
        self.assertIsNone(bot._panel_lease_lapsed(1030.0))   # 30 s old: fine
        self.assertIsNone(bot._panel_lease_lapsed(1030.5))   # inside the poll
        lapsed = bot._panel_lease_lapsed(1061.0)             # 61 s: over 60
        self.assertGreater(lapsed, 60.0)                     # past the lease: exit

    def test_a_panel_restart_inside_the_lease_keeps_the_bot(self):
        bot = self._bot()
        self._beat(1000.0)
        bot._panel_lease_lapsed(1001.0)
        self._beat(1055.0)                                   # the new panel beats
        self.assertIsNone(bot._panel_lease_lapsed(1100.0))

    def test_a_missing_file_is_judged_only_after_a_full_lease_from_start(self):
        bot = self._bot()
        self.assertIsNone(bot._panel_lease_lapsed(500.0))    # the lease starts here
        self.assertIsNone(bot._panel_lease_lapsed(559.0))
        self.assertIsNotNone(bot._panel_lease_lapsed(561.0))

    def test_an_unreadable_file_is_a_missing_beat_not_a_crash(self):
        bot = self._bot()
        self.hb.write_text("{half a", encoding="utf-8")
        self.assertIsNone(bot._panel_lease_lapsed(100.0))
        self.assertIsNotNone(bot._panel_lease_lapsed(161.0))

    def test_none_turns_it_off(self):
        bot = self._bot(lease=None)
        self._beat(0.0)
        self.assertIsNone(bot._panel_lease_lapsed(10_000.0))


class Mt5HealthGateTest(unittest.TestCase):
    """MT5 unfit to hedge = quotes down at once, with the reason; checked
    every MT5_HEALTH_INTERVAL_S, every MT5_HEALTH_RETRY_S while unfit; a
    channel that stopped answering is re-opened."""

    class Term:
        def __init__(self):
            self.h = {"ok": True, "reachable": True, "reasons": []}
            self.calls = 0
            self.reconnects = 0

        def health(self):
            self.calls += 1
            return dict(self.h)

        def reconnect(self):
            self.reconnects += 1
            self.h = {"ok": True, "reachable": True, "reasons": []}

    def _bot(self):
        logs = []
        bot = make_bot(logs)
        bot.mt5 = self.Term()
        retired = []
        bot._retire_all_quotes = retired.append
        return bot, logs, retired

    def test_unfit_takes_the_quotes_down_with_the_reason(self):
        bot, logs, retired = self._bot()
        bot._check_mt5_health(0.0, force=True)
        self.assertTrue(bot.mt5_ok)
        bot.mt5.h = {"ok": False, "reachable": True,
                     "reasons": ["Algo Trading is disabled in the terminal"]}
        bot._check_mt5_health(pb.MT5_HEALTH_INTERVAL_S + 0.1)
        self.assertFalse(bot.mt5_ok)
        self.assertTrue(bot._quotes_blocked(10.0))
        self.assertTrue(retired and "Algo Trading" in retired[0])
        self.assertTrue(any("cannot hedge" in m for m in logs))
        bot.mt5.h = {"ok": True, "reachable": True, "reasons": []}
        bot._check_mt5_health(pb.MT5_HEALTH_INTERVAL_S + 0.1 + pb.MT5_HEALTH_RETRY_S + 0.1)
        self.assertTrue(bot.mt5_ok)                              # re-checked sooner
        self.assertTrue(any("can hedge again" in m for m in logs))

    def test_the_cadence(self):
        bot, _, _ = self._bot()
        bot._check_mt5_health(0.0, force=True)
        bot._check_mt5_health(pb.MT5_HEALTH_INTERVAL_S - 0.5)   # too soon
        self.assertEqual(bot.mt5.calls, 1)
        bot._check_mt5_health(pb.MT5_HEALTH_INTERVAL_S + 0.1)
        self.assertEqual(bot.mt5.calls, 2)

    def test_a_silent_channel_is_reopened(self):
        bot, logs, _ = self._bot()
        bot.mt5.h = {"ok": False, "reachable": False, "reasons": ["not answering"]}
        bot._check_mt5_health(100.0, force=True)
        self.assertEqual(bot.mt5.reconnects, 1)
        self.assertTrue(bot.mt5_ok)                              # back after the reopen
        self.assertTrue(any("re-opened" in m for m in logs))

    def test_a_client_without_health_is_trusted_as_before(self):
        bot, _, _ = self._bot()
        bot.mt5 = object()
        self.assertTrue(bot._check_mt5_health(0.0, force=True)["ok"])


class DeriskWiringTest(unittest.TestCase):
    """The margin de-risk latch: what it quotes, that it out-ranks every
    other gate, and that it is sticky until the position is flat."""

    def setUp(self):
        self._orig = (pb.DERISK_VENUE_AVAILABLE_MARGIN_USD, pb.DERISK_VENUE_LIQ_DISTANCE_PCT,
                      pb.DERISK_MT5_MARGIN_LEVEL, pb.DERISK_MT5_FREE_MARGIN,
                      pb.BASIS_TRIGGER, pb.OPTIMIZE_LIMIT_OFFSET, pb.LIVE_TRADING)
        pb.DERISK_VENUE_AVAILABLE_MARGIN_USD = pb.DERISK_VENUE_LIQ_DISTANCE_PCT = None
        pb.DERISK_MT5_MARGIN_LEVEL = pb.DERISK_MT5_FREE_MARGIN = None
        pb.BASIS_TRIGGER = False
        pb.OPTIMIZE_LIMIT_OFFSET = None
        pb.LIVE_TRADING = False
        # one reading arms it here; DeriskConfirmTest has the second read
        self._confirm = pb.DERISK_CONFIRM_S
        pb.DERISK_CONFIRM_S = 0.0

    def tearDown(self):
        (pb.DERISK_VENUE_AVAILABLE_MARGIN_USD, pb.DERISK_VENUE_LIQ_DISTANCE_PCT,
         pb.DERISK_MT5_MARGIN_LEVEL, pb.DERISK_MT5_FREE_MARGIN, pb.BASIS_TRIGGER,
         pb.OPTIMIZE_LIMIT_OFFSET, pb.LIVE_TRADING) = self._orig
        pb.DERISK_CONFIRM_S = self._confirm

    @staticmethod
    def _armed(pos):
        bot = make_bot([])
        bot.venue_pos_units = pos
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4460.0, 4460.2, 4460.1
        bot.venue_ticker = types.SimpleNamespace(mid=4450.5, bid=4450.4, ask=4450.6)
        bot.venue = StubVenue(StubExchange())
        bot.venue.price_tick = 0.1
        bot._clip_units = lambda: 1.0
        return bot

    def test_long_exits_at_the_ask_short_at_the_bid(self):
        bot = self._armed(3.0)
        (o,) = bot._flatten_orders()
        self.assertEqual((o.key, o.side, o.purpose), (pb.RISK_FLAT_KEY, "sell", "exit"))
        self.assertAlmostEqual(o.size, 1.0)              # the order size, not the position
        # the level prices the order AT the touch: MT5 ask + level = the venue ask
        self.assertAlmostEqual(bot.xau_ask + o.level, bot.venue_ticker.ask)
        self.assertAlmostEqual(bot._maker_price("sell", o.level), bot.venue_ticker.ask)
        bot.venue_pos_units = -2.0
        (o,) = bot._flatten_orders()
        self.assertEqual((o.side, o.size), ("buy", 1.0))
        self.assertAlmostEqual(bot.xau_bid + o.level, bot.venue_ticker.bid)
        self.assertAlmostEqual(bot._maker_price("buy", o.level), bot.venue_ticker.bid)

    def test_the_pegged_exit_works_down_in_order_size_slices(self):
        bot = self._armed(2.5)
        sizes = []
        while abs(bot.venue_pos_units) > 1e-9:
            (o,) = bot._flatten_orders()
            sizes.append(o.size)
            bot.venue_pos_units = round(bot.venue_pos_units - o.size, 8)   # it filled
        self.assertEqual(sizes, [1.0, 1.0, 0.5])
        self.assertEqual(bot._flatten_orders(), [])

    def test_a_remainder_under_the_venue_minimum_goes_with_the_last_slice(self):
        bot = self._armed(1.05)
        bot.venue.amount_min = 0.1
        (o,) = bot._flatten_orders()
        self.assertAlmostEqual(o.size, 1.05)             # 0.05 alone could never trade

    def test_without_an_order_size_it_is_the_whole_position(self):
        bot = self._armed(3.0)
        bot._clip_units = lambda: 0.0
        (o,) = bot._flatten_orders()
        self.assertAlmostEqual(o.size, 3.0)

    def test_nothing_to_exit_or_nothing_to_price_it_off(self):
        bot = self._armed(0.0)
        self.assertEqual(bot._flatten_orders(), [])
        bot.venue_pos_units = 2.0
        bot.venue_ticker = None
        self.assertEqual(bot._flatten_orders(), [])
        bot.venue_ticker = types.SimpleNamespace(mid=4450.5, bid=4450.4, ask=4450.6)
        bot.xau_bid = bot.xau_ask = None
        self.assertEqual(bot._flatten_orders(), [])

    def test_it_replaces_the_strategy_and_outranks_every_gate(self):
        pb.BASIS_TRIGGER = True          # would drop everything (no average)
        bot = self._armed(3.0)
        bot._target_orders = _orders
        bot.close_only_reasons = ["daily loss limit hit"]
        bot.position_diverged = True
        bot.derisk_active = True
        keys = [d.key for d in bot._desired_orders()]
        self.assertEqual(keys, [pb.RISK_FLAT_KEY])

    def test_the_flatten_level_is_never_moved_by_the_limit_optimiser(self):
        pb.OPTIMIZE_LIMIT_OFFSET = 0.25
        bot = self._armed(3.0)
        bot.basis_avg_ask = -4.0         # would pull a normal sell to −4.25
        (o,) = bot._flatten_orders()
        self.assertAlmostEqual(bot._quote_level(o), o.level)

    def test_arms_on_a_threshold_and_is_sticky_until_restart(self):
        # sample_project's _risk_latched: never released while the process
        # lives — the signals all recover as the position is unwound
        pb.DERISK_MT5_MARGIN_LEVEL = 200.0
        logs = []
        bot = self._armed(3.0)
        pb._log = lambda m, _a=logs: _a.append(m)
        bot.mt5_margin_level = 150.0
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        self.assertTrue(any("LIQUIDATION THRESHOLD" in m for m in logs))
        bot.mt5_margin_level = 900.0     # recovered, but still holding
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        bot.venue_pos_units = 0.0            # flat: still latched, and quoting nothing
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        self.assertEqual(bot.derisk_reasons, ["Hedge margin level 150% < 200%"])
        self.assertEqual(bot._flatten_orders(), [])
        bot._target_orders = _orders
        self.assertEqual(bot._desired_orders(), [])
        bot._update_gate_reasons()       # ... and it says so in the entry gate
        self.assertTrue(any("liquidation threshold hit" in r for r in bot.close_only_reasons))

    def test_maker_pegged_rests_one_order_size_at_the_touch(self):
        """LIQUIDATION_EXIT_MODE 'maker-pegged': one maker order of the order
        size at a time (2026-10-19; was the whole position), however long it
        takes."""
        bot = self._armed(3.0)
        with mock.patch.object(pb, "LIQUIDATION_EXIT_MODE", "maker-pegged"),                 mock.patch.object(pb, "MARKET_PAIR", False):
            (o,) = bot._flatten_orders()
            self.assertEqual(o.size, 1.0)
            self.assertFalse(bot._taker_allowed(o))

    def test_chunks_take_capped_slices_at_an_interval(self):
        """LIQUIDATION_EXIT_MODE 'market-chunks' (2026-10-19; was 'chunks'): one chunk per
        EXIT_CHUNK_INTERVAL_S — a limit that may take, at most
        EXIT_MAX_SLIPPAGE_BPS from the mid, sized to the smallest of the
        position, the order size and a share of the book's depth inside that
        price; nothing between chunks (the last one's rest is cancelled)."""
        bot = self._armed(3.0)
        bot.venue_ticker = types.SimpleNamespace(mid=4450.5, bid=4450.4, ask=4450.6)
        # bids: 0.4 at 4450.4, 0.4 at 4445, 9 at 4430 (beyond a 25 bp cap: 4439.4)
        bot.feed = types.SimpleNamespace(get_book=lambda: {
            "bids": [[4450.4, 0.4], [4445.0, 0.4], [4430.0, 9.0]],
            "asks": [[4450.6, 1.0]]})
        with mock.patch.object(pb, "LIQUIDATION_EXIT_MODE", "market-chunks"),                 mock.patch.object(pb, "EXIT_CHUNK_INTERVAL_S", 5.0),                 mock.patch.object(pb, "EXIT_MAX_SLIPPAGE_BPS", 25.0),                 mock.patch.object(pb, "EXIT_MAX_BOOK_SHARE", 0.5),                 mock.patch.object(pb, "MARKET_PAIR", False),                 mock.patch.object(pb.time, "time") as clock:
            clock.return_value = 1000.0
            (o,) = bot._flatten_orders()
            self.assertTrue(bot._taker_allowed(o))
            self.assertEqual(o.side, "sell")
            # half of the 0.8 the book holds within 25 bp of 4450.5 (>= 4439.37);
            # below the order size (1.0) and the position (3.0)
            self.assertAlmostEqual(o.size, 0.4)
            price = bot.ref_ask + o.level
            self.assertAlmostEqual(price, 4450.5 * (1 - 0.0025), places=6)
            clock.return_value = 1003.0                       # between chunks
            self.assertEqual(bot._flatten_orders(), [])
            clock.return_value = 1005.5                       # the next chunk
            self.assertEqual(len(bot._flatten_orders()), 1)
            # a deep book: the order size caps it
            bot.feed = types.SimpleNamespace(get_book=lambda: {
                "bids": [[4450.4, 50.0]], "asks": [[4450.6, 1.0]]})
            clock.return_value = 1011.0
            (o,) = bot._flatten_orders()
            self.assertAlmostEqual(o.size, 1.0)

    def test_a_market_pair_strategy_always_chunks(self):
        bot = self._armed(3.0)
        bot.feed = types.SimpleNamespace(get_book=lambda: None)   # no book: the order size
        with mock.patch.object(pb, "MARKET_PAIR", True),                 mock.patch.object(pb, "LIVE_TRADING", True),                 mock.patch.object(pb, "LIQUIDATION_EXIT_MODE", "maker-pegged"):
            (o,) = bot._flatten_orders()
            self.assertEqual(o.size, 1.0)                     # the clip, not 3.0

    def test_ibkr_excess_liquidity_arms_it_now_or_ahead(self):
        """2026-10-19: IBKR liquidates on the account's excess liquidity; a
        fall below the floor NOW or at IBKR's next margin change (the
        look-ahead, e.g. the overnight requirement) closes the position."""
        with mock.patch.object(pb, "DERISK_VENUE_EXCESS_LIQUIDITY_USD", 2000.0):
            bot = self._armed(3.0)
            bot.venue_excess_liquidity, bot.venue_excess_ahead = 5000.0, 6000.0
            bot._update_derisk()
            self.assertFalse(bot.derisk_active)
            bot.venue_excess_ahead = 1500.0                  # tonight's requirement
            bot._update_derisk()
            self.assertTrue(bot.derisk_active)
            self.assertIn("next margin change", bot.derisk_reasons[0])

    def test_a_dated_future_is_closed_before_delivery(self):
        """2026-10-19: inside CLOSE_BEFORE_DELIVERY_DAYS of the first delivery
        day the position is closed through the threshold's exit, and a flat
        book rests no entry; outside it, nothing happens."""
        from datetime import timedelta, timezone as tz
        bot = self._armed(3.0)
        now = time.time()
        when = datetime.fromtimestamp(now, tz=tz.utc) + timedelta(days=5)
        bot._delivery_date = lambda: when
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", 3):
            self.assertIsNone(bot._delivery_close(now))
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", 7):
            why = bot._delivery_close(now)
            self.assertIn("delivers", why)
            bot.delivery_close_reason = why
            bot._update_derisk()
            self.assertTrue(bot.derisk_active)
            self.assertEqual(bot._flatten_orders()[0].side, "sell")
            flat = self._armed(0.0)
            flat.delivery_close_reason = why
            flat._update_derisk()
            self.assertFalse(flat.derisk_active)             # nothing to close ...
            flat._update_gate_reasons()
            self.assertIn(why, flat.close_only_reasons)      # ... and no entry rests
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", None):
            self.assertIsNone(bot._delivery_close(now))
        bot._delivery_date = lambda: None                    # a perpetual never delivers
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", 7):
            self.assertIsNone(bot._delivery_close(now))

    def test_a_dated_future_is_closed_on_a_fixed_date(self):
        """2026-10-19: from CLOSE_BEFORE_DELIVERY_DATE on, the same close (and
        through the same exit, so LIQUIDATION_EXIT_MODE applies); before it,
        nothing; with the days too, whichever comes first; never on a market
        that does not deliver."""
        from datetime import timedelta, timezone as tz
        bot = self._armed(3.0)
        now = time.time()
        today = datetime.fromtimestamp(now, tz=tz.utc)
        bot._delivery_date = lambda: today + timedelta(days=30)
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", None):
            with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DATE", today + timedelta(hours=1)):
                self.assertIsNone(bot._delivery_close(now))
            with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DATE", today - timedelta(hours=1)):
                why = bot._delivery_close(now)
                self.assertIn("CLOSE_BEFORE_DELIVERY_DATE", why)
                bot.delivery_close_reason = why
                bot._update_derisk()
                self.assertTrue(bot.derisk_active)
                with mock.patch.object(pb, "LIQUIDATION_EXIT_MODE", "market-chunks"):
                    with mock.patch.object(bot, "_flatten_chunk", return_value=["chunk"]) as fc:
                        self.assertEqual(bot._flatten_orders(), ["chunk"])
                        fc.assert_called_once()
        # the days reach first: the days' reason, the date not yet due
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DAYS", 40), \
                mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DATE", today + timedelta(days=5)):
            self.assertIn("CLOSE_BEFORE_DELIVERY_DAYS", bot._delivery_close(now))
        bot._delivery_date = lambda: None                    # a perpetual never delivers
        with mock.patch.object(pb, "CLOSE_BEFORE_DELIVERY_DATE", today - timedelta(days=1)):
            self.assertIsNone(bot._delivery_close(now))

    def test_the_delivery_date_comes_from_the_market(self):
        bot = self._armed(1.0)
        markets = {"info": {"firstDeliveryDate": "20261201"}, "expiry": None}
        bot.venue = types.SimpleNamespace(symbol="MGC", exchange=types.SimpleNamespace(
            market=lambda s: markets))
        self.assertEqual(bot._delivery_date().strftime("%Y-%m-%d"), "2026-12-01")
        markets["info"] = {"contractMonth": "202612"}
        self.assertEqual(bot._delivery_date().strftime("%Y-%m-%d"), "2026-12-01")
        markets["info"], markets["expiry"] = {}, 1_798_502_400_000      # 2026-12-29
        self.assertEqual(bot._delivery_date().strftime("%Y-%m-%d"), "2026-12-29")
        markets["expiry"] = None
        self.assertIsNone(bot._delivery_date())

    def test_liquidation_distance_arms_it(self):
        pb.DERISK_VENUE_LIQ_DISTANCE_PCT = 5.0
        base, pb.LIQ_DISTANCE_BASE = pb.LIQ_DISTANCE_BASE, "mark"
        try:
            bot = self._armed(3.0)
            bot.mark_px, bot.venue_liq_px = 4400.0, 4290.0     # 2.5 % of mark away
            bot._update_derisk()
            self.assertAlmostEqual(bot.liq_distance_pct, 2.5)
            self.assertTrue(bot.derisk_active)
        finally:
            pb.LIQ_DISTANCE_BASE = base

    def test_the_entry_cushion_arms_it(self):
        # entry 10 from liquidation, the mark 2 from it: 20% of the cushion left
        pb.DERISK_VENUE_LIQ_DISTANCE_PCT = 25.0
        base, pb.LIQ_DISTANCE_BASE = pb.LIQ_DISTANCE_BASE, "entry"
        try:
            bot = self._armed(3.0)
            bot.venue_entry_px = 4400.0
            bot.mark_px, bot.venue_liq_px = 4392.0, 4390.0
            bot._update_derisk()
            self.assertAlmostEqual(bot.liq_distance_pct, 20.0)
            self.assertTrue(bot.derisk_active)
            # no entry price: the measure cannot arm
            bot2 = self._armed(3.0)
            bot2.venue_entry_px = None
            bot2.mark_px, bot2.venue_liq_px = 4392.0, 4390.0
            bot2._update_derisk()
            self.assertIsNone(bot2.liq_distance_pct)
        finally:
            pb.LIQ_DISTANCE_BASE = base

    def test_flat_and_unreadable_figures_never_arm_it(self):
        pb.DERISK_VENUE_AVAILABLE_MARGIN_USD = 500.0
        bot = self._armed(0.0)
        bot.venue_available_margin = 10.0
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)              # nothing to exit
        bot.venue_pos_units = 3.0
        bot.venue_available_margin = None                   # read failed
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)

    def test_the_flatten_quote_goes_out_reduce_only(self):
        pb.LIVE_TRADING = True
        bot = self._armed(3.0)
        bot.derisk_active = True
        bot._ops_tokens, bot._ops_refill_t = 10.0, time.time()
        bot._sync_quotes()
        self.assertEqual(len(bot.venue.placed), 1)
        placed = bot.venue.placed[0]
        self.assertEqual(placed["side"], "sell")
        self.assertTrue(placed["params"].get("reduceOnly"))
        self.assertTrue(placed["params"].get("postOnly"))
        self.assertAlmostEqual(placed["price"], bot.venue_ticker.ask)



class HedgeRatioTest(unittest.TestCase):
    """HEDGE_RATIO = k: spread = venue − k × MT5, and k MT5 units hedge one
    venue unit. A GLD-like share (k = 0.1 oz) against an XAUUSD whose lot
    is 100 oz: one lot hedges 1000 shares, and every size stays in shares."""

    K = 0.1

    def setUp(self):
        self._orig = pb.HEDGE_RATIO
        pb.HEDGE_RATIO = self.K

    def tearDown(self):
        pb.HEDGE_RATIO = self._orig

    def _bot(self, logs=None):
        bot = make_bot(logs)
        bot.contract_size = 100.0 / self.K       # what startup sets from the broker's 100
        bot.volume_step = bot.volume_min = 0.01
        bot.xau_bid, bot.xau_ask, bot.xau_mid = 4000.0, 4000.4, 4000.2
        bot.venue_ticker = types.SimpleNamespace(mid=400.05, bid=400.0, ask=400.1)
        return bot

    def test_the_mt5_quote_is_read_in_venue_terms(self):
        bot = self._bot()
        self.assertAlmostEqual(bot.ref_bid, 400.0)
        self.assertAlmostEqual(bot.ref_ask, 400.04)
        self.assertAlmostEqual(bot.ref_mid, 400.02)
        self.assertEqual(bot.mt5_contract_size, 100.0)    # the report keeps the broker's
        bot.xau_bid = None
        self.assertIsNone(bot.ref_bid)

    def test_orders_are_priced_off_k_times_the_mt5_side(self):
        bot = self._bot()
        bot.venue_ticker = types.SimpleNamespace(mid=401.0, bid=400.0, ask=402.0)
        self.assertAlmostEqual(bot._maker_price("buy", 0.5), 400.5)    # 0.1 × 4000 + 0.5
        # 0.1 × 4000.4 + 1.2 = 401.24: a sell rounds UP to the tick, never below its level
        self.assertAlmostEqual(bot._maker_price("sell", 1.2), 401.3)

    def test_a_resting_quote_rounds_to_its_better_tick_never_past_its_level(self):
        """1OZ's L2, 2026-10-08: MT5 bid 4137.00 + level 24.397 = 4161.397
        went out at 4161.50 (nearest tick), 0.10 past the level — and the
        quotes rounded towards the market are the ones that fill. A buy now
        rounds DOWN, a sell UP; an exact tick stays where it is."""
        bot = self._bot()
        bot.venue.price_tick = 0.25                          # 1OZ's tick
        bot.xau_bid, bot.xau_ask = 41370.0, 41370.4          # × HEDGE_RATIO 0.1
        bot.venue_ticker = types.SimpleNamespace(mid=4162.0, bid=4161.0, ask=4163.0)
        self.assertAlmostEqual(bot._maker_price("buy", 24.397), 4161.25)    # not 4161.50
        self.assertAlmostEqual(bot._maker_price("buy", 24.5), 4161.5)       # on the tick
        self.assertAlmostEqual(bot._maker_price("sell", 25.0), 4162.25)     # 4162.04 -> up
        self.assertAlmostEqual(bot._taker_price("buy", 24.397), 4161.25)    # same rule
        for lvl in (24.01, 24.13, 24.26, 24.38, 24.49):
            p = bot._maker_price("buy", lvl)
            self.assertLessEqual(p - bot.ref_bid, lvl + 1e-9, lvl)          # never past

    def test_the_derisk_exit_level_is_in_venue_terms(self):
        bot = self._bot()
        bot.venue_pos_units = 50.0
        (o,) = bot._flatten_orders()
        self.assertEqual(o.side, "sell")
        self.assertAlmostEqual(o.level, 400.1 - 400.04, places=6)
        self.assertAlmostEqual(bot._maker_price("sell", o.level), bot.venue_ticker.ask)

    def test_the_mt5_book_is_counted_in_venue_units(self):
        bot = self._bot()
        short = types.SimpleNamespace(raw={"magic": pb.MT5_MAGIC}, size=0.1,
                                      side=pb.PositionSide.SHORT, entry_price=4000.0)
        other = types.SimpleNamespace(raw={"magic": pb.MT5_MAGIC + 1}, size=5.0,
                                      side=pb.PositionSide.LONG, entry_price=3900.0)
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: [short, other])
        self.assertAlmostEqual(bot._read_mt5_net_units(), -100.0)      # 10 oz = 100 shares
        units, avg = bot._read_mt5_book()
        self.assertAlmostEqual(units, -100.0)
        self.assertAlmostEqual(avg, 400.0)                             # k × the open price

    def test_the_parity_hedge_is_k_times_the_venue_position(self):
        logs = []
        bot = self._bot(logs)
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: [])
        bot.venue_pos_units = 250.0                        # long 250 shares = 25 oz
        pb.LIVE_TRADING, live = False, pb.LIVE_TRADING
        try:
            bot._hedge(source="reconcile")
        finally:
            pb.LIVE_TRADING = live
        self.assertTrue(any("would hedge (reconcile): sell 0.25 lot" in m for m in logs),
                        logs)

    def test_a_hedge_is_booked_at_its_notional(self):
        bot = self._bot()
        bot._book_hedge(pb.OrderSide.SELL, 0.1, types.SimpleNamespace(raw={"price": 4000.0}))
        self.assertAlmostEqual(bot.mt5_ledger.inv_units, -100.0)      # shares
        self.assertAlmostEqual(bot.mt5_ledger.avg_cost, 400.0)        # USD per share
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 0.1 * 100 * 4000.0)
        bot._book_hedge(pb.OrderSide.BUY, 0.1, types.SimpleNamespace(raw={"price": 3990.0}))
        self.assertAlmostEqual(bot.day.realized_mt5_usd, 10 * 10.0)   # 10 oz, 10 USD lower

    # ── the guard: k must match the prices (atjte.engines.common.ratio) ───
    def _guard_bot(self, venue_mid=400.0, mt5_mid=4000.0, logs=None):
        bot = self._bot(logs)
        bot.feed = types.SimpleNamespace(
            get_ticker=lambda: (None if venue_mid is None
                                else types.SimpleNamespace(mid=venue_mid)))
        bot.mt5 = types.SimpleNamespace(
            get_ticker=lambda sym: types.SimpleNamespace(mid=mt5_mid))
        bot.venue.exchange.fetch_ticker = lambda sym: (_ for _ in ()).throw(
            RuntimeError("no REST in tests"))
        return bot

    def test_startup_verifies_a_matching_ratio(self):
        logs = []
        bot = self._guard_bot(logs=logs)          # k 0.1 vs 400 / 4000
        bot._verify_hedge_ratio()
        self.assertAlmostEqual(bot.ratio_implied, 0.1)
        self.assertTrue(any("hedge ratio verified" in m for m in logs), logs)

    def test_startup_refuses_a_ratio_a_decimal_place_off(self):
        for k, hint in ((1.0, "10× too high"), (0.01, "10× too low"), (10.0, "INVERTED")):
            pb.HEDGE_RATIO = k
            with self.assertRaises(RuntimeError) as cm:
                self._guard_bot()._verify_hedge_ratio()
            self.assertIn(hint, str(cm.exception))
            self.assertIn("refusing to start", str(cm.exception))

    def _unpriced_then(self, bot, polls_without):
        """The venue leg reads as unpriced for *polls_without* reads (a
        market's daily break), then 400."""
        n = {"reads": 0}

        def tk():
            n["reads"] += 1
            return None if n["reads"] <= polls_without else types.SimpleNamespace(mid=400.0)
        bot.feed = types.SimpleNamespace(get_ticker=tk)
        bot.RATIO_WAIT_POLL_S = 0.0
        return n

    def test_startup_waits_for_an_unpriced_leg_then_verifies(self):
        logs = []
        bot = self._guard_bot(logs=logs)
        n = self._unpriced_then(bot, polls_without=3)
        bot._verify_hedge_ratio()                 # no raise: it waited
        self.assertEqual(n["reads"], 4)
        self.assertAlmostEqual(bot.ratio_implied, 0.1)
        self.assertTrue(any("waiting for prices" in m for m in logs), logs)
        self.assertTrue(any("both legs priced" in m for m in logs), logs)
        self.assertTrue(any("hedge ratio verified" in m for m in logs), logs)
        # the REST failure behind each unpriced read is said once, not per poll
        self.assertEqual(sum("REST ticker failed" in m for m in logs), 1, logs)

    def test_a_wrong_ratio_still_refuses_once_the_leg_is_priced(self):
        pb.HEDGE_RATIO = 1.0                      # 10x off the prices
        bot = self._guard_bot()
        self._unpriced_then(bot, polls_without=2)
        with self.assertRaises(RuntimeError) as cm:
            bot._verify_hedge_ratio()
        self.assertIn("refusing to start", str(cm.exception))

    def test_a_stop_signal_ends_the_wait_for_prices(self):
        logs = []
        bot = self._guard_bot(venue_mid=None, logs=logs)   # never priced
        bot.RATIO_WAIT_POLL_S = 0.0
        with tempfile.TemporaryDirectory() as d:
            stop = Path(d) / "stop.signal"
            stop.write_text("", encoding="utf-8")
            with mock.patch.object(pb, "STOP_FILE", stop):
                with self.assertRaises(pb._StartupStopped):
                    bot._verify_hedge_ratio()
            self.assertFalse(stop.exists())       # consumed, as the run loop does
        self.assertTrue(any("while waiting for prices" in m for m in logs), logs)

    def test_an_override_for_this_exact_k_starts_with_a_warning(self):
        logs = []
        pb.HEDGE_RATIO = 1.0                      # 10x off the prices
        with mock.patch.object(pb, "RATIO_OVERRIDDEN", True):
            bot = self._guard_bot(logs=logs)
            bot._verify_hedge_ratio()             # no raise
            self.assertIn("too high", bot.ratio_mismatch)
            self.assertTrue(any("RATIO OVERRIDE" in m for m in logs), logs)
            bot.venue_ticker = types.SimpleNamespace(mid=400.0, bid=399.9, ask=400.1)
            bot.xau_mid = 4000.0
            bot._check_ratio_live()               # mismatch published, not gated
            self.assertIsNotNone(bot.ratio_mismatch)
            self.assertIsNone(bot.ratio_reason)
            self.assertFalse(bot._quotes_blocked(time.time()))
        with self.assertRaises(RuntimeError) as cm:   # no override: refused, with the way out
            self._guard_bot()._verify_hedge_ratio()
        self.assertIn("HEDGE_RATIO_OVERRIDE = 1", str(cm.exception))

    def test_the_check_can_be_turned_off(self):
        orig = pb.HEDGE_RATIO_TOLERANCE
        pb.HEDGE_RATIO_TOLERANCE, pb.HEDGE_RATIO = None, 1.0
        try:
            self._guard_bot()._verify_hedge_ratio()   # no raise
        finally:
            pb.HEDGE_RATIO_TOLERANCE = orig

    def test_live_prices_that_disagree_take_the_quotes_down(self):
        bot = self._bot()
        bot.venue_ticker = types.SimpleNamespace(mid=400.0, bid=399.9, ask=400.1)
        bot.xau_mid = 4000.0
        bot._check_ratio_live()
        self.assertIsNone(bot.ratio_reason)
        self.assertFalse(bot._quotes_blocked(time.time()))
        bot.venue_ticker = types.SimpleNamespace(mid=480.0, bid=479.9, ask=480.1)  # +20%
        bot._check_ratio_live()
        self.assertIn("1.2× too low", bot.ratio_reason)    # the prices now imply 0.12
        self.assertTrue(bot._quotes_blocked(time.time()))
        bot.derisk_active = True                  # the de-risk exit is exempt
        self.assertFalse(bot._quotes_blocked(time.time()))
        bot.derisk_active = False
        bot.xau_mid = None                        # no reading: keep the verdict
        bot._check_ratio_live()
        self.assertIsNotNone(bot.ratio_reason)

    def test_samples_of_another_ratio_are_not_reloaded(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(pb, "SAMPLES_FILE", tmp / "spread_1s.json"):
            bot = self._bot([])
            bot._samples, bot._sample_t = deque(maxlen=1000), 0.0
            bot.spread_now = 0.03
            bot._samples_persist_t = 0.0
            bot._sample_spread(time.time())                 # written at k = 0.1
            same = self._bot([])
            same._samples, same._sample_t = deque(maxlen=1000), 0.0
            same._load_samples()
            self.assertEqual(len(same._samples), 1)
            pb.HEDGE_RATIO = 1.0                            # the project's k changed
            logs = []
            other = self._bot(logs)
            other._samples, other._sample_t = deque(maxlen=1000), 0.0
            other._load_samples()
            self.assertEqual(len(other._samples), 0)
            self.assertTrue(any("not reloaded" in m for m in logs), logs)


class HedgeSplitAndRefusalTest(unittest.TestCase):
    """2026-10-15: a 316.6-lot startup hedge, above the symbol's volume_max,
    refused 10014 and resent unchanged ~35 times in 25 minutes; and the book
    it would have doubled sat under another magic the bot could not see."""

    def setUp(self):
        self._saved = (pb.LIVE_TRADING, pb.MT5_SETTLE_WAIT_S, pb.MT5_ADOPT_MAGICS,
                       pb.MT5_REFUSED_HOLD_S, pb.HEDGE_THRESHOLD_UNITS)
        pb.LIVE_TRADING, pb.MT5_SETTLE_WAIT_S, pb.MT5_REFUSED_HOLD_S = True, 0.0, 600.0
        pb.HEDGE_THRESHOLD_UNITS = 1.0

    def tearDown(self):
        (pb.LIVE_TRADING, pb.MT5_SETTLE_WAIT_S, pb.MT5_ADOPT_MAGICS,
         pb.MT5_REFUSED_HOLD_S, pb.HEDGE_THRESHOLD_UNITS) = self._saved

    def _bot(self, refuse=None, err="order rejected: retcode=10014 'Invalid volume'",
             positions=()):
        logs = []
        bot = make_bot(logs)
        calls = []
        bot.hedger = types.SimpleNamespace(
            rebase=lambda units, why: calls.append(("rebase", round(units, 6))),
            parity_sent=lambda units, why: calls.append(("sent", round(units, 6))),
            quiet=lambda now=None: False, status=lambda: {"idle": True})
        bot.contract_size, bot.volume_step, bot.volume_min = 100.0, 0.01, 0.01
        bot.volume_max = 100.0
        bot._close_by_unsupported = True
        gateway_reads(bot)
        bot._read_mt5_net_units = lambda: 0.0
        bot.mt5_net_units = 0.0
        bot.counters["hedges"] = 0
        bot.hedge_ok = True
        sent = []

        def place_order(symbol, side, lots, *a, **k):
            if refuse is not None and refuse(len(sent), lots):
                raise RuntimeError(err)
            sent.append((side.value, lots))
            return types.SimpleNamespace(order_id=f"T{len(sent)}", filled=lots,
                                         raw={"price": 4300.0})
        bot.mt5 = types.SimpleNamespace(place_order=place_order,
                                        get_positions=lambda symbol=None: list(positions))
        return bot, sent, calls, logs

    def test_a_parity_hedge_over_volume_max_goes_as_several_orders(self):
        bot, sent, calls, logs = self._bot()
        bot.venue_pos_units = -31660.0                      # 316.6 lot to buy
        bot._hedge(source="startup")
        self.assertEqual(sent, [("buy", 100.0), ("buy", 100.0), ("buy", 100.0),
                                ("buy", 16.6)])
        self.assertEqual(bot.counters["hedges"], 4)
        self.assertTrue(bot.hedge_ok)
        self.assertEqual(calls, [("rebase", 0.0)])
        self.assertTrue(any("4 orders <= 100 lot" in m for m in logs), logs)

    def test_a_refusal_mid_sequence_hands_off_only_what_filled(self):
        bot, sent, calls, logs = self._bot(refuse=lambda n, lots: n == 2)
        bot.venue_pos_units = -31660.0
        bot._hedge(source="reconcile")
        self.assertEqual(sent, [("buy", 100.0), ("buy", 100.0)])
        self.assertEqual(calls, [("sent", 20000.0)])         # 200 lot, never 316.6
        self.assertEqual(bot.counters["hedges"], 2)
        self.assertFalse(bot.hedge_ok)

    def test_a_permanent_refusal_is_held_not_resent_unchanged(self):
        bot, sent, calls, logs = self._bot(refuse=lambda n, lots: True)
        bot.venue_pos_units = -500.0                        # 5 lot
        bot._hedge(source="reconcile")
        self.assertFalse(bot.hedge_ok)
        self.assertEqual(bot.hedge_refusal["retcode"], 10014)
        self.assertIn("invalid volume", bot.last_error)
        self.assertTrue(any("HEDGE REFUSED" in m for m in logs), logs)
        attempts = []
        bot.mt5.place_order = lambda *a, **k: attempts.append(a)
        for _ in range(5):                                   # every re-check after it
            bot._hedge(source="reconcile")
        self.assertEqual(attempts, [])                       # the same order: held
        self.assertTrue(any("HELD" in m for m in logs), logs)
        bot.venue_pos_units = -700.0                         # the drift moved: a NEW order
        bot._hedge(source="reconcile")
        self.assertEqual(len(attempts), 1)

    def test_the_hold_runs_out(self):
        bot, sent, calls, logs = self._bot(refuse=lambda n, lots: True)
        bot.venue_pos_units = -500.0
        bot._hedge(source="reconcile")
        bot.hedge_refusal["until"] = time.time() - 1.0
        attempts = []
        bot.mt5.place_order = lambda *a, **k: attempts.append(a)
        bot._hedge(source="reconcile")
        self.assertEqual(len(attempts), 1)

    def test_a_margin_refusal_is_not_held(self):
        bot, sent, calls, logs = self._bot(refuse=lambda n, lots: True,
                                           err="order rejected: retcode=10019 'No money'")
        bot.venue_pos_units = -500.0
        bot._hedge(source="reconcile")
        self.assertIsNone(bot.hedge_refusal)
        attempts = []
        bot.mt5.place_order = lambda *a, **k: attempts.append(a)
        bot._hedge(source="reconcile")
        self.assertEqual(len(attempts), 1)                   # one try per re-check, as before

    def test_a_hedge_too_large_to_split_is_refused_unsent_and_held(self):
        bot, sent, calls, logs = self._bot()
        bot.venue_pos_units = -1_000_000.0                   # 10,000 lot at 100 an order
        bot._hedge(source="startup")
        self.assertEqual(sent, [])
        self.assertFalse(bot.hedge_ok)
        self.assertEqual(bot.hedge_refusal["why"], "too large")

    # ── the inherited book ───────────────────────────────────────────────────
    @staticmethod
    def _pos(magic, lots, side="long"):
        return types.SimpleNamespace(size=lots, position_id=str(magic),
                                     side=pb.PositionSide.LONG if side == "long"
                                     else pb.PositionSide.SHORT,
                                     entry_price=4300.0, raw={"magic": magic})

    def test_an_unknown_magic_on_the_hedge_side_refuses_a_live_start(self):
        bot, sent, calls, logs = self._bot(positions=[self._pos(55555, 316.6)])
        bot._other_project_magics = lambda: {}
        with self.assertRaises(RuntimeError) as cm:
            bot._check_foreign_hedge_book(-31660.0)          # the venue short, unhedged
        self.assertIn("55555", str(cm.exception))
        self.assertIn("MT5_ADOPT_MAGICS", str(cm.exception))
        self.assertEqual(sent, [])

    def test_a_dry_run_only_warns(self):
        bot, sent, calls, logs = self._bot(positions=[self._pos(55555, 316.6)])
        bot._other_project_magics = lambda: {}
        pb.LIVE_TRADING = False
        bot._check_foreign_hedge_book(-31660.0)
        self.assertTrue(any("WARNING" in m and "55555" in m for m in logs), logs)

    def test_no_refusal_in_parity_on_the_other_side_or_for_another_project(self):
        bot, sent, calls, logs = self._bot(positions=[self._pos(55555, 316.6)])
        bot._other_project_magics = lambda: {}
        bot._check_foreign_hedge_book(-0.4)                  # under the threshold
        bot._check_foreign_hedge_book(31660.0)               # the hedge would SELL: no doubling
        bot._other_project_magics = lambda: {55555: "paxg_spot_arbitrage"}
        bot._check_foreign_hedge_book(-31660.0)              # that project's own book
        self.assertTrue(any("paxg_spot_arbitrage" in m for m in logs), logs)

    def test_adopted_magics_count_as_the_hedge_book(self):
        pb.MT5_ADOPT_MAGICS = (55555,)
        bot, sent, calls, logs = self._bot(positions=[self._pos(55555, 316.6),
                                                      self._pos(424242, 3.0)])
        del bot._read_mt5_net_units                          # the real read
        self.assertAlmostEqual(bot._read_mt5_net_units(), 31660.0)
        self.assertAlmostEqual(bot._read_mt5_book()[0], 31660.0)
        bot._other_project_magics = lambda: {}
        bot._check_foreign_hedge_book(31660.0)               # adopted: not foreign, no refusal
        with self.assertRaises(RuntimeError) as cm:          # an unadopted magic still is
            bot._check_foreign_hedge_book(-300.0)
        self.assertIn("424242", str(cm.exception))
        self.assertNotIn("magic 55555", str(cm.exception))

    def test_other_projects_magics_are_read_from_the_catalogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, magic, sym in (("mine", 1, pb.SYMBOL_MT5), ("other", 2, pb.SYMBOL_MT5),
                                     ("elsewhere", 3, "EURUSD")):
                (root / name).mkdir()
                (root / name / "project_settings.py").write_text(
                    f"MT5_MAGIC = {magic}\nSYMBOL_MT5 = {sym!r}\n", encoding="utf-8")
            bot = make_bot()
            with mock.patch.object(pb, "PROJECT_DIR", root / "mine"):
                self.assertEqual(bot._other_project_magics(), {2: "other"})


class QuoteBookAndPaperTest(unittest.TestCase):
    """2026-10-27: an MT5 quote leg read its own magic while its tickets were
    under another (the strategy ID edited by hand), read flat, and the
    startup closed the real hedge; and a dry run's paper position showed on
    the dashboard as a venue holding."""

    def setUp(self):
        self._saved = (pb.LIVE_TRADING, pb.MARKET_PAIR, pb.MT5_QUOTE_ADOPT_MAGICS)
        self.logs = []
        p = mock.patch.object(pb, "_log", self.logs.append)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        pb.LIVE_TRADING, pb.MARKET_PAIR, pb.MT5_QUOTE_ADOPT_MAGICS = self._saved

    def _bot(self, foreign):
        bot = make_bot()
        client = types.SimpleNamespace(magic=77012, foreign_positions=lambda sym: dict(foreign))
        bot._mt5_quote_client = lambda: client
        bot._other_project_quote_magics = lambda: {}
        return bot

    def test_an_unseen_quote_book_refuses_a_live_start(self):
        pb.LIVE_TRADING = True
        with self.assertRaises(RuntimeError) as cm:
            self._bot({77016: 0.03})._check_foreign_quote_book()
        self.assertIn("77016", str(cm.exception))
        self.assertIn("MT5_QUOTE_ADOPT_MAGICS", str(cm.exception))

    def test_a_dry_run_only_warns(self):
        pb.LIVE_TRADING = False
        self._bot({77016: 0.03})._check_foreign_quote_book()
        self.assertTrue(any("WARNING" in m and "77016" in m for m in self.logs), self.logs)

    def test_nothing_foreign_or_another_projects_book_passes(self):
        pb.LIVE_TRADING = True
        self._bot({})._check_foreign_quote_book()
        bot = self._bot({77030: 0.5})
        bot._other_project_quote_magics = lambda: {77030: "other_project"}
        bot._check_foreign_quote_book()
        self.assertTrue(any("other_project" in m for m in self.logs), self.logs)

    def test_not_an_mt5_quote_leg_is_not_checked(self):
        pb.LIVE_TRADING = True
        bot = make_bot()
        bot._mt5_quote_client = lambda: None
        bot._check_foreign_quote_book()

    def test_the_paper_position_is_never_reported(self):
        pb.MARKET_PAIR, pb.LIVE_TRADING = True, False
        bot = make_bot()
        bot.paper_pos_units = 63.0
        self.assertEqual(bot._position_units(), 63.0)        # the grid still walks on it
        self.assertEqual(bot._reported_position_units(), 0.0)
        # nor the account's: a paper run is read-only and the account's
        # position is a live sibling's (2026-11-17)
        bot.venue_pos_units = 1.0
        self.assertEqual(bot._reported_position_units(), 0.0)

    def test_a_paper_book_off_the_order_size_warns(self):
        bot = make_bot()
        bot._clip_units = lambda: 10.0
        bot.paper_pos_units = 63.0
        bot._check_paper_book()
        self.assertTrue(any("WARNING" in m and "63" in m for m in self.logs), self.logs)
        self.logs.clear()
        bot.paper_pos_units = 60.0
        bot._check_paper_book()
        self.assertEqual(self.logs, [])


class DailyLimitEnforcementTest(unittest.TestCase):
    """2026-10-19: a LIVE bot never starts without a max daily loss and a
    daily volume cap on each exchange, and the day's loss counts the venue
    fees and the MT5 commission + swap — each booked exactly once."""

    def test_which_limits_are_missing(self):
        self.assertEqual(pb.daily_limits_missing(100, 5e4, 5e4), [])
        self.assertEqual(pb.daily_limits_missing(None, 5e4, 5e4), ["MAX_DAILY_LOSS_USD is off"])
        out = pb.daily_limits_missing(100, 0, None)
        self.assertEqual(len(out), 1)
        self.assertIn("the quote exchange and MT5", out[0])
        self.assertEqual(len(pb.daily_limits_missing(-1, 5e4, "x")), 2)

    def test_a_live_start_is_refused_and_a_dry_run_is_not(self):
        bot = make_bot()
        with mock.patch.object(pb, "LIVE_TRADING", True), \
                mock.patch.object(pb, "MAX_DAILY_LOSS_USD", None):
            with self.assertRaises(RuntimeError) as cm:
                bot._assert_daily_limits()
            self.assertIn("LIVE start refused", str(cm.exception))
        with mock.patch.object(pb, "LIVE_TRADING", False), \
                mock.patch.object(pb, "MAX_DAILY_LOSS_USD", None):
            bot._assert_daily_limits()
        with mock.patch.object(pb, "LIVE_TRADING", True), \
                mock.patch.object(pb, "MAX_DAILY_LOSS_USD", 100), \
                mock.patch.object(pb, "MAX_DAILY_VENUE_VOLUME_USD", 5e4), \
                mock.patch.object(pb, "MAX_DAILY_MT5_VOLUME_USD", 5e4):
            bot._assert_daily_limits()

    def test_a_new_fills_fee_is_booked_once(self):
        bot = make_bot()
        bot._roll_day()
        written = []

        class Rep:
            def record_fill(self, rec):
                if rec["id"] in written:
                    return False
                written.append(rec["id"])
                return True
        bot.reporter = Rep()
        rec = {"id": "t1", "ts": time.time(), "fee_usd": 0.25, "venue": "hyperliquid"}
        bot._record_report_fill(dict(rec))
        bot._record_report_fill(dict(rec))                   # a replay: no second fee
        bot._record_report_fill({"id": "o:rest:1", "order": "o", "ts": time.time(),
                                 "fee_usd": 9.0, "inferred": True})
        bot._record_report_fill({"id": "old", "ts": time.time() - 3 * 86400,
                                 "fee_usd": 5.0})            # another day's fill
        self.assertAlmostEqual(bot.day.fees_venue_usd, 0.25)

    def test_the_bots_own_mt5_costs_are_booked_in_usd(self):
        bot = make_bot()
        bot._roll_day()
        now = time.time()
        rep = types.SimpleNamespace(mt5_usd_rate=1.10, last_new_deals=[
            {"magic": pb.MT5_MAGIC, "ts": now, "costs": -2.0},                 # live rate
            {"magic": pb.MT5_MAGIC, "ts": now, "costs": -1.0, "usd_rate": 1.2},
            {"magic": pb.MT5_MAGIC, "ts": now - 3 * 86400, "costs": -50.0},    # not today
            {"magic": 12345, "ts": now, "costs": -7.0},                        # not ours
            {"magic": pb.MT5_MAGIC, "ts": now, "costs": 4.0, "adjust": "dividend"}])
        bot._book_mt5_costs(rep)
        self.assertAlmostEqual(bot.day.mt5_costs_usd, -2.0 * 1.10 - 1.0 * 1.2)
        self.assertEqual(rep.last_new_deals, [])
        bot._book_mt5_costs(rep)                             # consumed: nothing twice
        self.assertAlmostEqual(bot.day.mt5_costs_usd, -3.4)


class InferredFillThenVenueTradeTest(unittest.TestCase):
    """PAXG_PERP's market-chunks exit, 2026-10-19: a reduce-only taker chunk
    filled in two ws parts. The first booked; the cancel of the remainder
    was refused ("not on this gateway session"), the REST read said fully
    filled, and the unseen part was booked AND reported as a synthetic
    "signal off" fill at the limit price. The second ws part then arrived
    for a retired order and was reported again, with no purpose: 7.833
    units in the report for 5.0 traded."""

    class GatewayRefusal(StubVenue):
        def cancel(self, order_id):
            self.cancelled.append(order_id)
            raise Exception(f"order {order_id} not found: it is not on this gateway "
                            f"session — it was placed before the session came up, "
                            f"or by something else")

        def cancel_final(self, order_id):
            self.cancel(order_id)

    def _bot(self, venue):
        bot = make_bot([])
        bot.venue = venue
        rows = []
        bot.reporter = types.SimpleNamespace(record_fill=lambda r: rows.append(r) or True)
        bot.fill_q = queue.Queue()
        bot.counters["fill_events"] = 0
        bot._hedge = lambda: None
        bot.dump_state = lambda: None
        bot._started_utc = datetime(2000, 1, 1)
        bot.venue_ledger.seed(0.275, 4100.0)       # the long the chunk reduces
        rec = OrderRec(key="risk-flatten", side="sell", purpose="exit", level_index=0,
                       level=-15.38, order_id="o1", price=4130.1, amount=0.275, taker=True)
        bot.orders[rec.key] = rec
        return bot, rec, rows

    @staticmethod
    def _trade(tid, amount, price):
        return types.SimpleNamespace(symbol=None, order_id="o1", trade_id=tid,
                                     amount=amount, price=price, timestamp=None,
                                     side=types.SimpleNamespace(value="sell"),
                                     fee=None, fee_currency=None, realized_pnl=None,
                                     taker_or_maker="taker")

    def _incident(self, venue):
        bot, rec, rows = self._bot(venue)
        bot._process_fill_events(self._trade("t1", 0.073, 4140.0))
        bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
        self.assertAlmostEqual(bot.pos_units, -0.275)          # position took it at once
        self.assertEqual([r["source"] for r in rows], ["ws"])   # ... the report waits
        bot._process_fill_events(self._trade("t2", 0.03, 4139.8))
        bot._process_fill_events(self._trade("t3", 0.172, 4139.8))
        bot._flush_inferred(time.time() + 3600)
        return bot, rows

    def _assert_reported_once(self, bot, rows, ids=("t1", "t2", "t3")):
        self.assertAlmostEqual(bot.pos_units, -0.275)          # never booked twice
        self.assertEqual([r["id"] for r in rows], list(ids))
        self.assertFalse(any(r.get("inferred") for r in rows))
        self.assertEqual({r["purpose"] for r in rows}, {"exit"})   # purpose kept
        self.assertEqual({r["key"] for r in rows}, {"risk-flatten"})
        self.assertAlmostEqual(sum(r["amount"] for r in rows), 0.275)
        self.assertEqual(bot._inferred_wait, {})
        # the ledger is at the trades' prices, not the limit's
        want = (4140.0 - 4100.0) * 0.073 + (4139.8 - 4100.0) * 0.202
        self.assertAlmostEqual(bot.venue_ledger.realized_usd, want, places=6)
        self.assertAlmostEqual(bot.day.realized_venue_usd, want, places=6)
        self.assertAlmostEqual(bot.venue_ledger.inv_units, 0.0)

    def test_a_refused_cancel_then_late_ws_parts_report_each_trade_once(self):
        venue = self.GatewayRefusal(StubExchange(),
                                    order=StubOrder(0.275, status=OrderStatus.FILLED))
        bot, rows = self._incident(venue)
        self._assert_reported_once(bot, rows)

    def test_a_cancel_answered_with_the_final_state_then_late_ws_parts(self):
        venue = StubVenue(StubExchange())
        venue.cancel_final_result = StubOrder(0.275, status=OrderStatus.FILLED)
        bot, rows = self._incident(venue)
        self._assert_reported_once(bot, rows)

    def test_every_venue_trade_gets_its_chart_mark_retired_order_or_not(self):
        """2026-11-09, MGC: the amend found grid-entry-L1 gone, the bot
        booked it by inference and retired the order; the venue's trade came
        a second later. Its report row was written, but the inferred fill's
        mark was dropped and none was made for the trade: no marker on the
        chart. Each trade is marked once, as a ws mark, under its key."""
        venue = StubVenue(StubExchange())
        venue.cancel_final_result = StubOrder(0.275, status=OrderStatus.FILLED)
        bot, rec, rows = self._bot(venue)
        marks = []

        def mark(side, amount, price, key, trade_id, order_id, source, **kw):
            marks.append((trade_id, source, key, amount))
            bot._pending_marks.append({"row": [None, source, trade_id, order_id]})
        bot._mark_fill = mark
        bot._pending_marks = []
        bot._process_fill_events(self._trade("t1", 0.073, 4140.0))     # live order
        bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
        bot._process_fill_events(self._trade("t2", 0.03, 4139.8))      # retired order
        bot._process_fill_events(self._trade("t3", 0.172, 4139.8))
        ws = [m for m in marks if m[1] == "ws"]
        self.assertEqual([m[0] for m in ws], ["t1", "t2", "t3"])
        self.assertEqual({m[2] for m in ws}, {"risk-flatten"})
        self.assertAlmostEqual(sum(m[3] for m in ws), 0.275)
        left = [m["row"] for m in bot._pending_marks]
        self.assertEqual([r[2] for r in left if r[1] == "ws"], ["t1", "t2", "t3"])
        self.assertFalse([r for r in left if r[1] != "ws"])   # the guess's mark gave way

    def test_a_late_part_on_a_parked_order_keeps_its_purpose(self):
        # the cancel took; the slow tick's read books the rest; ws then lands
        venue = StubVenue(StubExchange(), order=StubOrder(0.275, status=OrderStatus.FILLED))
        bot, rec, rows = self._bot(venue)
        bot._process_fill_events(self._trade("t1", 0.073, 4140.0))
        bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
        bot._drain_settling(time.time())
        bot._process_fill_events(self._trade("t2", 0.202, 4139.8))
        bot._flush_inferred(time.time() + 3600)
        self._assert_reported_once(bot, rows, ids=("t1", "t2"))

    def test_a_part_no_venue_trade_ever_covers_is_reported_once_as_inferred(self):
        venue = self.GatewayRefusal(StubExchange(),
                                    order=StubOrder(0.275, status=OrderStatus.FILLED))
        bot, rec, rows = self._bot(venue)
        bot._process_fill_events(self._trade("t1", 0.073, 4140.0))
        bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
        bot._flush_inferred(time.time())                       # inside the wait: nothing
        self.assertEqual(len(rows), 1)
        bot._flush_inferred(time.time() + pb.INFERRED_FILL_WAIT_S + 1)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1].get("inferred"))
        self.assertEqual(rows[1]["source"], "signal off")
        self.assertEqual(rows[1]["purpose"], "exit")
        self.assertAlmostEqual(rows[1]["amount"], 0.202)
        bot._flush_inferred(time.time() + 3600, final=True)    # never twice
        self.assertEqual(len(rows), 2)

    def test_teardown_reports_what_is_still_waiting(self):
        venue = self.GatewayRefusal(StubExchange(),
                                    order=StubOrder(0.275, status=OrderStatus.FILLED))
        bot, rec, rows = self._bot(venue)
        bot._settle(rec.key, cancel_first=True, reason="signal off", defer_read=True)
        bot._flush_inferred(time.time(), final=True)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["amount"], 0.275)


class ReconcileHaltTest(unittest.TestCase):
    """MAX_RECONCILE_FIXES: the reconciler is the safety net, so fixes IN A
    ROW mean the bot's own hedging is wrong (2026-11-01, HL + IC cTrader
    EURUSD: the reconciler and the event hedger traded 0.03 lot back and
    forth). Only fixes that TRADED count, a clean read resets the streak,
    and a re-check waits for the event hedger to go quiet."""

    def _bot(self, drift=3.0, trades=True):
        logs = []
        bot = make_bot(logs)
        bot.hedger = None
        bot.reconcile_fix_streak, bot.hedge_halt = 0, None
        bot._recheck_defer_until = None
        bot._next_check_at = 1e12
        for k in ("reconcile_fixes", "hedges", "reconcile_checks"):
            bot.counters[k] = 0
        bot.drift = drift
        bot._parity_drift_units = lambda settle=True: bot.drift
        bot.hedges_sent = []

        def hedge(source="fill"):
            bot.hedges_sent.append(source)
            if trades:
                bot.counters["hedges"] += 1
            bot.hedge_ok = trades
        bot._hedge = hedge
        bot._rebase_hedger_if_quiet = lambda *a: None
        self._saved = (pb.RECONCILE_TOLERANCE_UNITS, pb.MAX_RECONCILE_FIXES)
        pb.RECONCILE_TOLERANCE_UNITS, pb.MAX_RECONCILE_FIXES = 1.0, 3
        self.addCleanup(lambda: setattr(pb, "RECONCILE_TOLERANCE_UNITS", self._saved[0]))
        self.addCleanup(lambda: setattr(pb, "MAX_RECONCILE_FIXES", self._saved[1]))
        return bot, logs

    def _recheck(self, bot, t):
        bot._recheck_at = t
        bot._reconcile(t)

    def test_three_fixes_in_a_row_halt_and_the_halt_outlasts_hedge_ok(self):
        bot, logs = self._bot()
        for t in (100.0, 200.0):
            self._recheck(bot, t)
        self.assertIsNone(bot.hedge_halt)
        self._recheck(bot, 300.0)
        self.assertIn("3 reconciler fixes in a row", bot.hedge_halt)
        self.assertEqual(len(bot.hedges_sent), 3)              # the last fix stands
        self.assertTrue(any("HEDGE HALTED" in m for m in logs), logs)
        bot.hedge_ok = True                                    # a booked hedge, a clean read
        self.assertFalse(bot.hedge_ok)                         # ...cannot lift it
        self._recheck(bot, 400.0)
        self.assertEqual(len(bot.hedges_sent), 3)              # halted: nothing more sent
        bot.drift = 0.0
        self._recheck(bot, 500.0)                              # even a clean read
        self.assertFalse(bot.hedge_ok)

    def test_a_clean_read_resets_the_streak(self):
        bot, _l = self._bot()
        self._recheck(bot, 100.0)
        self._recheck(bot, 200.0)
        bot.drift = 0.0
        self._recheck(bot, 300.0)
        self.assertEqual(bot.reconcile_fix_streak, 0)
        bot.drift = 3.0
        self._recheck(bot, 400.0)
        self.assertEqual(bot.reconcile_fix_streak, 1)
        self.assertIsNone(bot.hedge_halt)

    def test_a_refused_fix_is_not_counted(self):
        """No money / market closed: the broker's answer, not this bot's
        hedging being wrong; quotes are already down for it."""
        bot, _l = self._bot(trades=False)
        for t in (100.0, 200.0, 300.0, 400.0):
            self._recheck(bot, t)
        self.assertEqual(len(bot.hedges_sent), 4)
        self.assertEqual(bot.reconcile_fix_streak, 0)
        self.assertIsNone(bot.hedge_halt)

    # ── a fill's hedge the broker REJECTED, made good by the reconciler ─────
    REJECT = "RuntimeError: order rejected: retcode=10006 'Request rejected'"

    def _live_pair(self, answers):
        """The REAL event hedger, _hedge and _reconcile over one fake MT5
        book; ``answers`` is what each order_send does, in order: None fills
        it, an exception is raised (a tuple: raised AFTER it filled)."""
        from atjte.engines.arb.hedger import EventHedger
        bot, logs = self._bot()
        for name in ("_hedge", "_parity_drift_units", "_rebase_hedger_if_quiet"):
            delattr(bot, name)                                 # the real ones
        book = {"venue": 0.0, "mt5": 0.0}
        clock = [1000.0]

        def place(side, lots):
            a = answers.pop(0) if answers else None
            if a is not None and not isinstance(a, tuple):
                raise a
            book["mt5"] += lots * 100.0 * (1 if side is pb.OrderSide.BUY else -1)
            if a is not None:
                raise a[0]
            return types.SimpleNamespace(filled=lots, order_id="1", raw={})
        bot._mt5_market = place
        bot._venue_parity_units = lambda settle=True: book["venue"]
        bot._read_mt5_net_units = lambda: book["mt5"]
        bot._arm_mt5_settle = bot._book_hedge = bot._order_event = lambda *a, **k: None
        bot._mt5_settle_until = 0.0
        bot._reconcile_over_volume = lambda side, lots: False
        bot._wake = threading.Event()
        bot._hedge_results = queue.Queue()
        bot.hedge_refusal = bot.pos_fault = None
        bot.contract_size, bot.volume_step, bot.volume_min, bot.volume_max = 100.0, .01, .01, 0.0
        saved = pb.LIVE_TRADING, pb.HEDGE_THRESHOLD_UNITS
        pb.LIVE_TRADING, pb.HEDGE_THRESHOLD_UNITS = True, 1.0

        def restore():
            pb.LIVE_TRADING, pb.HEDGE_THRESHOLD_UNITS = saved
        self.addCleanup(restore)
        bot.hedger = EventHedger(
            place=place, symbol_venue="X", to_units=lambda a: a, contract_size=100.0,
            volume_step=0.01, volume_min=0.01, threshold_units=1.0, live=True,
            on_result=bot._on_event_hedge, on_failure=bot._on_event_hedge_failed,
            on_reject=bot._note_hedge_reject, clock=lambda: clock[0])

        def fill(units):
            """One venue buy, hedged (or not) by the hedger, then the re-check."""
            book["venue"] += units
            bot.hedger._hedge_batch([types.SimpleNamespace(
                amount=units, side=pb.OrderSide.BUY, trade_id="t", timestamp=None, raw={})])
            bot._drain_event_hedges()
            clock[0] += 15.0
            self._recheck(bot, clock[0])
            while not bot.hedger._q.empty():                   # the parity hand-off
                bot.hedger._apply(bot.hedger._q.get_nowait())
            clock[0] += 60.0
        return bot, logs, book, fill

    def test_repairing_a_rejected_hedge_never_halts(self):
        bot, logs, book, fill = self._live_pair([RuntimeError(self.REJECT), None] * 5)
        for i in range(5):
            fill(3.0)
            self.assertEqual(book["venue"] + book["mt5"], 0.0)     # repaired
            self.assertEqual(bot.reconcile_fix_streak, 0, i)
            self.assertTrue(bot.hedge_ok)
        self.assertIsNone(bot.hedge_halt)
        self.assertEqual(bot.counters["reconcile_reject_repairs"], 5)
        self.assertTrue(any("not counted" in m for m in logs), logs)

    def test_a_reject_the_reconciler_also_gets_is_still_one_repair(self):
        rej = RuntimeError(self.REJECT)
        bot, _l, book, fill = self._live_pair([rej, rej, rej, None])
        fill(3.0)                                              # refused, the fix too
        self.assertFalse(bot.hedge_ok)
        for t in (5000.0, 6000.0):                             # refused, then filled
            self._recheck(bot, t)
        self.assertEqual(book["venue"] + book["mt5"], 0.0)
        self.assertEqual(bot.reconcile_fix_streak, 0)
        self.assertTrue(bot.hedge_ok)

    def test_a_timed_out_hedge_still_counts_and_halts(self):
        bot, _l, _b, fill = self._live_pair([TimeoutError("no gateway reply"), None] * 3)
        for _ in range(3):
            fill(3.0)
        self.assertIn("3 reconciler fixes in a row", bot.hedge_halt)
        self.assertEqual(bot._hedge_rejects, ())

    def test_a_reject_then_a_timeout_explains_nothing(self):
        bot, _l, _b, _fill = self._live_pair([])
        bot._note_hedge_reject(pb.OrderSide.SELL, 0.03, RuntimeError(self.REJECT))
        bot._on_event_hedge_failed(TimeoutError("no gateway reply"))
        self.assertIsNone(bot._hedge_reject)

    def test_more_than_was_rejected_or_the_other_way_counts(self):
        sell, buy = pb.OrderSide.SELL, pb.OrderSide.BUY
        bot, _l = self._bot()
        bot.volume_step = 0.01
        for rejected, sent, repairs in (((sell, 0.03), ("sell", 0.03), True),
                                        ((sell, 0.03), ("sell", 0.02), True),
                                        ((sell, 0.03), ("sell", 0.04), False),
                                        ((sell, 0.03), ("buy", 0.03), False),
                                        ((buy, 0.03), None, False)):
            bot._note_hedge_reject(*rejected, RuntimeError(self.REJECT))
            bot._fix_sent = sent
            self.assertIs(bot._fix_repairs_reject(), repairs, (rejected, sent))
        # it is spent once: the same size again is a new, unexplained drift
        bot._note_hedge_reject(sell, 0.03, RuntimeError(self.REJECT))
        bot._fix_sent = ("sell", 0.03)
        self.assertTrue(bot._fix_repairs_reject())
        self.assertFalse(bot._fix_repairs_reject())

    def test_a_clean_read_or_an_accepted_hedge_forgets_the_reject(self):
        bot, _l = self._bot(drift=0.0)
        bot._wake, bot._hedge_results = threading.Event(), queue.Queue()
        bot._note_hedge_reject(pb.OrderSide.SELL, 0.03, RuntimeError(self.REJECT))
        self._recheck(bot, 100.0)
        self.assertIsNone(bot._hedge_reject)
        bot._note_hedge_reject(pb.OrderSide.SELL, 0.03, RuntimeError(self.REJECT))
        bot._on_event_hedge(pb.OrderSide.SELL, 0.06, None, -6.0, 1.0, 1)
        self.assertIsNone(bot._hedge_reject)

    def test_three_rejects_in_an_hour_raise_the_alarm(self):
        bot, _l = self._bot()
        self.assertIsNone(bot._hedge_reject_state(time.time()))
        for n in (1, 2, 3):
            bot._note_hedge_reject(pb.OrderSide.SELL, 0.03, RuntimeError(self.REJECT))
            st = bot._hedge_reject_state(time.time())
            self.assertEqual((st["count"], st["alarm"] is not None), (n, n >= 3))
        self.assertIn("retcode=10006", st["alarm"])
        self.assertIsNone(bot._hedge_reject_state(time.time() + pb.HEDGE_REJECT_WINDOW_S + 1))

    def test_zero_is_off(self):
        bot, _l = self._bot()
        pb.MAX_RECONCILE_FIXES = 0
        for t in (100.0, 200.0, 300.0, 400.0):
            self._recheck(bot, t)
        self.assertIsNone(bot.hedge_halt)

    def test_a_recheck_waits_for_the_event_hedger_then_reads_anyway(self):
        """A parity read while an event hedge is in flight hedges that fill
        a second time (and the next re-check fixes it back): a double hedge,
        and a streak on a healthy bot. Bounded: one more re-check delay."""
        bot, _l = self._bot()
        quiet = [False]
        bot.hedger = types.SimpleNamespace(quiet=lambda now: quiet[0])
        self._recheck(bot, 100.0)
        self.assertEqual(bot.hedges_sent, [])                  # deferred
        self.assertEqual(bot._recheck_at, 101.0)
        quiet[0] = True
        bot._reconcile(101.0)
        self.assertEqual(bot.hedges_sent, ["reconcile"])
        quiet[0] = False                                       # never quiet: bounded
        self._recheck(bot, 200.0)
        bot._reconcile(200.0 + pb.RECONCILE_RECHECK_DELAY_S)
        self.assertEqual(len(bot.hedges_sent), 2)


    def _gateway_bot(self, venue_read, mt5_net, settling=False):
        """The real _parity_drift_units / _reconcile: the gateway answers
        ``venue_read`` (None = no read: a pair settling, skipped unless
        forced), MT5 nets ``mt5_net``; the anchor is set apart from both."""
        bot, logs = self._bot()
        del bot._parity_drift_units                            # the real one
        reads = []

        def read(settle=True):
            reads.append(settle)
            if settling and settle:
                return                                         # skipped: owed
            bot._venue_read_units, bot._venue_read_t = venue_read[0], time.time()
        bot._read_venue_position = read
        bot._read_mt5_net_units = lambda: mt5_net[0]
        bot.reads = reads
        live = pb.LIVE_TRADING
        pb.LIVE_TRADING = True
        self.addCleanup(lambda: setattr(pb, "LIVE_TRADING", live))
        return bot, logs

    def test_the_recheck_measures_the_gateway_never_the_anchor(self):
        """2026-11-23 16:07:11, XAUUSD247: the anchor was a fill behind (+47,
        the exit at 16:07:08 left out of it) while the books were level at
        +46 / -46. The reconciler sold 0.01 lot on that +1 'drift'; two more
        fixes undid it and the third halted the bot."""
        mt5 = [-46.0]
        bot, _l = self._gateway_bot(venue_read=[46.0], mt5_net=mt5)
        bot.venue_pos_units = 47.0                             # the anchor: a fill behind
        self._recheck(bot, 100.0)
        self.assertEqual(bot.hedges_sent, [])
        self.assertEqual(bot.reconcile_fix_streak, 0)
        mt5[0] = -47.0                                         # a REAL gap at the gateways
        bot.venue_pos_units = 46.0                             # (the anchor says level)
        self._recheck(bot, 200.0)
        self.assertEqual(bot.hedges_sent, ["reconcile"])

    def test_no_gateway_read_stops_trading_until_the_reconciler_reads(self):
        """No read is no figure: never the anchor, and nothing trades until
        the reconciler sees both legs again (a stopped bot also lets the
        pair's settle run out, so the read comes)."""
        bot, logs = self._gateway_bot(venue_read=[46.0], mt5_net=[-46.0], settling=True)
        bot.venue_pos_units = 47.0                             # the anchor would say +1
        bot.hedge_ok = True
        self._recheck(bot, 100.0)
        self.assertEqual(bot.hedges_sent, [])
        self.assertFalse(bot.hedge_ok)                         # trading stopped
        self.assertEqual(bot._recheck_at, 101.0)
        self.assertTrue(any("TRADING STOPPED" in m for m in logs), logs)
        bot.hedge_ok = True                                    # a booked hedge...
        self.assertFalse(bot.hedge_ok)                         # ...cannot lift it
        self.assertNotIn(False, bot.reads)                     # never a forced read
        bot._read_venue_position = (lambda settle=True: setattr(bot, "_venue_read_units", 46.0)
                                    or setattr(bot, "_venue_read_t", time.time()))
        bot._reconcile(101.0)                                  # the settle is over: it reads
        self.assertTrue(bot.hedge_ok)                          # level books: trading resumes
        self.assertEqual(bot.hedges_sent, [])
        self.assertIsNone(bot.__dict__.get("parity_unread"))

    def test_a_gateway_error_stops_trading_too(self):
        bot, _l = self._gateway_bot(venue_read=[46.0], mt5_net=[-46.0])

        def down():
            raise ConnectionError("mt5 gateway not answering")
        bot._read_mt5_net_units = down
        bot._recheck_at, bot._next_check_at = None, 0.0        # the periodic check
        bot._reconcile(100.0)
        self.assertFalse(bot.hedge_ok)
        self.assertIn("ConnectionError", bot.parity_unread)
        self.assertEqual(bot._recheck_at, 101.0)
        self.assertEqual(bot.hedges_sent, [])

    def test_a_reconcile_hedge_with_no_gateway_read_sends_nothing(self):
        bot, logs, sent = self._fix_bot(volume_today=0.0, cap=50_000.0)
        bot._read_venue_position = lambda settle=True: None    # the gateway gave nothing
        bot._venue_read_units = None
        bot._hedge(source="reconcile")                         # the anchor (0) would buy 0.03
        self.assertEqual(sent, [])
        self.assertFalse(bot.hedge_ok)                         # and trading stops
        self.assertTrue(any("TRADING STOPPED" in m for m in logs), logs)

    def _fix_bot(self, volume_today, cap):
        """The real _hedge: MT5 short 0.03 lot (3 units), the venue flat, so
        the fix BUYS 0.03 lot = 3 units x 4000 = ~12,000 USD."""
        logs = []
        bot = make_bot(logs)
        bot.hedger = None
        bot.contract_size = 100.0
        bot.volume_step = bot.volume_min = 0.01
        bot.xau_bid, bot.xau_ask = 3999.0, 4000.0
        book = [types.SimpleNamespace(raw={"magic": pb.MT5_MAGIC}, size=0.03,
                                      side=pb.PositionSide.SHORT, entry_price=4000.0)]
        sent = []

        def place_order(sym, side, lots, kind, **k):
            sent.append((side, lots))
            book.clear()
            return types.SimpleNamespace(order_id=9, raw={"price": 4000.0})
        bot.mt5 = types.SimpleNamespace(get_positions=lambda sym: list(book),
                                        place_order=place_order)
        gateway_reads(bot)
        bot._settle_mt5_book = lambda now: setattr(bot, "_mt5_settle_until", 0.0)
        bot.venue_pos_units = 0.0
        bot.counters.setdefault("hedges", 0)
        bot._roll_day()                         # today's book, so the volume stays
        bot.day.mt5_volume_usd = volume_today
        saved = (pb.MAX_DAILY_MT5_VOLUME_USD, pb.LIVE_TRADING)
        pb.MAX_DAILY_MT5_VOLUME_USD, pb.LIVE_TRADING = cap, True
        self.addCleanup(lambda: (setattr(pb, "MAX_DAILY_MT5_VOLUME_USD", saved[0]),
                                 setattr(pb, "LIVE_TRADING", saved[1])))
        return bot, logs, sent

    def test_a_fix_past_the_days_hedge_volume_is_not_sent_and_halts(self):
        bot, logs, sent = self._fix_bot(volume_today=45_000.0, cap=50_000.0)
        bot._hedge(source="reconcile")
        self.assertEqual(sent, [])
        self.assertIn("MAX_DAILY_MT5_VOLUME_USD", bot.hedge_halt)
        self.assertFalse(bot.hedge_ok)
        self.assertTrue(any("HEDGE HALTED" in m and "NOT sent" in m for m in logs), logs)

    def test_a_fix_within_the_days_hedge_volume_goes_out(self):
        bot, _l, sent = self._fix_bot(volume_today=30_000.0, cap=50_000.0)
        bot._hedge(source="reconcile")
        self.assertEqual(sent, [(pb.OrderSide.BUY, 0.03)])
        self.assertIsNone(bot.hedge_halt)
        self.assertAlmostEqual(bot.day.mt5_volume_usd, 42_000.0)

    def test_the_hedge_volume_cap_never_blocks_a_non_reconcile_hedge(self):
        """Startup / parity hedges (and the event hedger, which does not go
        through here) still hedge past the cap: close-only must unwind."""
        bot, _l, sent = self._fix_bot(volume_today=45_000.0, cap=50_000.0)
        bot._hedge(source="startup")
        self.assertEqual(sent, [(pb.OrderSide.BUY, 0.03)])
        self.assertIsNone(bot.hedge_halt)


class QueuedFillRaceTest(unittest.TestCase):
    """2026-11-09, XYZ-JP225 (a member's report): the event hedger sent the
    MT5 order at 16:30:03 and the fill was BOOKED at 16:30:09 — it sat in the
    queue behind a busy loop. A position read accepted in between already held
    it, and the 2 s window timed from the booking let _book add it again."""

    def _bot(self):
        bot = make_bot([])
        bot.venue.amount_min = 0.0001
        bot.venue_pos_units = bot.pos_units = -0.0515
        state = {"read": -0.103}
        bot.venue.read_position = lambda: setattr(bot.venue, "position_units", state["read"])
        return bot, state

    def _book_queued(self, bot, arrived, booked_at, units=0.0515):
        rec = resting(key="sell-short-entry", side="sell", purpose="entry", amount=units)
        rec.ws_cum = units
        tr = types.SimpleNamespace(price=60530.0, rx_t=arrived)
        with mock.patch.object(pb.time, "time", lambda: booked_at):
            bot._book(rec, "ws", trade=tr)

    def test_a_fill_queued_past_an_accepted_read_is_not_counted_twice(self):
        bot, state = self._bot()
        with mock.patch.object(pb.time, "time", lambda: 1003.5):
            bot._read_venue_position()                  # holds the fill already
        self.assertAlmostEqual(bot.venue_pos_units, -0.103)
        self._book_queued(bot, arrived=1003.0, booked_at=1009.0)
        self.assertAlmostEqual(bot.pos_units, -0.103, places=8)
        self.assertAlmostEqual(bot.venue_pos_units, -0.103, places=8,
                               msg="the anchor took the queued fill twice")
        self.assertTrue(bot._anchor_uncertain)

    def test_a_fill_arriving_well_after_the_read_still_moves_the_anchor(self):
        bot, state = self._bot()
        state["read"] = -0.0515
        with mock.patch.object(pb.time, "time", lambda: 1000.0):
            bot._read_venue_position()
        self._book_queued(bot, arrived=1000.0 + pb.POSITION_READ_SETTLE_S + 1,
                          booked_at=1000.0 + pb.POSITION_READ_SETTLE_S + 1.2)
        self.assertAlmostEqual(bot.venue_pos_units, -0.103, places=8)
        self.assertFalse(bot._anchor_uncertain)


class DerivedRestFilledTest(unittest.TestCase):
    """2026-11-09, XYZ-JP225: Hyperliquid's order reads carry no filled
    amount (ccxt: origSz - sz), and Hyperliquid lowers sz with no trade when a
    reduce-only exit is bigger than the position. Every phantom the bot booked
    was the order's size less the position (0.1283 - 0.1030 = 0.0253), the
    venue's position never moved, and the reconciler sold MT5 on it."""

    def _parked(self, filled, trade_units=0.0, trade_error=None, amount=0.1283):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(),
                              order=StubOrder(filled, status=OrderStatus.CANCELED))
        bot.venue.rest_filled_trade_backed = False
        bot.venue.trade_units, bot.venue.trade_error = trade_units, trade_error
        bot._defer_inferred = lambda *a, **k: None
        rec = resting(key="buy-short-exit", side="buy", purpose="exit", amount=amount)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        return bot, rec

    def test_a_resized_reduce_only_order_books_no_fill(self):
        bot, rec = self._parked(filled=0.0253, trade_units=0.0)
        bot._drain_settling(time.time())
        self.assertAlmostEqual(bot.pos_units, 0.0)
        self.assertAlmostEqual(rec.booked, 0.0)
        self.assertEqual(bot.counters.get("rest_fill_unconfirmed"), 1)
        self.assertIn("o1", bot._retired)

    def test_only_the_traded_part_of_a_resized_order_is_booked(self):
        """16:30:24: 0.00024 really traded and 0.0253 was the resize."""
        bot, rec = self._parked(filled=0.02554, trade_units=0.00024)
        bot._drain_settling(time.time())
        self.assertAlmostEqual(bot.pos_units, 0.00024, places=8)

    def test_a_failed_trade_read_books_nothing_and_a_late_trade_is_booked(self):
        bot, rec = self._parked(filled=0.0253, trade_error=Exception("timeout"))
        bot._drain_settling(time.time())
        self.assertAlmostEqual(bot.pos_units, 0.0)
        self.assertIn("o1", bot._retired)               # settled, nothing booked
        bot.fill_q = queue.Queue()
        bot.counters["fill_events"] = 0
        bot._report_fill = lambda *a, **k: None
        bot._hedge = lambda: None
        bot.dump_state = lambda: None
        tr = types.SimpleNamespace(symbol=None, order_id="o1", trade_id="t1", amount=0.01,
                                   price=60500.0, timestamp=None,
                                   side=types.SimpleNamespace(value="buy"))
        bot._process_fill_events(tr)
        self.assertAlmostEqual(bot.pos_units, 0.01, places=8,
                               msg="a real trade on a retired order never moved the position")

    def test_a_venue_with_counted_fills_is_not_second_guessed(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange(),
                              order=StubOrder(0.4, status=OrderStatus.CANCELED))
        rec = resting(side="sell", purpose="entry", amount=1.0)
        bot.orders[rec.key] = rec
        bot._settle(rec.key, cancel_first=True, reason="requote", defer_read=True)
        bot._drain_settling(time.time())
        self.assertAlmostEqual(bot.pos_units, -0.4)
        self.assertEqual(bot.venue.trade_reads, 0)

    def test_a_resting_resized_order_is_checked_once_not_every_poll(self):
        bot = make_bot([])
        bot.venue = StubVenue(StubExchange())
        bot.venue.rest_filled_trade_backed = False
        rec = resting(key="buy-short-exit", side="buy", purpose="exit", amount=0.07746)
        o = StubOrder(0.04923, status=OrderStatus.OPEN)
        for _ in range(3):
            rec.rest_cum = max(rec.rest_cum, bot._rest_filled_units(rec, o, "poll"))
            bot._book(rec, "poll")
        self.assertEqual(bot.venue.trade_reads, 1)
        self.assertAlmostEqual(bot.pos_units, 0.0)


class PositionDisagreementGuardsTest(unittest.TestCase):
    """What the bot does while a venue read disagrees with its fills."""

    def setUp(self):
        self._live = pb.LIVE_TRADING
        pb.LIVE_TRADING = True

    def tearDown(self):
        pb.LIVE_TRADING = self._live

    def test_no_parity_hedge_while_the_read_is_held_back(self):
        """16:30:26: the reconciler sold 3 lots of MT5 on an anchor holding
        phantom fills, 14 s before the fault froze parity."""
        bot = make_bot([])
        bot.venue_pos_units, bot._fills_since_read = 2.0, 5.0
        bot.venue.read_position = lambda: setattr(bot.venue, "position_units", -3.0)
        mt5_reads = []
        bot._read_mt5_net_units = lambda: mt5_reads.append(1) or 0.0
        bot._hedge(source="reconcile")
        self.assertIsNotNone(bot._pos_suspect_since)
        self.assertEqual(mt5_reads, [], "a parity hedge went on toward MT5")
        self.assertAlmostEqual(bot.venue_pos_units, 2.0)

    def test_a_parity_mode_fill_still_hedges_while_the_venue_lags(self):
        """HEDGE_MODE 'parity' hedges each fill from _hedge('fill'); the read
        right after a fill normally lags it, and that must not hold the hedge."""
        bot = make_bot([])
        bot.venue_pos_units, bot._fills_since_read = 2.0, 5.0
        bot.venue.read_position = lambda: setattr(bot.venue, "position_units", -3.0)
        mt5_reads = []
        bot._read_mt5_net_units = lambda: mt5_reads.append(1) or -2.0
        bot._hand_off_to_hedger = lambda *a, **k: None
        bot._hedge(source="fill")
        self.assertEqual(mt5_reads, [1], "the fill's own parity hedge was held")

    def _exit(self, bot, side, amount):
        return bot._clamp_exit_to_venue("k", {"side": side, "amount": amount,
                                              "purpose": "exit", "price": 1.0})

    def _read_bot(self, read, read_t=1000.0, last_fill_t=900.0):
        bot = make_bot([])
        bot._venue_read_units, bot._venue_read_t = read, read_t
        bot._last_fill_t = last_fill_t
        return bot

    def test_an_exit_is_never_bigger_than_the_venue_position(self):
        t = self._exit(self._read_bot(+0.103), "sell", 0.1283)
        self.assertAlmostEqual(t["amount"], 0.103)

    def test_an_exit_the_venue_read_contradicts_is_not_sent(self):
        """17:06: tracked +0.021 long, the account -0.02823 short — a
        sell-long-exit every second, every one refused."""
        self.assertIsNone(self._exit(self._read_bot(-0.02823), "sell", 0.021))
        self.assertIsNotNone(self._exit(self._read_bot(-0.02823), "buy", 0.02823))

    def test_a_read_older_than_the_last_fill_does_not_judge_an_exit(self):
        bot = self._read_bot(0.0, read_t=1000.0, last_fill_t=1001.0)
        self.assertEqual(self._exit(bot, "sell", 0.0515)["amount"], 0.0515)

    def test_a_fault_reports_the_venue_position_not_the_anchor(self):
        bot = self._read_bot(-0.02823)
        bot.venue_pos_units = 0.021
        bot.pos_fault = {"read": -0.02823, "expected": 0.021}
        self.assertAlmostEqual(bot._reported_position_units(), -0.02823)
        bot.pos_fault = None
        self.assertAlmostEqual(bot._reported_position_units(), 0.021)


class LedgerReseedTest(unittest.TestCase):
    """GC Feb-27, 2026-11-18: a crash lost a 1-lot hedge from the saved
    ledger; the restart's check allowed a gap up to the venue's minimum
    order (one 100 oz contract), kept the phantom lot, and its mark drove
    the daily loss limit for the rest of the day."""

    def _gc_bot(self, logs):
        bot = make_bot(logs)
        bot.venue.amount_step = bot.venue.amount_min = 100.0   # one GC contract
        bot.contract_size, bot.volume_step = 100.0, 0.01        # XAUUSD: 100 oz a lot
        bot.xau_mid = 3730.0
        bot.venue_pos_units = 100.0
        bot.venue_ledger.seed(100.0, 3770.0)
        return bot

    def test_a_ledger_one_contract_off_the_mt5_book_is_reseeded(self):
        logs = []
        bot = self._gc_bot(logs)
        bot.mt5_ledger.seed(0.0, None)                  # the lost sell: ledger flat
        bot._read_mt5_book = lambda: (-100.0, 3732.49)  # MT5 holds the hedge
        bot._seed_ledgers()
        self.assertAlmostEqual(bot.mt5_ledger.inv_units, -100.0)
        self.assertTrue(any("re-seeded" in m for m in logs), logs)

    def test_a_ledger_on_the_book_is_kept(self):
        logs = []
        bot = self._gc_bot(logs)
        bot.mt5_ledger.seed(-100.0, 3740.0)
        bot._read_mt5_book = lambda: (-100.0, 3732.49)
        bot._seed_ledgers()
        self.assertAlmostEqual(bot.mt5_ledger.avg_cost, 3740.0)   # its basis kept
        self.assertFalse(any("re-seeded" in m for m in logs), logs)

    def test_a_venue_ledger_one_contract_off_is_reseeded(self):
        bot = self._gc_bot([])
        bot.venue_ledger.seed(200.0, 3770.0)
        bot.mt5_ledger.seed(-100.0, 3740.0)
        bot._read_mt5_book = lambda: (-100.0, 3732.49)
        bot._seed_ledgers()
        self.assertAlmostEqual(bot.venue_ledger.inv_units, 100.0)

    def test_a_booked_hedge_is_saved_by_the_next_housekeeping_pass(self):
        bot = make_bot([])
        bot.contract_size = 100.0
        saved = []
        bot._persist_position = lambda: saved.append(bot.mt5_ledger.inv_units)
        bot._book_hedge(pb.OrderSide.SELL, 1.0,
                        types.SimpleNamespace(raw={"price": 3732.49}, order_id="m1"))
        self.assertEqual(saved, [], "written from the hedger's thread")
        self.assertTrue(bot._hedge_book_dirty)
        bot._check_mt5_health = lambda now: (_ for _ in ()).throw(StopIteration())
        try:
            bot.tick(0.0)
        except Exception:
            pass        # only the first phase of the pass matters here
        self.assertEqual(saved, [-100.0])
        self.assertFalse(bot._hedge_book_dirty)


class DeriskPartialTest(unittest.TestCase):
    """DERISK_PARTIAL (2026-11-19, GC): close one order, re-read the margin
    DERISK_CONFIRM_S after its fill, stop the forced exit once it recovers -
    and stay close-only until restart, so nothing re-opens."""

    def setUp(self):
        self._orig = (pb.DERISK_PARTIAL, pb.DERISK_MT5_MARGIN_LEVEL, pb._log)
        self._wiring = DeriskWiringTest()
        self._wiring.setUp()
        pb.DERISK_PARTIAL = True
        pb.DERISK_MT5_MARGIN_LEVEL = 200.0
        self.logs = []
        pb._log = lambda m, _a=self.logs: _a.append(m)

    def tearDown(self):
        self._wiring.tearDown()
        pb.DERISK_PARTIAL, pb.DERISK_MT5_MARGIN_LEVEL, pb._log = self._orig

    def _breached(self, pos=2.0):
        bot = DeriskWiringTest._armed(pos)
        pb._log = lambda m, _a=self.logs: _a.append(m)   # make_bot sets its own
        bot._bal_t = 1000.0
        bot.mt5_margin_level = 150.0
        bot._update_derisk()                 # armed on one read (DERISK_CONFIRM_S 0) ...
        self.assertTrue(bot.derisk_active)
        pb.DERISK_CONFIRM_S = 5.0            # ... the re-read after a fill waits 5 s
        return bot

    def _fill_one(self, bot, t):
        bot.venue_pos_units = round(bot.venue_pos_units - 1.0, 8)
        bot.derisk_done_units += 1.0
        bot._derisk_fill_t = t

    def test_it_holds_the_next_order_until_a_read_after_the_fill(self):
        bot = self._breached()
        (o,) = bot._flatten_orders()                     # the first order goes
        self.assertEqual((o.side, o.size), ("sell", 1.0))
        now = time.time()
        self._fill_one(bot, now)
        bot._bal_dirty = False
        self.assertEqual(bot._flatten_orders(), [])      # held: no read since
        self.assertFalse(bot._bal_dirty)                 # not before DERISK_CONFIRM_S
        bot._derisk_fill_t = now - 10.0
        self.assertEqual(bot._flatten_orders(), [])
        self.assertTrue(bot._bal_dirty)                  # ... then it asks for the read
        bot._bal_t = now                                 # the read came; still breached
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        (o,) = bot._flatten_orders()                     # so the next order goes
        self.assertEqual(o.size, 1.0)

    def test_recovered_after_a_fill_it_stops_and_stays_close_only(self):
        bot = self._breached()
        self._fill_one(bot, 1001.0)
        bot.mt5_margin_level = 900.0
        bot._bal_t = 1003.0                              # too soon after the fill
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        bot._bal_t = 1006.5
        bot._update_derisk()
        self.assertFalse(bot.derisk_active)              # the forced exit stopped
        self.assertEqual(bot.derisk_released, ["Hedge margin level 150% < 200%"])
        self.assertAlmostEqual(bot.venue_pos_units, 1.0)  # the rest stays on
        self.assertTrue(any("(partial)" in m for m in self.logs))
        bot._update_gate_reasons()
        self.assertTrue(any("close-only until restart" in r for r in bot.close_only_reasons))
        bot._target_orders = _orders
        purposes = {d.purpose for d in bot._desired_orders()}
        self.assertNotIn("entry", purposes)              # no entry re-opens it
        bot._update_derisk()                             # recovered: nothing re-arms
        self.assertFalse(bot.derisk_active)
        bot.mt5_margin_level = 150.0                     # a new breach arms it again,
        bot._update_derisk()                             # after the usual second read
        self.assertFalse(bot.derisk_active)
        bot._bal_t = 1012.0
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)

    def test_no_release_before_anything_was_closed(self):
        bot = self._breached()
        bot.mt5_margin_level = 900.0
        bot._bal_t = 1010.0
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)               # one order must go first

    def test_off_it_closes_everything_as_before(self):
        pb.DERISK_PARTIAL = False
        bot = self._breached()
        self._fill_one(bot, 1001.0)
        bot.mt5_margin_level = 900.0
        bot._bal_t = 1010.0
        bot._update_derisk()
        self.assertTrue(bot.derisk_active)
        (o,) = bot._flatten_orders()
        self.assertEqual(o.size, 1.0)


class SpreadSampleFilterTest(unittest.TestCase):
    """SPREAD_SAMPLE_* / SPREAD_SPIKE_*: what the RECORDED 1 s spread leaves
    out (2026-11-22, GCG7 vs XAUUSD: the CME close froze XAUUSD while GC
    printed a closing mid — +14 spikes in the bands and the chart)."""

    def _bot(self, now):
        bot = pb.CrossExchangeEngine.__new__(pb.CrossExchangeEngine)
        bot._spike = pb.SpikeFilter(3.0, 60, 30.0)
        bot._spike.seed([28.9] * 60)
        bot.sample_reject, bot._reject_run, bot.samples_dropped = None, None, 0
        bot.feed = types.SimpleNamespace(ticker_age_s=0.2)
        bot._mt5_change_t = now - 0.5
        bot._session_reopen_t = None
        bot._samples = deque(maxlen=100)
        bot._sample_t, bot._samples_persist_t = 0.0, now
        bot._persist_samples = lambda: None
        return bot

    def _sample(self, bot, now, spread):
        bot.spread_now = spread
        bot._judge_sample(now)
        bot._sample_spread(now)

    def _patched(self):
        return mock.patch.multiple(pb, SPREAD_FILTER_ON=True, SPREAD_SAMPLE_LEG_FRESH_S=10.0,
                                   SPREAD_SAMPLE_REOPEN_S=60.0, SPREAD_SPIKE_MAX=3.0,
                                   _log=lambda *_a: None)

    def test_a_spike_is_not_sampled_and_normal_spreads_are(self):
        now = 1_000_000.0
        bot = self._bot(now)
        with self._patched():
            self._sample(bot, now, 28.95)
            self._sample(bot, now + 1, 43.87)
            self._sample(bot, now + 2, 29.0)
        self.assertEqual([v for _, v in bot._samples], [28.95, 29.0])
        self.assertEqual(bot.samples_dropped, 1)
        self.assertIsNone(bot.sample_reject)

    def test_a_frozen_mt5_leg_is_not_sampled(self):
        now = 1_000_000.0
        bot = self._bot(now)
        bot._mt5_change_t = now - 30.0                  # the close: XAUUSD stopped
        with self._patched():
            self._sample(bot, now, 29.5)
        self.assertEqual(len(bot._samples), 0)
        self.assertTrue(bot.sample_reject.startswith("stale leg"))

    def test_nothing_is_sampled_just_after_the_reopen(self):
        now = 1_000_000.0
        bot = self._bot(now)
        bot._session_reopen_t = now - 5.0
        with self._patched():
            self._sample(bot, now, 28.9)
        self.assertEqual(bot.sample_reject, "session reopen")
        self.assertEqual(len(bot._samples), 0)

    def test_off_samples_everything(self):
        now = 1_000_000.0
        bot = self._bot(now)
        bot._mt5_change_t = now - 30.0
        with mock.patch.object(pb, "SPREAD_FILTER_ON", False):
            self._sample(bot, now, 43.87)
        self.assertEqual([v for _, v in bot._samples], [43.87])


class NoHedgeTest(unittest.TestCase):
    """HEDGE_ENABLED = False (2026-12-02): pure market making - the MT5 leg
    prices the quotes and is never traded."""

    class _Mt5:
        """Any MT5 call is a test failure (prices are read from the cache)."""

        def __getattr__(self, name):
            raise AssertionError(f"MT5 touched: {name}")

    def _bot(self, logs=None):
        bot = make_bot(logs)
        bot.mt5 = self._Mt5()
        return bot

    def test_on_by_default(self):
        self.assertIs(pb.HEDGE_ENABLED, True)

    def test_no_hedge_is_ever_sent(self):
        bot = self._bot()
        bot.pos_units = bot.venue_pos_units = 5000.0
        bot._hedge_dirty = True
        with mock.patch.object(pb, "HEDGE_ENABLED", False):
            for source in ("fill", "startup", "reconcile"):
                bot._hedge(source=source)
            self.assertFalse(bot._hedge_dirty)
            with self.assertRaises(RuntimeError):     # the last line
                bot._mt5_market(pb.OrderSide.SELL, 0.05)

    def test_no_parity_reconcile_or_alarm(self):
        bot = self._bot()
        bot._recheck_at = 0.0
        bot.venue_pos_units = 5000.0
        bot.unhedged_since, bot.unhedged_alarm = 0.0, None
        live, pb.LIVE_TRADING = pb.LIVE_TRADING, True
        try:
            with mock.patch.object(pb, "HEDGE_ENABLED", False):
                bot._recheck_at = None
                bot._parity_watch(1e9)
                bot._recheck_at = 0.0
                bot._reconcile(1e9)
                bot._unhedged_watch(1e9)
                bot._retire_unhedgeable_entries()
        finally:
            pb.LIVE_TRADING = live
        self.assertIsNone(bot.unhedged_alarm)

    def test_an_unfit_terminal_does_not_hold_the_quotes(self):
        bot = self._bot()
        bot.mt5_ok = False
        t = {"purpose": "entry", "side": "buy", "amount": 1.0, "key": "boll-entry"}
        self.assertIn("MT5 cannot hedge", bot._preplace_block(t))
        self.assertTrue(bot._quotes_blocked(1e9))
        with mock.patch.object(pb, "HEDGE_ENABLED", False):
            self.assertIsNone(bot._preplace_block(t))
            self.assertFalse(bot._quotes_blocked(1e9))


class DustAmountTest(unittest.TestCase):
    """2026-12-02 USDC/EUR: a spot sell sized to a dust free balance (9e-7
    USDC) made CCXT RAISE in amount_to_precision - the quote pass threw and
    the bot backed off 30 s. Below one step is 0.0 (not placed)."""

    def test_below_one_step_is_zero_not_an_error(self):
        import ccxt
        from atjte.engines.arb.venue import Venue

        class _Ex:
            def amount_to_precision(self, symbol, amount):
                if amount < 1e-6:
                    raise ccxt.InvalidOrder("okx amount of USDC/EUR must be greater than "
                                            "minimum amount precision of 0.000001")
                return f"{int(amount * 1e6) / 1e6:.6f}"

            def __getattr__(self, name):
                raise AttributeError(name)

        v = Venue.__new__(Venue)
        v.client = types.SimpleNamespace(exchange=_Ex())
        v.symbol, v.contract_size = "USDC/EUR", 1.0
        self.assertEqual(v.amount_to_precision(9.306e-07), 0.0)
        self.assertAlmostEqual(v.amount_to_precision(1234.5678909), 1234.567890)

    def test_other_errors_still_raise(self):
        from atjte.engines.arb.venue import Venue

        class _Ex:
            def amount_to_precision(self, symbol, amount):
                raise RuntimeError("market USDC/EUR not loaded")

        v = Venue.__new__(Venue)
        v.client = types.SimpleNamespace(exchange=_Ex())
        v.symbol, v.contract_size = "USDC/EUR", 1.0
        with self.assertRaises(RuntimeError):
            v.amount_to_precision(5.0)


class MinOrderUnitsTest(unittest.TestCase):
    """MIN_ORDER_UNITS (2026-12-02): no order below it, except an exit that
    closes the whole position and the de-risk exit."""

    def test_entries_below_it_are_not_sent(self):
        bot = make_bot([])
        bot._position_units = lambda: 0.0
        with mock.patch.object(pb, "MIN_ORDER_UNITS", 100):
            self.assertTrue(bot._below_min_order("entry", 99.0))
            self.assertFalse(bot._below_min_order("entry", 100.0))
        self.assertFalse(bot._below_min_order("entry", 5.0))      # None = off

    def test_an_exit_closing_the_position_still_goes(self):
        bot = make_bot([])
        bot._position_units = lambda: 60.0
        with mock.patch.object(pb, "MIN_ORDER_UNITS", 100):
            self.assertFalse(bot._below_min_order("exit", 60.0))   # the whole residue
            bot._position_units = lambda: 500.0
            self.assertTrue(bot._below_min_order("exit", 60.0))    # a slice of it
            bot.derisk_active = True
            self.assertFalse(bot._below_min_order("exit", 60.0))   # getting out


class MaxDrawdownTest(unittest.TestCase):
    """MAX_DAILY_DRAWDOWN_USD (2026-12-02): close-only for the rest of the day
    once today's PnL falls that far below the day's high."""

    def test_from_the_days_high(self):
        day = pb.DayBook(date="2026-12-02")
        self.assertIsNone(pb.drawdown_reason(day, 300.0, 500.0))
        self.assertIsNone(pb.drawdown_reason(day, 900.0, 500.0))    # a new high
        self.assertEqual(day.pnl_peak_usd, 900.0)
        self.assertIsNone(pb.drawdown_reason(day, 401.0, 500.0))    # 499 below it
        r = pb.drawdown_reason(day, 400.0, 500.0)                   # 500 below it
        self.assertIn("max drawdown hit", r)
        self.assertIsNotNone(pb.drawdown_reason(day, 950.0, 500.0))  # sticky for the day
        day.roll("2026-12-03")
        self.assertIsNone(pb.drawdown_reason(day, 0.0, 500.0))
        self.assertEqual(day.pnl_peak_usd, 0.0)

    def test_the_start_of_the_day_counts_as_a_high(self):
        day = pb.DayBook(date="2026-12-02")
        self.assertIsNotNone(pb.drawdown_reason(day, -500.0, 500.0))

    def test_off_still_tracks_the_high_and_survives_a_restart(self):
        day = pb.DayBook(date="2026-12-02")
        self.assertIsNone(pb.drawdown_reason(day, 120.0, None))
        back = pb.DayBook.from_dict(day.to_dict())
        self.assertEqual(back.pnl_peak_usd, 120.0)
        day.drawdown_latched = True
        self.assertTrue(pb.DayBook.from_dict(day.to_dict()).drawdown_latched)


if __name__ == "__main__":
    unittest.main(verbosity=2)
