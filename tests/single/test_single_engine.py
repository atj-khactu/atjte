"""The SINGLE-EXCHANGE engine (atjte.engines.single): its pure decisions
(logic.clamp / diff / DayBook), and the bot's loop against a fake venue and
feed — websocket or sleep, the caps, close-only after the daily loss, the
re-price path, fills booked once, a clean book at exit, DRY RUN sends
nothing. Binds a fixture project at import, so it runs in its own
interpreter (``run_all.py single``).

    .venv\\Scripts\\python.exe atjte\\tests\\single\\test_single_engine.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
import json
import unittest
from unittest import mock
from dataclasses import replace as _replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from atjte import settings_io, templates

# ── the fixture project, bound BEFORE the engine is imported ────────────────
_TMP = Path(tempfile.mkdtemp(prefix="single_engine_"))
_PROJ = _TMP / "proj"
_SDIR = _PROJ / "strategies" / "maker"
_SDIR.mkdir(parents=True)
shutil.copyfile(templates.project_settings_template("single"), _PROJ / "project_settings.py")
settings_io.write_settings(_PROJ / "project_settings.py", {
    "EXCHANGE_ID": "'hyperliquid'", "SYMBOL_VENUE": "'BTC/USDC:USDC'", "UNIT_LABEL": "'BTC'"})
(_SDIR / "strategy_settings.py").write_text(
    "LIVE_TRADING = False\nMAX_POSITION_UNITS = 1.0\nMAX_DAILY_LOSS_USD = 100.0\n"
    "ORDER_OPS_PER_S = 100.0\n", encoding="utf-8")
sys.path.insert(0, str(_SDIR))
sys.modules.pop("strategy_settings", None)

import atjte.engines.single.single_engine as se  # noqa: E402
from atjte.clients.base import OrderSide  # noqa: E402
from atjte.engines.single.logic import (DayBook, Live, Quote, clamp, diff,  # noqa: E402
                                        limit_reasons, marketable)


class LogicTests(unittest.TestCase):
    def test_clamp_counts_every_resting_order(self):
        qs = [Quote("b1", "buy", 99, 0.6), Quote("b2", "buy", 98, 0.6),
              Quote("s1", "sell", 101, 0.6)]
        out, notes = clamp(qs, 0.0, max_long=1.0, max_short=0.5)
        self.assertEqual([(q.key, q.size) for q in out], [("b1", 0.6), ("b2", 0.4),
                                                          ("s1", 0.5)])
        self.assertTrue(notes)

    def test_clamp_close_only(self):
        qs = [Quote("b", "buy", 99, 1.0), Quote("s", "sell", 101, 1.0, "exit")]
        out, _ = clamp(qs, 0.3, max_long=None, max_short=None, close_only=True)
        self.assertEqual([(q.key, q.size) for q in out], [("s", 0.3)])
        out, _ = clamp(qs, 0.0, max_long=None, max_short=None, close_only=True)
        self.assertEqual(out, [])

    def test_clamp_drops_below_minimum(self):
        out, _ = clamp([Quote("b", "buy", 99, 1.0)], 0.995, max_long=1.0, max_short=None,
                       min_size=0.01)
        self.assertEqual(out, [])

    def test_diff(self):
        live = {"b": Live("b", "buy", 99.0, 1.0, "1"), "s": Live("s", "sell", 101.0, 1.0, "2"),
                "x": Live("x", "buy", 90.0, 1.0, "3")}
        want = [Quote("b", "buy", 99.0, 1.0), Quote("s", "sell", 101.5, 1.0),
                Quote("n", "sell", 105.0, 1.0)]
        place, amend, cancel = diff(want, live)
        self.assertEqual([q.key for q in place], ["n"])
        self.assertEqual([(lv.key, q.price) for lv, q in amend], [("s", 101.5)])
        self.assertEqual([lv.key for lv in cancel], ["x"])
        _p, amend, _c = diff(want, live, price_tol=1.0)
        self.assertEqual(amend, [])

    def test_diff_bps_threshold(self):
        live = {"b": Live("b", "buy", 48_000.0, 0.001, "1")}
        moved = lambda px: diff([Quote("b", "buy", px, 0.001)], live, price_tol_bps=0.5)[1]
        self.assertEqual(moved(48_002.0), [])                   # 0.42 bps: rests
        self.assertEqual(len(moved(48_003.0)), 1)               # 0.63 bps: amended
        # both set: the larger applies
        _p, amend, _c = diff([Quote("b", "buy", 48_003.0, 0.001)], live,
                             price_tol=5.0, price_tol_bps=0.5)
        self.assertEqual(amend, [])

    def test_marketable(self):
        self.assertTrue(marketable(Quote("b", "buy", 101.0, 1), 99.0, 101.0))
        self.assertFalse(marketable(Quote("b", "buy", 100.9, 1), 99.0, 101.0))
        self.assertTrue(marketable(Quote("s", "sell", 99.0, 1), 99.0, 101.0))
        self.assertFalse(marketable(Quote("s", "sell", 99.1, 1), 99.0, 101.0))
        self.assertFalse(marketable(Quote("b", "buy", 101.0, 1), 99.0, None))

    def test_day_book(self):
        b = DayBook(day="d", pos0=0.0, mid0=100.0)
        b.fill("buy", 1.0, 100.0, fee=0.1)
        self.assertAlmostEqual(b.pnl(1.0, 90.0), -10.1)
        self.assertTrue(limit_reasons(b, b.pnl(1.0, 90.0), max_loss=10.0, max_volume=None))
        self.assertFalse(limit_reasons(b, b.pnl(1.0, 95.0), max_loss=10.0, max_volume=None))
        self.assertTrue(limit_reasons(b, 0.0, max_loss=None, max_volume=50.0))
        self.assertEqual(DayBook.from_dict(b.to_dict()).cash, b.cash)


# ── the loop against fakes ───────────────────────────────────────────────────
class FakeVenue:
    kind, base, quote, amount_min, contract_size = "swap", "BTC", "USDC", 0.001, 1.0
    order_ops, order_transport_reason = "hl-gw", ""
    symbol = "BTC/USDC"

    def __init__(self, can_amend=True):
        self.can_amend = can_amend
        self.order_transport_ready = True
        self.placed, self.amended, self.cancelled = [], [], []
        self.iocs = []
        self.refuse_ioc = False
        self.position_units = 0.0
        self.client = SimpleNamespace()
        self._n = 0
        self.open_ids: set = set()

    def price_to_precision(self, p):
        return round(p, 1)

    def amount_to_precision(self, a):
        return round(a, 3)

    def to_units(self, a):
        return a

    def place_limit(self, side, units, price, post_only=True, reduce_only=False):
        self._n += 1
        self.placed.append((side, units, price, reduce_only))
        self.open_ids.add(str(self._n))
        return SimpleNamespace(order_id=str(self._n))

    def place_ioc(self, side, units, price, reduce_only=False):
        if self.refuse_ioc:
            raise RuntimeError("insufficient margin")
        self._n += 1
        self.iocs.append((side, units, price, reduce_only))
        return SimpleNamespace(order_id=str(self._n))

    def edit_limit(self, oid, side, price, units=None):
        self.amended.append((oid, price))
        return {"id": oid}

    def cancel(self, oid):
        self.cancelled.append(oid)
        self.open_ids.discard(str(oid))
        return True

    def open_orders(self):
        return [SimpleNamespace(order_id=i, side=OrderSide.BUY, remaining=1, price=1)
                for i in self.open_ids]

    def read_position(self):
        pass

    def disconnect(self):
        pass


class FakeFeed:
    def __init__(self):
        self.ticker = SimpleNamespace(bid=99.0, ask=101.0)
        self.public_ok, self.private_ok, self.private_enabled = True, True, True
        self.ticker_age_s, self.public_reason, self.private_reason = 0.5, None, None
        self.ticker_error = ""

    def get_ticker(self):
        return self.ticker

    def status(self):
        return {}

    def stop(self):
        pass


class Maker(se.SingleExchangeEngine):
    want = None

    def quotes(self):
        if self.want is not None:
            return self.want
        m = self.mid()
        return [Quote("bid", "buy", m - 1, 0.5), Quote("ask", "sell", m + 1, 0.5)]


class LoopTests(unittest.TestCase):
    def setUp(self):
        self._live = se.LIVE_TRADING
        se.LIVE_TRADING = True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        for f in (se.STATE_FILE, se.BOOK_FILE):
            f.unlink(missing_ok=True)
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)

    def turn(self):
        self.bot._loop_once()

    def test_quotes_then_amends_then_pulls_on_a_dead_stream(self):
        self.turn()
        self.assertEqual(sorted(p[0] for p in self.bot.venue.placed), ["buy", "sell"])
        self.assertTrue(se.STATE_FILE.is_file())
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.turn()
        self.assertEqual(len(self.bot.venue.amended), 2)
        self.bot.feed.private_ok = False
        self.bot.feed.private_reason = "socket closed"
        self.turn()
        self.assertEqual(self.bot.live, {})
        self.assertIn("fills stream down", self.bot.gate_reason)

    def test_a_poll_pass_cancels_but_never_places_or_amends(self):
        if type(self) is not LoopTests:
            self.skipTest("limit orders: market mode sends nothing on a poll (_fire skipped)")
        self.bot.polled = True                     # the clock started this pass, no event
        self.turn()
        self.assertEqual(self.bot.venue.placed, [])
        self.bot.polled = False                    # an event: quotes go out
        self.turn()
        self.assertEqual(len(self.bot.venue.placed), 2)
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.bot.polled = True
        self.turn()
        self.assertEqual(self.bot.venue.amended, [])          # no amend on a poll
        self.bot.want = []                         # the strategy pulls (a stale feed, say)
        self.turn()
        self.assertEqual(len(self.bot.venue.cancelled), 2)    # cancels still go out
        self.assertEqual(self.bot.live, {})

    def test_the_run_loop_marks_a_timed_wake_as_a_poll(self):
        seen = []
        bot = self.bot
        bot._loop_once = lambda: (seen.append(bot.polled),
                                  setattr(bot, "_shutdown", len(seen) >= 3))
        bot.startup = lambda: None
        bot.teardown = lambda: None
        old = se.POLL_INTERVAL_S
        se.POLL_INTERVAL_S = 0.01
        self.addCleanup(setattr, se, "POLL_INTERVAL_S", old)
        bot._wake.set()                            # an event before the 2nd pass
        orig_wait = bot._wake.wait
        calls = []
        def wait(t):
            calls.append(t)
            return orig_wait(t)
        bot._wake.wait = wait
        bot.run()
        self.assertEqual(seen, [False, False, True])          # event, then a timed poll

    def test_ten_order_errors_in_a_row_stop_the_bot_one_success_resets(self):
        if type(self) is not LoopTests:
            self.skipTest("limit orders")
        old = se.MAX_ORDER_ERRORS_IN_A_ROW
        se.MAX_ORDER_ERRORS_IN_A_ROW = 10
        self.addCleanup(setattr, se, "MAX_ORDER_ERRORS_IN_A_ROW", old)
        self.assertEqual(old, 10)                       # the default
        bot = self.bot
        for _ in range(9):
            bot.order_error("place sell-exit: EOrder:Insufficient funds")
        bot.order_ok()                                  # the venue took one
        for _ in range(9):
            bot.order_error("again")
        self.assertIsNone(bot._stop_reason())
        bot.order_error("the tenth")
        self.assertIn("10 order errors in a row", bot._stop_reason())
        self.turn()
        self.assertTrue(bot._shutdown)
        # a refused place counts (the venue's own refusal)
        bot2 = Maker(); bot2.venue = FakeVenue(); bot2.feed = FakeFeed()
        bot2.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        def refuse(*a, **k):
            raise RuntimeError("EOrder:Invalid price")
        bot2.venue.place_limit = refuse
        for _ in range(5):
            bot2._loop_once()                           # two refusals a turn (bid, ask)
        self.assertIn("in a row", bot2._stop_reason() or "")

    def test_a_refusal_for_funds_is_no_error_it_holds_the_side_and_reads_balances(self):
        """OKX 51008 "Insufficient EUR balance": the side is full — no error
        towards the stop, no new order of that side for FUNDS_HOLD_S, the
        balances read again at once (the bot stopped on them, 2026-12-16)."""
        if type(self) is not LoopTests:
            self.skipTest("limit orders")
        old = se.MAX_ORDER_ERRORS_IN_A_ROW
        se.MAX_ORDER_ERRORS_IN_A_ROW = 10
        self.addCleanup(setattr, se, "MAX_ORDER_ERRORS_IN_A_ROW", old)
        self.assertTrue(se.short_of_funds(RuntimeError(
            'InsufficientFunds: okx {"sCode":"51008","sMsg":"Order failed. Insufficient '
            'EUR balance in account"}')))
        self.assertTrue(se.short_of_funds(RuntimeError("EOrder:Insufficient funds")))
        self.assertFalse(se.short_of_funds(RuntimeError("EOrder:Invalid price")))
        bot = Maker(); bot.venue = FakeVenue(); bot.feed = FakeFeed()
        bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        real, reads = bot.venue.place_limit, []
        def place(side, *a, **k):
            if side == "buy":
                raise RuntimeError("InsufficientFunds: okx 51008 Insufficient EUR balance")
            return real(side, *a, **k)
        bot.venue.place_limit = place
        orig = bot._read_position
        bot._read_position = lambda force=False: (reads.append(force), orig(force))
        for _ in range(30):
            bot._loop_once()
        self.assertIsNone(bot._stop_reason())                 # never an error stop
        self.assertEqual(getattr(bot, "errors_in_a_row", 0), 0)
        self.assertEqual(bot.counters["funds_short"], 1)       # the buy side held after one
        self.assertTrue(bot.funds_held("buy"))
        self.assertFalse(bot.funds_held("sell"))
        self.assertIn(True, reads)                             # balances read again now
        self.assertTrue(any(p[0] == "sell" for p in bot.venue.placed))
        bot._funds_until["buy"] = 0.0                          # the hold over: tried again
        bot._loop_once()
        self.assertEqual(bot.counters["funds_short"], 2)

    def test_dry_run_quotes_with_the_fills_stream_down_live_does_not(self):
        if type(self) is not LoopTests:
            self.skipTest("limit orders")
        self.bot.feed.private_ok = False
        self.bot.feed.private_reason = "socket closed"
        se.LIVE_TRADING = False
        self.turn()
        self.assertIsNone(self.bot.gate_reason)
        self.assertEqual(sorted(q.side for q in self.bot.intended), ["buy", "sell"])
        self.assertEqual(self.bot.venue.placed, [])             # DRY RUN: nothing sent
        se.LIVE_TRADING = True
        self.turn()
        self.assertIn("fills stream down", self.bot.gate_reason)
        self.assertEqual(self.bot.intended, [])

    def test_stale_ticker_sleeps(self):
        self.bot.feed.ticker_age_s = 999
        self.turn()
        self.assertEqual(self.bot.venue.placed, [])

    def test_no_amend_path_cancels_and_places(self):
        self.bot.venue.can_amend = False
        self.turn()
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.turn()
        self.assertEqual(len(self.bot.venue.cancelled), 2)
        self.assertEqual(len(self.bot.venue.placed), 4)

    def test_cap_and_fill_booking(self):
        self.bot.want = [Quote("bid", "buy", 99, 5.0)]
        self.turn()
        self.assertEqual(self.bot.venue.placed[0][1], 1.0)          # MAX_POSITION_UNITS
        tr = SimpleNamespace(symbol="BTC/USDC:USDC", trade_id="t1", side=OrderSide.BUY,
                             amount=0.4, price=99.0, order_id="1", fee=0.01,
                             fee_currency="USDC", taker_or_maker="maker",
                             timestamp=datetime.now(timezone.utc))
        self.bot.reporter = None
        self.bot._on_fill_push(tr)
        self.bot._on_fill_push(tr)                   # a re-delivery: booked once
        self.bot._drain_fills()
        self.assertAlmostEqual(self.bot.pos_units, 0.4)
        self.assertAlmostEqual(self.bot.live["bid"].size, 0.6)
        self.assertEqual(self.bot.book.fills, 1)

    def test_daily_loss_goes_close_only(self):
        self.bot.pos_units = self.bot.venue.position_units = 1.0   # the venue's read agrees
        self.bot.book = DayBook(day=se._day(), pos0=1.0, mid0=300.0)   # -200 at mid 100
        self.turn()
        self.assertFalse(self.bot.book.halted)                      # confirming first…
        self.assertEqual([p[0] for p in self.bot.venue.placed], ["sell"])   # …close-only
        self.bot._loss_seen_t -= se.LOSS_CONFIRM_S + 0.1            # it lasted
        self.turn()
        self.assertTrue(self.bot.book.halted)
        self.assertEqual([p[0] for p in self.bot.venue.placed], ["sell"])

    def test_a_loss_only_on_the_booked_position_is_no_halt(self):
        """2026-12-12, Kraken: right after a fill the booked position read 0
        while the account held 0.001 BTC: −48.76 'lost' on a ~−0.71 day."""
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0, cash=-100.0)  # bought 1 @ 100
        self.bot.pos_units = 0.0                                    # booked: lagging
        self.bot.venue.position_units = 1.0                         # the venue: holds it
        self.turn()
        self.assertFalse(self.bot.book.halted)
        self.assertAlmostEqual(self.bot.pos_units, 1.0)
        self.assertIsNone(self.bot._loss_seen_t)
        self.assertEqual(self.bot.limit_reasons, [])

    def test_a_breach_that_clears_within_the_window_is_no_halt(self):
        self.bot.pos_units = self.bot.venue.position_units = 1.0
        self.bot.book = DayBook(day=se._day(), pos0=1.0, mid0=300.0)
        self.turn()
        self.assertIsNotNone(self.bot._loss_seen_t)
        self.bot.book = DayBook(day=se._day(), pos0=1.0, mid0=100.0)   # back to 0
        self.turn()
        self.assertIsNone(self.bot._loss_seen_t)
        self.assertFalse(self.bot.book.halted)

    def test_teardown_cancels_everything(self):
        self.turn()
        self.bot.venue.open_ids.add("stray")
        self.bot.teardown()
        self.assertIn("stray", self.bot.venue.cancelled)
        self.assertEqual(self.bot.live, {})

    def test_dry_run_sends_nothing(self):
        se.LIVE_TRADING = False
        self.turn()
        self.assertEqual(self.bot.venue.placed, [])
        self.assertEqual(len(self.bot.intended), 2)

    def test_bad_quote_pulls(self):
        self.turn()
        self.bot.want = [Quote("bid", "hold", 99, 1)]
        self.turn()
        self.assertEqual(self.bot.live, {})
        self.assertIn("side", self.bot.last_error)


class Carry(se.SingleExchangeEngine):
    """Two markets on one gateway: its own (spot-like) and an extra 'perp' leg."""
    want = None

    def extra_legs(self):
        return {"perp": se.LegSpec("BTC/USD:USD-310404", market_kind="swap", max_long=0.0,
                                   max_short=0.8)}

    def quotes(self):
        if self.want is not None:
            return self.want
        return [Quote("spot", "buy", 99.0, 0.5),
                Quote("short", "sell", 101.0, 2.0, leg="perp")]          # over its cap


class LegTests(unittest.TestCase):
    def setUp(self):
        self._live = se.LIVE_TRADING
        se.LIVE_TRADING = True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        for f in (se.STATE_FILE, se.BOOK_FILE):
            f.unlink(missing_ok=True)
        self.bot = Carry()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.bot._build_legs()
        self.perp = self.bot.legs["perp"]
        self.perp.venue = FakeVenue()
        self.perp.feed = FakeFeed()
        self.perp.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)

    def turn(self):
        self.bot._loop_once()

    def fill(self, trade_id, side, amount, order_id, symbol):
        return SimpleNamespace(symbol=symbol, trade_id=trade_id, side=side, amount=amount,
                               price=100.0, order_id=order_id, fee=None, fee_currency="",
                               taker_or_maker="maker", timestamp=datetime.now(timezone.utc))

    def test_quotes_reach_their_own_market_under_its_caps(self):
        self.turn()
        self.assertEqual(self.bot.venue.placed, [("buy", 0.5, 99.0, False)])
        self.assertEqual(self.perp.venue.placed, [("sell", 0.8, 101.0, False)])  # leg cap
        self.assertTrue(self.perp.clamp_notes)
        st = __import__("json").loads(se.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(st["legs"]["perp"]["orders"][0]["size"], 0.8)

    def test_a_leg_down_pulls_every_market(self):
        self.turn()
        self.perp.feed.private_ok = False
        self.perp.feed.private_reason = "socket closed"
        self.turn()
        self.assertIn("leg perp: fills stream down", self.bot.gate_reason)
        self.assertEqual(self.bot.live, {})
        self.assertEqual(self.perp.live, {})

    def test_leg_fills_are_the_legs_own(self):
        self.turn()
        oid = self.perp.live["short"].order_id
        tr = self.fill("t1", OrderSide.SELL, 0.3, oid, "BTC/USD:USD-310404")
        self.bot._on_fill_push(("perp", tr))
        self.bot._on_fill_push(("perp", tr))                       # a re-delivery
        main = self.fill("t1", OrderSide.BUY, 0.2, self.bot.live["spot"].order_id,
                         "BTC/USDC:USDC")                          # same id, other market
        self.bot._on_fill_push(main)
        self.bot._drain_fills()
        self.assertAlmostEqual(self.perp.pos_units, -0.3)
        self.assertAlmostEqual(self.bot.pos_units, 0.2)
        self.assertAlmostEqual(self.perp.live["short"].size, 0.5)
        self.assertEqual((self.perp.book.fills, self.bot.book.fills), (1, 1))

    def test_daily_volume_counts_every_market(self):
        se_max = se.MAX_DAILY_VOLUME_USD
        se.MAX_DAILY_VOLUME_USD = 100.0
        self.addCleanup(setattr, se, "MAX_DAILY_VOLUME_USD", se_max)
        self.bot.book.fill("buy", 0.6, 100.0)                      # 60 here ...
        self.perp.book.fill("sell", 0.6, 100.0)                    # ... + 60 there
        self.bot.pos_units, self.perp.pos_units = 0.6, -0.6
        self.bot.venue.position_units, self.perp.venue.position_units = 0.6, -0.6
        self.turn()
        self.assertIn("daily volume 120", self.bot.book.halted)
        self.assertEqual(self.bot.venue.placed, [])               # a buy adds: cut
        self.assertEqual(self.perp.venue.placed, [])              # a sell adds to the short

    def test_dry_run_plans_every_leg_and_sends_nothing(self):
        se.LIVE_TRADING = False
        self.turn()
        self.assertEqual(self.perp.venue.placed, [])
        self.assertEqual([(q.key, q.size) for q in self.perp.intended], [("short", 0.8)])

    def test_unknown_leg_pulls(self):
        self.turn()
        self.bot.want = [Quote("x", "buy", 99.0, 0.1, leg="nope")]
        self.turn()
        self.assertIn("no leg 'nope'", self.bot.last_error)
        self.assertEqual(self.perp.live, {})

    def test_teardown_cancels_the_legs_too(self):
        self.turn()
        self.perp.venue.open_ids.add("stray")
        self.bot.teardown()
        self.assertIn("stray", self.perp.venue.cancelled)
        self.assertEqual(self.perp.live, {})

    def _volume_stop_setup(self):
        for name, v in (("MAX_DAILY_VOLUME_USD", 100.0), ("DAILY_VOLUME_ACTION", "stop")):
            self.addCleanup(setattr, se, name, getattr(se, name))
            setattr(se, name, v)

    def test_volume_stop_disables_trading_until_restart(self):
        self._volume_stop_setup()
        self.turn()                                               # orders rest
        self.bot.book.fill("buy", 0.6, 100.0)
        self.perp.book.fill("sell", 0.6, 100.0)                   # 120 over both markets
        self.turn()
        self.assertIn("daily volume 120", self.bot.volume_stop)
        self.assertEqual((self.bot.live, self.perp.live), ({}, {}))   # everything pulled
        self.bot.want = [Quote("exit", "sell", 101.0, 0.1, "exit")]    # even an exit waits
        n = len(self.bot.venue.placed)
        self.turn()
        self.assertEqual(len(self.bot.venue.placed), n)
        self.assertIn("TRADING DISABLED", self.bot.gate_reason)
        # the restart: a new bot re-arms, the limit counts from today's 120
        bot = Carry()
        bot.venue, bot.feed = FakeVenue(), FakeFeed()
        bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        bot.book.fill("buy", 0.6, 100.0)
        bot._build_legs()
        lg = bot.legs["perp"]
        lg.venue, lg.feed = FakeVenue(), FakeFeed()
        lg.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        lg.book.fill("sell", 0.6, 100.0)
        bot._rearm_volume()
        self.assertAlmostEqual(bot.volume_base, 120.0)
        bot._loop_once()
        self.assertIsNone(bot.volume_stop)
        self.assertTrue(bot.venue.placed)
        # a later plain restart the same day keeps the re-arm
        bot2 = Carry()
        bot2.book = DayBook(day=se._day())
        bot2._rearm_volume()
        self.assertAlmostEqual(bot2.volume_base, 120.0)

    def test_close_only_action_unchanged(self):
        self.addCleanup(setattr, se, "MAX_DAILY_VOLUME_USD", se.MAX_DAILY_VOLUME_USD)
        se.MAX_DAILY_VOLUME_USD = 100.0
        self.bot.book.fill("buy", 1.2, 100.0)
        self.turn()
        self.assertIsNone(self.bot.volume_stop)
        self.assertIn("daily volume", self.bot.book.halted)

    def test_live_without_a_loss_limit_when_the_type_says_so(self):
        for name, v in (("MAX_DAILY_LOSS_USD", None), ("REQUIRE_DAILY_LOSS_LIMIT", True),
                        ("MAX_DAILY_DRAWDOWN_USD", None)):
            self.addCleanup(setattr, se, name, getattr(se, name))
            setattr(se, name, v)
        with self.assertRaisesRegex(RuntimeError, "MAX_DAILY_LOSS_USD"):
            self.bot._assert_limits()
        se.MAX_DAILY_DRAWDOWN_USD = "1%"                          # the trailing one counts
        self.bot._assert_limits()
        se.MAX_DAILY_DRAWDOWN_USD = None
        se.REQUIRE_DAILY_LOSS_LIMIT = False
        self.bot._assert_limits()                                 # no refusal

    def test_strategy_caps_follow_the_price(self):
        """position_caps(): a cap in quote currency over the mid, per market."""
        self.addCleanup(setattr, se, "REQUIRE_POSITION_CAP", se.REQUIRE_POSITION_CAP)
        se.REQUIRE_POSITION_CAP = False
        self.bot.position_caps = lambda leg=None: (
            (0.0, 50.0 / self.bot.mid("perp")) if leg else (40.0 / self.bot.mid(), 0.0))
        self.turn()
        self.assertEqual(self.bot.venue.placed, [("buy", 0.4, 99.0, False)])     # 40 / 100
        self.assertEqual(self.perp.venue.placed, [("sell", 0.5, 101.0, False)])  # 50 / 100
        # a cap left unset while LIVE: that market's orders pulled, the other kept
        self.bot.position_caps = lambda leg=None: ((0.0, None) if leg else (1.0, 0.0))
        self.turn()
        self.assertEqual(self.perp.live, {})
        self.assertIn("spot", self.bot.live)

    def test_live_without_max_position_when_the_strategy_caps(self):
        for name, v in (("MAX_POSITION_UNITS", None), ("REQUIRE_POSITION_CAP", True)):
            self.addCleanup(setattr, se, name, getattr(se, name))
            setattr(se, name, v)
        with self.assertRaisesRegex(RuntimeError, "MAX_POSITION_UNITS"):
            self.bot._assert_limits()
        se.REQUIRE_POSITION_CAP = False
        bot = Carry()
        bot.extra_legs = lambda: {"perp": se.LegSpec("X/USD:USD", max_long=0.0)}
        bot._build_legs()
        bot._assert_limits()                       # the caps are the strategy's

    def test_ioc_orders_sent_once_until_filled(self):
        """Quote.ioc: an immediate-or-cancel order on each market, sent once;
        the market waits for its fill before another goes out."""
        self.bot.want = [Quote("spot-entry", "buy", 101.0, 0.5, ioc=True),
                         Quote("short-entry", "sell", 99.0, 0.1, leg="perp", ioc=True)]
        self.turn()
        self.assertEqual(self.bot.venue.iocs, [("buy", 0.5, 101.0, False)])
        self.assertEqual(self.perp.venue.iocs, [("sell", 0.1, 99.0, False)])
        self.assertEqual((self.bot.venue.placed, self.perp.venue.placed), ([], []))
        self.assertTrue(self.bot.orders_in_flight())
        self.turn()                                               # in flight: not again
        self.assertEqual((len(self.bot.venue.iocs), len(self.perp.venue.iocs)), (1, 1))
        self.bot.pos_units += 0.5                                 # the fills arrive
        self.perp.pos_units -= 0.1
        self.assertFalse(self.bot.orders_in_flight())
        self.turn()                                               # free: the next one
        self.assertEqual((len(self.bot.venue.iocs), len(self.perp.venue.iocs)), (2, 2))
        # nothing filled: after IOC_CONFIRM_S the position is read back, then free
        self.addCleanup(setattr, se, "IOC_CONFIRM_S", se.IOC_CONFIRM_S)
        se.IOC_CONFIRM_S = 0.0
        self.assertFalse(self.bot.orders_in_flight())

    def test_ioc_refused_is_logged_and_not_in_flight(self):
        self.perp.venue.refuse_ioc = True
        self.bot.want = [Quote("short-fix", "sell", 99.0, 0.1, leg="perp", ioc=True)]
        self.turn()
        self.assertEqual(self.perp.venue.iocs, [])
        self.assertFalse(self.bot.orders_in_flight())
        self.assertEqual(self.bot.counters["rejected"], 1)

    def test_volume_counted_before_an_ioc_is_sent(self):
        """An IOC counts as volume from the moment it is sent (pending), and
        one that would cross the limit is not sent — on every market."""
        self.addCleanup(setattr, se, "MAX_DAILY_VOLUME_USD", se.MAX_DAILY_VOLUME_USD)
        se.MAX_DAILY_VOLUME_USD = 100.0
        self.bot.book.fill("buy", 0.3, 100.0)                   # 30 filled
        self.bot.want = [Quote("spot-entry", "buy", 101.0, 0.5, ioc=True),      # 50.5
                         Quote("short-entry", "sell", 99.0, 0.3, leg="perp", ioc=True)]  # 29.7
        self.turn()
        # the perp (sent first) fits: 30 + 29.7; the spot then would make 110.2
        self.assertEqual(self.perp.venue.iocs, [("sell", 0.3, 99.0, False)])
        self.assertEqual(self.bot.venue.iocs, [])
        self.assertAlmostEqual(self.bot.pending_volume(), 29.7)
        self.assertAlmostEqual(self.bot.volume_room(), 100 - 30 - 29.7)
        self.assertIn("NOT SENT", " ".join(self.bot._last_msgs.values()))
        # the fill arrives: it is booked and no longer pending
        self.perp.pos_units -= 0.3
        self.perp.book.fill("sell", 0.3, 99.0)
        self.assertFalse(self.bot.orders_in_flight())
        self.assertAlmostEqual(self.bot.pending_volume(), 0.0)
        self.assertAlmostEqual(self.bot.volume_room(), 100 - 30 - 29.7)
        # close_only: an exit still goes past the limit
        self.addCleanup(setattr, se, "DAILY_VOLUME_ACTION", se.DAILY_VOLUME_ACTION)
        se.DAILY_VOLUME_ACTION = "close_only"
        q = Quote("cover", "buy", 101.0, 1.0, "exit", leg="perp", ioc=True)
        self.assertIsNone(self.bot.volume_blocks(q, 101.0))
        self.assertTrue(self.bot.volume_blocks(_replace(q, purpose="entry"), 101.0))

    def test_three_refusals_in_a_row_disable_trading(self):
        self.perp.venue.refuse_ioc = True
        self.bot.want = [Quote("short-fix", "sell", 99.0, 0.1, leg="perp", ioc=True)]
        for _ in range(2):                                        # 2 refused
            self.perp.ioc.held.clear()                           # (a cycle 1 s later)
            self.turn()
        self.assertEqual(self.bot.refused_in_a_row, 2)
        self.assertIsNone(self.bot.trading_disabled)
        self.perp.venue.refuse_ioc = False                        # one taken: count again
        self.perp.ioc.held.clear()
        self.turn()
        self.assertEqual(self.bot.refused_in_a_row, 0)
        self.perp.venue.refuse_ioc = True
        self.perp.pos_units -= 0.1                                # its fill: free again
        for _ in range(3):
            self.perp.ioc.held.clear()
            self.turn()
        self.assertIn("3 orders refused in a row", self.bot.trading_disabled)
        # disabled by one market: the other sends nothing in that same turn
        bot2 = self.bot
        bot2.trading_disabled, bot2.refused_in_a_row = None, 2
        self.perp.ioc.held.clear()
        self.bot.want = [Quote("spot-entry", "buy", 101.0, 0.1, ioc=True),
                         Quote("short-entry", "sell", 99.0, 0.1, leg="perp", ioc=True)]
        spot_before = len(self.bot.venue.iocs)
        self.turn()                                               # perp refused: 3rd
        self.assertTrue(self.bot.trading_disabled)
        self.assertEqual(len(self.bot.venue.iocs), spot_before)  # the spot not sent
        n = len(self.perp.venue.iocs)
        self.turn()
        self.assertEqual(len(self.perp.venue.iocs), n)
        self.assertIn("TRADING DISABLED", self.bot.gate_reason)

    def test_strategy_disables_trading_until_restart(self):
        self.turn()
        self.assertTrue(self.bot.live)
        self.bot.disable_trading("exposure mismatched")
        self.assertEqual((self.bot.live, self.perp.live), ({}, {}))   # everything pulled
        n = len(self.bot.venue.placed)
        self.turn()
        self.assertEqual(len(self.bot.venue.placed), n)
        self.assertIn("TRADING DISABLED until restart — exposure mismatched",
                      self.bot.gate_reason)

    def test_volume_room_counts_every_market(self):
        self.addCleanup(setattr, se, "MAX_DAILY_VOLUME_USD", se.MAX_DAILY_VOLUME_USD)
        se.MAX_DAILY_VOLUME_USD = 100.0
        self.bot.book.fill("buy", 0.3, 100.0)
        self.perp.book.fill("sell", 0.3, 100.0)                   # 60 over both
        self.assertAlmostEqual(self.bot.volume_room(), 40.0)
        se.MAX_DAILY_VOLUME_USD = None
        self.assertIsNone(self.bot.volume_room())

    def test_leg_specs_checked(self):
        bot = Carry()
        bot.extra_legs = lambda: {"perp": se.LegSpec(se.SYMBOL_VENUE)}
        with self.assertRaisesRegex(RuntimeError, "traded twice"):
            bot._build_legs()
        bot = Carry()
        bot.extra_legs = lambda: {"perp": "BTC/USD"}
        with self.assertRaisesRegex(RuntimeError, "not a LegSpec"):
            bot._build_legs()

    def test_live_start_needs_the_leg_caps(self):
        bot = Carry()
        bot.extra_legs = lambda: {"perp": se.LegSpec("X/USD:USD", max_long=0.0)}
        bot._build_legs()
        with self.assertRaisesRegex(RuntimeError, "leg perp's max_short"):
            bot._assert_limits()

    def test_clamp_keeps_the_leg(self):
        out, _ = clamp([Quote("s", "sell", 101, 2.0, leg="perp")], 0.0, max_long=None,
                       max_short=1.0)
        self.assertEqual((out[0].leg, out[0].size), ("perp", 1.0))


class MarketVenue(FakeVenue):
    """An MT5 symbol: market orders only, the answer is the fill (lots of 0.01)."""

    def __init__(self, refuse=False):
        super().__init__(can_amend=False)
        self.client = SimpleNamespace(market_orders=True)
        self.market, self.refuse = [], refuse
        self.reads = 0

    def to_units(self, a):
        return a * 2.0                      # one lot = 2 base units

    def place_market(self, side, units):
        self.market.append((side, units))
        if self.refuse:
            return SimpleNamespace(order_id="", filled=0.0, price=None,
                                   raw={"retcode": 10027, "comment": "AutoTrading disabled"})
        return SimpleNamespace(order_id=f"m{len(self.market)}", filled=units / 2.0,
                               price=101.5, raw={})

    def read_position(self):
        self.reads += 1


class MarketModeTests(LoopTests):
    """A market-order venue (MT5): a wanted order fires once the touch
    reaches its price, its answer is booked as the fill, nothing rests."""

    def setUp(self):
        super().setUp()
        self.bot.venue = MarketVenue()
        self.bot.market_mode = True
        self.bot.reporter = None

    # the resting-book tests of the base class do not apply here
    test_quotes_then_amends_then_pulls_on_a_dead_stream = None
    test_no_amend_path_cancels_and_places = None
    test_cap_and_fill_booking = None
    test_teardown_cancels_everything = None
    test_daily_loss_goes_close_only = None
    test_bad_quote_pulls = None
    test_stale_ticker_sleeps = None

    def test_fires_when_marketable_and_books_the_answer(self):
        self.bot.want = [Quote("entry", "buy", 100.0, 0.5)]     # ask 101: not yet
        self.turn()
        self.assertEqual(self.bot.venue.market, [])
        self.assertEqual(self.bot.venue.placed, [])
        self.bot.want = [Quote("entry", "buy", 101.0, 0.5)]
        self.turn()
        self.assertEqual(self.bot.venue.market, [("buy", 0.5)])
        self.assertAlmostEqual(self.bot.pos_units, 0.5)         # booked from the answer
        self.assertEqual(self.bot.book.fills, 1)
        self.assertEqual(self.bot.live, {})                      # nothing rests
        # the position read waits for the broker's book (no double fire)
        self.bot._pos_read_t = 0.0
        self.bot.venue.position_units = 0.0
        self.bot.want = [Quote("entry", "buy", 101.0, 0.5)]
        self.turn()
        self.assertEqual(len(self.bot.venue.market), 2)          # the strategy asked again
        self.assertAlmostEqual(self.bot.pos_units, 1.0)          # the read did not undo 0.5
        self.bot.want = [Quote("entry", "buy", 101.0, 0.5)]
        self.turn()                                               # the cap: nothing more
        self.assertEqual(len(self.bot.venue.market), 2)

    def test_volume_checked_before_a_market_order(self):
        self.addCleanup(setattr, se, "MAX_DAILY_VOLUME_USD", se.MAX_DAILY_VOLUME_USD)
        se.MAX_DAILY_VOLUME_USD = 100.0
        self.bot.book.fill("buy", 0.5, 100.0)                   # 50 filled: 50 left
        self.bot.want = [Quote("entry", "buy", 101.0, 0.6)]      # 0.6 x 101 = 60.6
        self.turn()
        self.assertEqual(self.bot.venue.market, [])              # not sent
        self.assertIn("would cross the daily volume limit", " ".join(self.bot._last_msgs.values()))
        self.bot.want = [Quote("entry", "buy", 101.0, 0.4)]      # 40.4: allowed
        self.turn()
        self.assertEqual(self.bot.venue.market, [("buy", 0.4)])

    def test_one_order_per_turn(self):
        self.bot.want = [Quote("a", "buy", 101.0, 0.2), Quote("b", "buy", 101.0, 0.2)]
        self.turn()
        self.assertEqual(len(self.bot.venue.market), 1)

    def test_refused_order_is_held(self):
        self.bot.venue = MarketVenue(refuse=True)
        self.bot.want = [Quote("entry", "buy", 101.0, 0.5)]
        self.turn()
        self.turn()
        self.assertEqual(len(self.bot.venue.market), 1)          # not sent again at once
        self.assertEqual(self.bot.pos_units, 0.0)
        self.assertEqual(self.bot.counters["rejected"], 1)
        self.assertIn("entry", self.bot._held)

    def test_dry_run_sends_nothing(self):
        se.LIVE_TRADING = False
        self.bot.want = [Quote("entry", "buy", 101.0, 0.5)]
        self.turn()
        self.assertEqual(self.bot.venue.market, [])
        self.assertEqual(len(self.bot.intended), 1)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class StreamDownTest(unittest.TestCase):
    """2026-12-17: the gateway refused USDC/EUR's exit ten times in 0.2 s
    (its OKX public stream down) and the bot stopped. Such a refusal is no
    order error: nothing new is sent for STREAM_DOWN_PAUSE_S."""

    MSG = "public market-data stream down (public websocket not connected)"

    def test_the_refusals_pause_and_never_stop_the_bot(self):
        bot = Maker()
        with mock.patch.object(se, "MAX_ORDER_ERRORS_IN_A_ROW", 3):
            for _ in range(10):
                bot.order_error(f"place boll-exit-L1: {self.MSG}")
        self.assertIsNone(getattr(bot, "error_stop", None))
        self.assertEqual(getattr(bot, "errors_in_a_row", 0), 0)
        self.assertGreater(bot._stream_pause_until, time.time())
        self.assertIn("stream is down", bot._gate())
        self.assertFalse(bot._op_ok())

    def test_what_is_a_stream_down_refusal(self):
        self.assertTrue(se.stream_down(self.MSG))
        self.assertTrue(se.stream_down("private stream of account main down (no fills)"))
        self.assertFalse(se.stream_down("InvalidOrder: post only would cross"))

    def test_other_errors_still_count(self):
        bot = Maker()
        with mock.patch.object(se, "MAX_ORDER_ERRORS_IN_A_ROW", 3):
            for _ in range(3):
                bot.order_error("InvalidOrder: something else")
        self.assertTrue(bot.error_stop)


class CatchUpTest(unittest.TestCase):
    """2026-12-17: a fill the last run never booked (it filled during the
    shutdown) is recorded from the venue's history at the next start."""

    def test_a_fill_missed_before_this_run_is_recorded_once(self):
        bot = Maker()
        bot.start_ts = 1_800_000_100.0
        booked = []
        bot.reporter = mock.Mock(record_fill=lambda rec: booked.append(rec) or True)
        asked = {}

        class X:
            def fetch_my_trades(self, symbol, since=None):
                asked["since"] = since
                return [
                    {"id": "known", "timestamp": 1_800_000_000_000, "side": "buy",
                     "amount": 0.01, "price": 100.0},
                    {"id": "missed", "timestamp": 1_800_000_050_000, "side": "sell",
                     "amount": 0.01, "price": 101.0, "order": "o7", "takerOrMaker": "maker",
                     "fee": {"cost": 0.002, "currency": "USDC"}},
                    {"id": "this-run", "timestamp": 1_800_000_200_000, "side": "buy",
                     "amount": 0.01, "price": 102.0}]

        on_file = [{"ts": 1_800_000_000.0, "symbol": se.SYMBOL_VENUE, "id": "known"}]
        rep = mock.Mock(fills=lambda: on_file)
        with mock.patch.object(se._reporting, "Report", return_value=rep) as R:
            bot._fetch_missed(X())
        R.assert_called_once_with(se.STRATEGY_DIR)      # it adds report/ itself
        self.assertEqual(asked["since"], int((1_800_000_000.0 - se.CATCH_UP_BACK_S) * 1000))
        # the reporter skips the one on file; this run's own come by the feed
        self.assertEqual([r["id"] for r in booked], ["known", "missed"])
        miss = booked[1]
        self.assertEqual((miss["side"], miss["price"], miss["fee_usd"], miss["source"]),
                         ("sell", 101.0, 0.002, "catch-up"))

    def test_asked_once_and_only_live(self):
        bot = Maker()
        bot.reporter = mock.Mock()
        bot.venue = mock.Mock(exchange=object())
        bot.start_ts = 0.0
        with mock.patch.object(se, "LIVE_TRADING", False):
            bot._catch_up(1e9)
            self.assertFalse(bot.__dict__.get("_caught_up"))
        with mock.patch.object(se, "LIVE_TRADING", True):
            bot._catch_up(1e9)
            self.assertTrue(bot._caught_up)


class FillFairTest(unittest.TestCase):
    """2026-12-17: a fill booked live carries the strategy's fair value of
    that moment (the panel's markers); a late one does not."""

    def _book(self, bot, ts):
        bot.reporter = mock.Mock()
        bot._book(side="buy", units=0.01, price=100.0, fee=0.0, trade_id=f"t{ts}",
                  order_id="o", ts=ts, key="", purpose="", taker_or_maker="maker", source="ws")
        return bot.reporter.record_fill.call_args[0][0]

    def test_a_live_fill_carries_the_fair_value(self):
        bot = Maker()
        bot.fill_fair = lambda: 100.25
        self.assertEqual(self._book(bot, time.time())["fair"], 100.25)

    def test_a_late_or_fairless_fill_carries_none(self):
        bot = Maker()
        bot.fill_fair = lambda: 100.25
        self.assertNotIn("fair", self._book(bot, time.time() - 60))
        bot2 = Maker()
        self.assertNotIn("fair", self._book(bot2, time.time()))


class FundingReadTest(unittest.TestCase):
    """2026-12-17: the venue's funding payments of the market, booked once
    each in the report (the panel's positions show them)."""

    def test_payments_are_booked_with_their_ids_from_the_last_one_on_file(self):
        bot = Maker()
        booked = []
        bot.reporter = mock.Mock(record_funding=lambda rec: booked.append(rec) or True)
        asked = {}

        class X:
            def fetch_funding_history(self, symbol, since=None):
                asked["since"] = since
                z = "0x" + "0" * 64
                return [{"timestamp": 1_800_000_000_000, "amount": 0.12, "id": z},
                        {"timestamp": 1_800_003_600_000, "amount": -0.05, "id": z},
                        {"timestamp": None, "amount": 1.0}]

        rep = mock.Mock(funding=lambda: [{"ts": 1_799_990_000.0}], fills=lambda: [])
        with mock.patch.object(se._reporting, "Report", return_value=rep) as R:
            bot._fetch_funding(X(), 1_800_010_000.0)
        R.assert_called_once_with(se.STRATEGY_DIR)      # it adds report/ itself
        self.assertEqual(asked["since"], int((1_799_990_000.0 - se.FUNDING_OVERLAP_S) * 1000))
        # by market and time: Hyperliquid's ids are all the same zero hash
        self.assertEqual([(r["usd"], r["id"]) for r in booked],
                         [(0.12, f"funding:{se.SYMBOL_VENUE}:1800000000000"),
                          (-0.05, f"funding:{se.SYMBOL_VENUE}:1800003600000")])
        self.assertFalse(bot._funding_busy)

    def test_a_venue_without_the_history_is_asked_once(self):
        bot = Maker()
        bot.reporter = mock.Mock()
        bot.venue = mock.Mock(exchange=object())                    # no fetch_funding_history
        with mock.patch.object(se, "LIVE_TRADING", True):
            bot._read_funding(1e9)
            self.assertTrue(bot._funding_off)


class AccountReadsTest(unittest.TestCase):
    """2026-12-13: the position and open-orders reads moved off the quoting
    loop (an amend waited behind a REST read)."""

    def test_a_read_is_taken_once_with_when_it_was_sent(self):
        v, clk = FakeVenue(), _Clock(1000.0)
        v.position_units = 0.25
        v.open_ids = {"7"}
        r = se.AccountReads(v, 15.0, orders=lambda: True, clock=clk)
        r.read_once()
        (t0, _t1, pos), err = r.take_position()
        self.assertEqual((t0, pos, err), (1000.0, 0.25, None))
        (t0, _t1, orders), err = r.take_orders()
        self.assertEqual([o.order_id for o in orders], ["7"])
        self.assertEqual(r.take_position(), (None, None))       # once
        self.assertEqual(r.take_orders(), (None, None))

    def test_a_failed_read_reports_its_error_and_no_value(self):
        v = FakeVenue()
        def boom():
            raise RuntimeError("no gateway reply within 10s")
        v.read_position = boom
        r = se.AccountReads(v, 15.0, orders=lambda: False)
        r.read_once()
        snap, err = r.take_position()
        self.assertIsNone(snap)
        self.assertIn("no gateway reply", err)
        self.assertEqual(r.take_orders(), (None, None))         # DRY RUN: no orders read

    def test_the_thread_starts_and_stops(self):
        v = FakeVenue()
        v.position_units = 0.5
        r = se.AccountReads(v, 60.0, orders=lambda: False)
        r.start()
        for _ in range(100):
            if r.counters["position_reads"]:
                break
            time.sleep(0.01)
        r.stop()
        self.assertFalse(r._thread.is_alive())
        self.assertEqual(r.take_position()[0][2], 0.5)


class TimedEventTest(unittest.TestCase):
    def test_it_keeps_the_first_set_since_the_last_clear(self):
        e = se._TimedEvent()
        e.set()
        first = e.set_t
        time.sleep(0.01)
        e.set()
        self.assertEqual(e.set_t, first)
        e.clear()
        e.set()
        self.assertGreater(e.set_t, first)


class BackgroundReadLoopTests(unittest.TestCase):
    """The loop with the reads thread on: it takes the latest read, and
    drops one that was sent before the bot's own later action."""

    def setUp(self):
        self._live = se.LIVE_TRADING
        se.LIVE_TRADING = True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        for f in (se.STATE_FILE, se.BOOK_FILE):
            f.unlink(missing_ok=True)
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.clk = _Clock(time.time())
        self.bot.reads = se.AccountReads(self.bot.venue, 15.0, orders=lambda: True,
                                         clock=self.clk)

    def test_the_loop_takes_the_threads_position(self):
        """A read that differs is taken once a second read agrees."""
        self.bot.venue.position_units = 0.3
        self.bot.reads.read_once()
        self.bot._loop_once()
        self.assertEqual(self.bot.pos_units, 0.0)          # one read: not yet
        self.clk.t += 15.0
        self.bot.reads.read_once()
        self.bot._loop_once()
        self.assertEqual(self.bot.pos_units, 0.3)

    def test_a_read_ahead_of_its_fill_is_not_counted_twice(self):
        """2026-12-16, SP500: long 0.005, the exit sell fills; the read (0)
        comes before the fill. The read waits, the fill books the 0, the
        next read agrees: flat, not short 0.005."""
        self.bot.pos_units = 0.005
        self.bot.venue.position_units = 0.0
        self.bot.reads.read_once()
        self.bot._loop_once()
        self.assertEqual(self.bot.pos_units, 0.005)        # not taken yet
        self.bot.pos_units -= 0.005                         # the sell's fill arrives
        self.clk.t += 15.0
        self.bot.reads.read_once()
        self.bot._loop_once()
        self.assertAlmostEqual(self.bot.pos_units, 0.0)

    def test_a_position_read_sent_before_a_booked_fill_is_dropped(self):
        self.bot.venue.position_units = 0.3
        self.bot.reads.read_once()
        self.bot._last_fill_t = self.clk.t + 0.5           # booked after the read went out
        self.bot._loop_once()
        self.assertEqual(self.bot.pos_units, 0.0)

    def test_the_loop_itself_never_reads_the_venue(self):
        calls = []
        self.bot.venue.read_position = lambda: calls.append("pos")
        self.bot.venue.open_orders = lambda: calls.append("orders") or []
        for _ in range(3):
            self.bot._loop_once()
        self.assertEqual(calls, [])
        self.assertEqual(len(self.bot.venue.placed), 2)

    def test_an_order_placed_after_the_read_was_sent_is_kept(self):
        self.bot._loop_once()                              # places bid + ask
        self.assertEqual(len(self.bot.live), 2)
        for lv in self.bot.live.values():
            lv.placed_ts = self.clk.t - 10                 # old enough to be "gone"
        self.bot.venue.open_ids = set()
        self.clk.t -= 20                                   # ... but the read predates them
        self.bot.reads.read_once()
        self.bot._loop_once()
        self.assertEqual(len(self.bot.live), 2)
        self.clk.t += 20                                   # a read sent after: they are gone
        self.bot.reads.read_once()
        self.bot.want = []                                 # nothing re-placed this pass
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})
        self.assertEqual(self.bot.venue.cancelled, [])     # dropped by the read, not cancelled

    def test_a_stray_is_cancelled_but_not_one_the_bot_touched_since_the_read(self):
        self.bot.want = []
        self.bot.venue.open_ids = {"stray", "mine"}
        self.bot.reads.read_once()
        self.bot._touched["mine"] = self.clk.t + 1         # cancelled after the read went out
        self.bot._loop_once()
        self.assertEqual(self.bot.venue.cancelled, ["stray"])


class OrderNotFound(Exception):
    """CCXT's, as the gateway re-raises it."""


class RateLimitExceeded(Exception):
    """CCXT's name, as the engine sees it."""


class GoneOrderTests(unittest.TestCase):
    """2026-12-13, Kraken: a post-only amend was refused and the order was
    gone; the bot amended and cancelled it again and again ("Unknown order")
    until MAX_ORDER_ERRORS_IN_A_ROW stopped it."""

    def setUp(self):
        self._live = se.LIVE_TRADING
        se.LIVE_TRADING = True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        old = se.MAX_ORDER_ERRORS_IN_A_ROW
        se.MAX_ORDER_ERRORS_IN_A_ROW = 10
        self.addCleanup(setattr, se, "MAX_ORDER_ERRORS_IN_A_ROW", old)
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.bot._loop_once()                           # bid + ask resting
        self.assertEqual(len(self.bot.live), 2)
        self.bid = self.bot.live["bid"].order_id

    def move(self, bid):
        self.bot.feed.ticker = SimpleNamespace(bid=bid, ask=bid + 2)

    def test_the_text_and_the_class_both_mean_gone(self):
        self.assertTrue(se.order_gone(OrderNotFound("x")))
        self.assertTrue(se.order_gone(RuntimeError("EOrder:Unknown order")))
        self.assertFalse(se.order_gone(RuntimeError("EOrder:Post only order")))

    def test_an_amend_on_a_gone_order_drops_it_and_waits_before_a_new_one(self):
        def edit(oid, side, price, units=None):
            raise OrderNotFound("EOrder:Unknown order")
        self.bot.venue.edit_limit = edit
        placed = len(self.bot.venue.placed)
        self.move(104.0)
        self.bot._loop_once()
        self.assertNotIn("bid", self.bot.live)
        self.assertEqual(getattr(self.bot, "errors_in_a_row", 0), 0)  # no error: a venue fact
        self.bot._loop_once()
        self.assertEqual(len(self.bot.venue.placed), placed)    # held: its fill comes first
        self.bot._gone_until = {}                               # GONE_HOLD_S later
        self.bot._loop_once()
        self.assertIn("bid", self.bot.live)
        self.assertGreater(len(self.bot.venue.placed), placed)

    def test_the_night_of_the_13th_no_longer_stops_the_bot(self):
        def edit(oid, side, price, units=None):
            if oid == self.bid:
                raise RuntimeError("EOrder:Post only order")
            return {"id": oid}

        def cancel(oid):
            if oid == self.bid:
                raise OrderNotFound("EOrder:Unknown order")
            return True
        self.bot.venue.edit_limit, self.bot.venue.cancel = edit, cancel
        for i in range(12):
            self.move(104.0 + i)
            self.bot._loop_once()
        self.assertIsNone(getattr(self.bot, "error_stop", None))
        self.assertNotIn(self.bid, [lv.order_id for lv in self.bot.live.values()])

    def test_cancelling_a_gone_order_is_done_not_failed(self):
        def cancel(oid):
            raise OrderNotFound("EOrder:Unknown order")
        self.bot.venue.cancel = cancel
        self.bot.want = []
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})
        self.assertEqual(self.bot.counters["errors"], 0)


import threading as _threading


class NonBlockingAmendTests(unittest.TestCase):
    """AMEND_NONBLOCKING (2026-12-13, Kraken from London: ~75 ms per amend
    reply, the second side waiting behind the first)."""

    def setUp(self):
        self._live, self._nb = se.LIVE_TRADING, se.AMEND_NONBLOCKING
        se.LIVE_TRADING, se.AMEND_NONBLOCKING = True, True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        self.addCleanup(setattr, se, "AMEND_NONBLOCKING", self._nb)
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.events = []
        self.bot._event = lambda action, **kw: self.events.append((action, kw))
        self.bot._loop_once()                           # bid + ask resting
        self.gate = _threading.Event()
        self.inflight = []
        self.addCleanup(self.gate.set)
        self.addCleanup(lambda: self.bot._amend_pool and self.bot._amend_pool.shutdown(wait=True))
        real = self.bot.venue.edit_limit

        def slow(oid, side, price, units=None):
            self.inflight.append(oid)
            self.gate.wait(5)
            return real(oid, side, price, units)
        self.bot.venue.edit_limit = slow

    def move(self, bid):
        self.bot.feed.ticker = SimpleNamespace(bid=bid, ask=bid + 2)

    def wait_replies(self, n):
        t0 = time.time()
        while self.bot._amend_replies.qsize() < n and time.time() - t0 < 5:
            time.sleep(0.005)

    def wait_inflight(self, n):
        t0 = time.time()
        while len(self.inflight) < n and time.time() - t0 < 5:
            time.sleep(0.005)

    def test_the_loop_does_not_wait_and_both_sides_go_at_once(self):
        self.move(104.0)
        t0 = time.time()
        self.bot._loop_once()
        self.assertLess(time.time() - t0, 0.5)          # the venue has not answered
        self.wait_inflight(2)
        self.assertEqual(len(self.inflight), 2)         # bid AND ask on their way together
        self.assertEqual(set(self.bot._amending), {"bid", "ask"})
        self.assertEqual(self.bot.live["bid"].price, 99.0)   # confirmed price until the reply
        self.gate.set()
        self.wait_replies(2)
        self.bot._loop_once()
        self.assertEqual(self.bot._amending, {})
        self.assertEqual(self.bot.live["bid"].price, 104.0)
        kw = next(k for a, k in self.events if a == "amend")
        self.assertEqual(kw["result"], "ok")
        self.assertIn("ms", kw)

    def test_one_amend_per_order_then_the_latest_price(self):
        self.move(104.0)
        self.bot._loop_once()
        self.wait_inflight(2)
        for bid in (105.0, 106.0, 107.0):                # moves while the reply is out
            self.move(bid)
            self.bot._loop_once()
        self.assertEqual(len(self.inflight), 2)          # no second amend of either order
        self.gate.set()
        self.wait_replies(2)
        self.bot._loop_once()                            # replies in: the latest goes now
        self.wait_inflight(4)
        self.wait_replies(2)
        self.bot._loop_once()
        self.assertEqual(self.bot.live["bid"].price, 107.0)
        self.assertEqual(len(self.inflight), 4)          # 104 then 107: never 105 / 106

    def test_a_gone_reply_drops_the_order(self):
        def gone(oid, side, price, units=None):
            raise OrderNotFound("EOrder:Unknown order")
        self.bot.venue.edit_limit = gone
        self.move(104.0)
        self.bot._loop_once()
        self.wait_replies(2)
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})
        self.assertTrue(self.bot.gone_held("bid"))
        self.assertEqual(getattr(self.bot, "errors_in_a_row", 0), 0)

    def test_a_refused_amend_cancels_and_the_next_pass_places_anew(self):
        def refuse(oid, side, price, units=None):
            raise RuntimeError("EOrder:Post only order")
        self.bot.venue.edit_limit = refuse
        bid_id = self.bot.live["bid"].order_id
        self.move(104.0)
        self.bot._loop_once()
        self.wait_replies(2)
        placed = len(self.bot.venue.placed)
        self.bot._loop_once()                            # replies: cancel, then place anew
        self.assertIn(bid_id, self.bot.venue.cancelled)
        self.assertEqual(self.bot.counters["errors"], 2)
        self.assertEqual([k["result"] for a, k in self.events if a == "amend"],
                         ["failed", "failed"])
        self.assertEqual(len(self.bot.venue.placed), placed + 2)
        self.assertEqual(self.bot.live["bid"].price, 104.0)

    def test_a_reply_after_the_order_was_cancelled_does_not_revive_it(self):
        self.move(104.0)
        self.bot._loop_once()
        self.wait_inflight(2)
        self.bot.want = []                               # pulled while the amends are out
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})
        self.gate.set()
        self.wait_replies(2)
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})
        self.assertIn("late", [k["result"] for a, k in self.events if a == "amend"])

    def test_the_exit_waits_for_the_amends_on_their_way(self):
        self.move(104.0)
        self.bot._loop_once()
        self.wait_inflight(2)
        _threading.Timer(0.05, self.gate.set).start()
        self.bot._finish_amends()
        self.assertEqual(self.bot._amending, {})
        self.assertEqual(self.bot.live["bid"].price, 104.0)


class RateLimitTests(unittest.TestCase):
    """2026-12-13 05:01, Kraken: "EOrder:Rate limit exceeded" x10 stopped the
    bot. Now: every order pulled, a RATE_LIMIT_PAUSE_S pause, no error."""

    def setUp(self):
        saved = (se.LIVE_TRADING, se.AMEND_NONBLOCKING, se.RATE_LIMIT_PAUSE_S,
                 se.MAX_ORDER_ERRORS_IN_A_ROW)
        self.addCleanup(lambda: (setattr(se, "LIVE_TRADING", saved[0]),
                                 setattr(se, "AMEND_NONBLOCKING", saved[1]),
                                 setattr(se, "RATE_LIMIT_PAUSE_S", saved[2]),
                                 setattr(se, "MAX_ORDER_ERRORS_IN_A_ROW", saved[3])))
        se.LIVE_TRADING, se.AMEND_NONBLOCKING = True, False
        se.RATE_LIMIT_PAUSE_S, se.MAX_ORDER_ERRORS_IN_A_ROW = 15.0, 3
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.events = []
        self.bot._event = lambda action, **kw: self.events.append((action, kw))
        self.bot._loop_once()                                # bid + ask resting
        self.assertEqual(len(self.bot.live), 2)

    def limit(self, *a, **k):
        raise RateLimitExceeded("kraken {\"error\":[\"EOrder:Rate limit exceeded\"]}")

    def test_a_refused_amend_pulls_everything_and_pauses(self):
        self.bot.venue.edit_limit = self.limit
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.bot._loop_once()
        self.assertEqual(self.bot.live, {})                  # both sides cancelled
        self.assertGreater(self.bot._rate_pause_until - time.time(), 14)
        self.assertEqual(getattr(self.bot, "errors_in_a_row", 0), 0)
        self.assertIsNone(getattr(self.bot, "error_stop", None))
        self.assertIn("rate_limit", [a for a, _ in self.events])
        placed = len(self.bot.venue.placed)
        for _ in range(5):                                   # paused: nothing goes out
            self.bot._loop_once()
        self.assertEqual(len(self.bot.venue.placed), placed)
        self.assertIn("rate limited", self.bot.gate_reason)

    def test_quoting_resumes_after_the_pause(self):
        self.bot.venue.edit_limit = self.limit
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.bot._loop_once()
        self.bot._rate_pause_until = time.time() - 0.01     # 15 s later
        self.bot._loop_once()
        self.assertIsNone(self.bot.gate_reason)
        self.assertEqual(len(self.bot.live), 2)

    def test_many_refusals_never_stop_the_bot(self):
        self.bot.venue.place_limit = self.limit
        self.bot.live.clear()
        for _ in range(10):
            self.bot._rate_pause_until = 0.0
            self.bot._loop_once()
        self.assertIsNone(getattr(self.bot, "error_stop", None))
        self.assertEqual(getattr(self.bot, "errors_in_a_row", 0), 0)

    def test_other_errors_still_count(self):
        def boom(*a, **k):
            raise RuntimeError("EGeneral:Internal error")
        self.bot.venue.place_limit = boom
        self.bot.live.clear()
        for _ in range(3):
            self.bot._loop_once()
        self.assertTrue(getattr(self.bot, "error_stop", None))

    def test_the_text_is_recognised(self):
        self.assertTrue(se.rate_limited("place bid: RateLimitExceeded: EOrder:Rate limit exceeded"))
        self.assertTrue(se.rate_limited(RateLimitExceeded("x")))
        self.assertFalse(se.rate_limited("EOrder:Post only order"))


class RateCounterTests(unittest.TestCase):
    """A model of Kraken's per-pair order-rate counter."""

    def test_points_decay_and_room(self):
        c = _Clock()
        rc = se.RateCounter(125, 2.34, reserve=10, clock=c)
        for _ in range(115):
            rc.add(1)
        self.assertFalse(rc.room(1))                     # 115 + 1 > 125 - 10
        self.assertAlmostEqual(rc.wait_s(1), 1 / 2.34, places=3)
        c.t += 1.0
        self.assertTrue(rc.room(1))
        c.t += 100
        self.assertEqual(rc.value(), 0.0)

    def test_cancel_penalty_by_age(self):
        rc = se.RateCounter(125, 2.34)
        self.assertEqual(rc.cancel_points(1.0), 8)
        self.assertEqual(rc.cancel_points(12.0), 5)
        self.assertEqual(rc.cancel_points(60.0), 2)
        self.assertEqual(rc.cancel_points(400.0), 0)
        self.assertEqual(rc.cancel_points(None), 0)

    def test_off_when_max_is_0(self):
        rc = se.RateCounter(0, 2.34)
        for _ in range(1000):
            rc.add(1)
        self.assertTrue(rc.room(1))

    def test_the_5am_replay_crosses_125_just_before_krakens_refusal(self):
        # 87 ops in 12 s, 3 cancels of young orders: the fitted model
        c = _Clock()
        rc = se.RateCounter(125, 2.34, clock=c)
        rc._v = 60.0
        for i in range(84):
            c.t += 12 / 87
            rc.add(1)
        for _ in range(3):
            c.t += 12 / 87
            rc.add(rc.cancel_points(2.0))
        self.assertGreater(rc.value(), 125)


class RateCounterEngineTests(unittest.TestCase):
    def setUp(self):
        saved = (se.LIVE_TRADING, se.AMEND_NONBLOCKING, se.ORDER_OPS_PER_S)
        self.addCleanup(lambda: (setattr(se, "LIVE_TRADING", saved[0]),
                                 setattr(se, "AMEND_NONBLOCKING", saved[1]),
                                 setattr(se, "ORDER_OPS_PER_S", saved[2])))
        se.LIVE_TRADING, se.AMEND_NONBLOCKING, se.ORDER_OPS_PER_S = True, False, 1000
        self.bot = Maker()
        self.clock = _Clock()
        self.bot.rate_counter = se.RateCounter(20, 2.0, reserve=2, clock=self.clock)
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.bot._event = lambda action, **kw: None
        self.bot._loop_once()                            # 2 places: 2 points

    def move(self, bid):
        self.bot.feed.ticker = SimpleNamespace(bid=bid, ask=bid + 2)

    def test_amends_wait_when_the_counter_is_full_and_go_once_it_drains(self):
        self.assertAlmostEqual(self.bot.rate_counter.value(), 2.0)
        bid = 100.0
        for _ in range(12):                              # 2 amends a pass, no time passing
            bid += 1
            self.move(bid)
            self.bot._loop_once()
        rc = self.bot.rate_counter
        self.assertLessEqual(rc.value(), 18.0)           # never past max - reserve
        self.assertGreater(rc.waits, 0)
        self.assertLess(self.bot.live["bid"].price, bid)       # held at an older price
        self.assertEqual(len(self.bot.live), 2)          # resting orders kept
        self.clock.t += 10                               # drained
        self.bot._loop_once()
        self.assertEqual(self.bot.live["bid"].price, bid)

    def test_a_young_cancel_costs_its_penalty(self):
        before = self.bot.rate_counter.value()
        self.bot._cancel(self.bot.live["bid"], "test")
        self.assertAlmostEqual(self.bot.rate_counter.value() - before, 8.0)

    def test_a_venue_refusal_fills_the_counter(self):
        self.bot.rate_limit_hit("EOrder:Rate limit exceeded")
        self.assertGreaterEqual(self.bot.rate_counter.value(), 20)


class SigtermTest(unittest.TestCase):
    def test_sigterm_is_the_clean_stop(self):
        bot = Maker()
        bot._shutdown = False
        bot._on_sigterm()
        self.assertTrue(bot._shutdown)
        self.assertTrue(bot._wake.is_set())


class VenueTimesTest(unittest.TestCase):
    def test_krakens_time_in_and_time_out(self):
        res = {"id": "O1", "info": {"time_in": "2025-05-14T13:54:10.840342Z",
                                    "time_out": "2025-05-14T13:54:10.855046Z"}}
        vt = se.venue_times(res)
        self.assertAlmostEqual(vt["venue_ms"], 14.70, places=2)
        self.assertAlmostEqual(vt["venue_in"], 1747230850.840342, places=5)
        self.assertEqual(se.venue_times({"id": "O1"}), {})
        self.assertEqual(se.venue_times(None), {})


class OrderTimingTest(unittest.TestCase):
    def setUp(self):
        self._live = se.LIVE_TRADING
        se.LIVE_TRADING = True
        self.addCleanup(setattr, se, "LIVE_TRADING", self._live)
        self.bot = Maker()
        self.bot.venue = FakeVenue()
        self.bot.feed = FakeFeed()
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=100.0)
        self.events = []
        self.bot._event = lambda action, **kw: self.events.append((action, kw))

    def test_place_and_amend_carry_round_trip_wake_and_price_age(self):
        self.bot.price_age_s = lambda: 0.2
        self.bot._wake_t = time.time() - 0.05
        self.bot._loop_once()
        self.bot.feed.ticker = SimpleNamespace(bid=104.0, ask=106.0)
        self.bot._wake_t = time.time() - 0.05
        self.bot._loop_once()
        for action in ("place", "amend"):
            kw = next(k for a, k in self.events if a == action)
            self.assertIn("ms", kw)
            self.assertGreaterEqual(kw["wake_ms"], 50.0)
            self.assertEqual(kw["src_age_ms"], 200.0)

    def test_a_timed_poll_has_no_wake_ms(self):
        self.bot._wake_t = None
        self.bot._loop_once()
        kw = next(k for a, k in self.events if a == "place")
        self.assertIn("ms", kw)
        self.assertNotIn("wake_ms", kw)
        self.assertNotIn("src_age_ms", kw)


class SpotBalanceFloorTest(unittest.TestCase):
    """Kraken, 2026-12-12: 0.0009999973 BTC read as 0.001 had every 0.001
    exit refused for insufficient funds. The balance is floored to 1e-8."""

    def test_the_spot_position_never_exceeds_the_holding(self):
        from types import SimpleNamespace as NS
        from atjte.engines.arb.venue import Venue
        class V(Venue):
            exchange = None                        # a plain attribute here
        v = V.__new__(V)
        v.base, v.quote, v.base_inventory, v.position_base = "BTC", "USDC", 0.0, 0.0
        for held, want in ((0.0009999973, 0.00099999), (0.001, 0.001), (0.00100000999, 0.001),
                           (0.0, 0.0)):
            v.exchange = NS(fetch_balance=lambda h=held: {"total": {"BTC": h}, "free": {"BTC": h}})
            v._read_spot_position()
            self.assertAlmostEqual(v.position_units, want, places=12)
            self.assertLessEqual(v.position_units, held)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class HaltOnFeeTest(unittest.TestCase):
    """HALT_ON_FEE: a fill that paid a commission stops all trading; a
    rebate, a zero fee, or the setting off do not."""

    def fill(self, tid, fee, ccy="EUR", liq="maker"):
        return SimpleNamespace(symbol=se.SYMBOL_VENUE, trade_id=tid, side=OrderSide.BUY,
                               amount=1.0, price=100.0, order_id="x", fee=fee, fee_currency=ccy,
                               taker_or_maker=liq, timestamp=datetime.now(timezone.utc))

    setUp_loop = LoopTests.setUp
    turn = LoopTests.turn

    def setUp(self):
        self.setUp_loop()
        self.bot.start_ts = time.time() - 5
        self.addCleanup(setattr, se, "HALT_ON_FEE", se.HALT_ON_FEE)
        se.HALT_ON_FEE = True

    def test_a_commission_halts_everything(self):
        self.turn()
        self.assertTrue(self.bot.live)
        self.bot._book_fill(self.fill("t0", 0.0))           # no commission
        self.bot._book_fill(self.fill("t1", -0.01))         # a rebate
        self.assertIsNone(self.bot.trading_disabled)
        self.bot._book_fill(self.fill("t2", 0.02, "OKB"))   # paid, in a third coin
        self.assertIn("commission", self.bot.trading_disabled)
        self.assertEqual(self.bot.live, {})                 # every order pulled
        n = len(self.bot.venue.placed)
        self.turn()
        self.assertEqual(len(self.bot.venue.placed), n)     # nothing sent again

    def test_a_taker_fill_with_no_fee_reported_counts_as_paid(self):
        self.bot._book_fill(self.fill("t3", None, "", "taker"))
        self.assertIn("taker", self.bot.trading_disabled)

    def test_off_by_default(self):
        se.HALT_ON_FEE = False
        self.bot._book_fill(self.fill("t4", 0.5))
        self.assertIsNone(self.bot.trading_disabled)


class DrawdownTest(unittest.TestCase):
    """MAX_DAILY_DRAWDOWN_USD: the day's PnL that far below its held high
    halts trading; a one-read blip neither raises the high nor trips it."""

    setUp_loop = LoopTests.setUp
    turn = LoopTests.turn

    def setUp(self):
        self.setUp_loop()
        self.bot.start_ts = time.time() - 5
        for k in ("MAX_DAILY_DRAWDOWN_USD", "LOSS_CONFIRM_S"):
            self.addCleanup(setattr, se, k, getattr(se, k))
        se.MAX_DAILY_DRAWDOWN_USD, se.LOSS_CONFIRM_S = "1%", 5.0
        self.bot.book.capital = 10_000.0                       # 1 % = 100
        self.bot._save_book = lambda: None

    def feed(self, pnls, t0=1000.0):
        out = False
        for i, p in enumerate(pnls):
            out = self.bot._check_drawdown(p, t0 + i)
        return out

    def test_a_held_drop_from_the_high_halts(self):
        self.assertFalse(self.feed([50.0] * 7 + [-49.0] * 6))   # 99 below the high
        self.assertEqual(self.bot.book.peak, 50.0)
        self.assertTrue(self.feed([-51.0] * 6, t0=1013.0))      # 101 below it
        self.assertIn("daily drawdown", self.bot.trading_disabled)
        self.assertIn("daily drawdown", self.bot.book.halted)

    def test_a_blip_does_not_count(self):
        self.assertFalse(self.feed([0.0, 0.0, 500.0, 0.0, 0.0, 0.0, 0.0, -150.0, 0.0, 0.0]))
        self.assertEqual(self.bot.book.peak, 0.0)
        self.assertIsNone(self.bot.trading_disabled)

    def test_the_day_start_is_a_high(self):
        self.assertTrue(self.feed([-101.0] * 7))

    def test_a_halted_book_halts_again_after_a_restart(self):
        self.bot.book.halted = "daily drawdown 120.00 from the day's high 0.00 reached ..."
        self.assertTrue(self.bot._check_drawdown(0.0, 1000.0))
        self.assertIsNotNone(self.bot.trading_disabled)

    def test_limits(self):
        from atjte.engines.single.logic import drawdown_limit
        self.assertEqual(drawdown_limit("1%", 250_000), 2500.0)
        self.assertIsNone(drawdown_limit("1%", None))
        self.assertEqual(drawdown_limit(300, None), 300.0)
        self.assertIsNone(drawdown_limit(None, 1e6))


class RiskZoneTest(unittest.TestCase):
    def test_risk_tz_setting(self):
        from zoneinfo import ZoneInfo
        with mock.patch.object(se, "_cfg", lambda k: "Europe/Prague" if k == "RISK_TZ" else None):
            name, tz = se._risk_zone()
        self.assertEqual(name, "Europe/Prague")
        self.assertEqual(tz, ZoneInfo("Europe/Prague"))


class UnseenPositionTest(unittest.TestCase):
    """A position change no fill was booked for (fills missed while down)
    is booked at the mid: the day's PnL does not move by its notional."""

    setUp_loop = LoopTests.setUp
    turn = LoopTests.turn

    def setUp(self):
        self.setUp_loop()
        self.bot._save_book = lambda: None

    def pnl(self):
        return self.bot._day_totals()[0]

    def test_a_read_with_no_fill_moves_no_pnl(self):
        mid = self.bot.mid()
        before = self.pnl()
        self.bot._keep_position(self.bot.pos_units + 5.0, False)   # 5 units nobody booked
        self.bot._roll_day(time.time())
        self.assertAlmostEqual(self.pnl(), before, places=9)
        self.assertEqual(self.bot._unseen_pos, 0.0)
        self.assertAlmostEqual(self.bot.book.cash, -5.0 * mid)

    def test_a_change_while_down_is_booked_after_the_load(self):
        se.BOOK_FILE.write_text(json.dumps({"position_units": 2.0, "day_book": {
            "day": se._day(), "pos0": 2.0, "mid0": 100.0, "cash": 0.0}}), encoding="utf-8")
        self.addCleanup(se.BOOK_FILE.unlink, missing_ok=True)
        self.bot.pos_units = 7.0                                    # the venue now: +5 while down
        self.bot._load_book()
        self.assertEqual(self.bot._unseen_pos, 5.0)
        self.bot._roll_day(time.time())
        mid = self.bot.mid()
        self.assertAlmostEqual(self.pnl(), 2.0 * (mid - 100.0), places=9)   # only the held 2 moved

    def test_no_start_yet_drops_it(self):
        self.bot.book = DayBook(day=se._day(), pos0=0.0, mid0=None)
        self.bot._unseen_pos = 3.0
        self.bot._book_unseen(100.0)
        self.assertEqual(self.bot._unseen_pos, 0.0)
        self.assertEqual(self.bot.book.cash, 0.0)
