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
import unittest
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

    def __init__(self, can_amend=True):
        self.can_amend = can_amend
        self.order_transport_ready = True
        self.placed, self.amended, self.cancelled = [], [], []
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
        self.assertTrue(self.bot.book.halted)
        self.assertEqual([p[0] for p in self.bot.venue.placed], ["sell"])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
