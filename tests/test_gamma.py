"""The gamma engine (``atjte.engines.gamma``): its pure logic, its settings,
and the bot end to end over fake gateway clients — an ATM call bought on a
buy-the-basis level, hedged to the band on the fill, sold on the exit
level; dry run; the expiry close-out; the reconcile."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from atjte.clients.base import (Order, OrderSide, OrderStatus, OrderType, Position,
                                PositionSide, Ticker, Trade)
from atjte.engines.common import options as O
from atjte.engines.gamma import config as C
from atjte.engines.gamma import gamma_bot as G
from atjte.engines.gamma import logic as L

FUT = "GC/USD:USD-270224"
PREFIX = "GC/USD:USD-270126"
EXPIRY_MS = int(datetime(2027, 1, 26, tzinfo=timezone.utc).timestamp() * 1000)
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc).timestamp()
PROJECT = {"ENGINE": "gamma", "EXCHANGE_ID": "ibkr", "SIGNAL_SYMBOL": FUT,
           "OPTION_PREFIX": PREFIX, "SYMBOL_MT5": "XAUUSD", "MT5_MAGIC": 77100}
STRATEGY = {"LIVE_TRADING": True, "CARRY_ANNUAL_PCT": 4.2, "CONVERGENCE_DATE": "2027-02-01",
            "BB_PERIOD_MIN": 60, "MAX_LONG_CONTRACTS": 1, "MAX_SHORT_CONTRACTS": 1,
            "SIGNAL_WINDOW_S": 30.0, "OPT_QUOTE_WAIT_S": 0.0, "BB_EXIT_HOLD_DISTANCE": None,
            "MAX_DAILY_LOSS_USD": 5000.0, "MAX_DAILY_VOLUME_USD": 5_000_000.0}


def _markets() -> dict:
    mk = {FUT: {"symbol": FUT, "future": True, "option": False, "expiry": EXPIRY_MS,
                "contractSize": 100.0, "precision": {"price": 0.1},
                "info": {"contractMonth": "202702"}}}
    for k in (3700.0, 3725.0, 3750.0):
        for right in ("call", "put"):
            s = f"{PREFIX}-{int(k)}-{right[0].upper()}"
            mk[s] = {"symbol": s, "option": True, "future": False, "strike": k,
                     "optionType": right, "expiry": EXPIRY_MS, "contractSize": 100.0,
                     "precision": {"price": 0.1}}
    return mk


class FakeX:
    def __init__(self):
        self.markets = _markets()

    def market(self, s):
        return self.markets[s]


class FakeFeed:
    def __init__(self, world, symbol, on_fill):
        self.world, self.symbol, self.on_fill = world, symbol, on_fill
        self.public_ok = True
        self.ticker_age_s = 0.0

    def get_ticker(self):
        q = self.world.quotes.get(self.symbol)
        return None if q is None else Ticker("ibkr", self.symbol, q[0], q[1])


class FakeIbkr:
    def __init__(self, world, symbol, readonly):
        self.world, self.symbol, self.readonly = world, symbol, readonly
        self._x = FakeX()
        self.feed = None

    def make_feed(self, *, on_fill, on_ticker=None):
        self.feed = FakeFeed(self.world, self.symbol, on_fill)
        return self.feed

    def place_order(self, symbol, side, amount, order_type, price=None, params=None):
        assert not self.readonly
        self.world.orders.append(("place", symbol, side.value, amount, price,
                                  dict(params or {})))
        return Order("ibkr", f"o{len(self.world.orders)}", symbol, side, order_type, amount,
                     price)

    def modify_order(self, order_id, symbol=None, price=None, amount=None):
        self.world.orders.append(("amend", order_id, price, amount))

    def cancel_order(self, order_id, symbol=None):
        self.world.orders.append(("cancel", order_id))
        return True

    def get_positions(self, symbol=None):
        return [Position("ibkr", s, PositionSide.LONG, q, 100.0)
                for s, q in self.world.option_positions.items() if q]

    def disconnect(self):
        pass


class FakeMT5:
    ready = True

    def __init__(self, world):
        self.world = world

    def get_ticker(self, symbol):
        return Ticker("mt5", symbol, self.world.xau - 0.1, self.world.xau + 0.1)

    def get_symbol_specs(self, symbol):
        return {"contract_size": 100.0, "volume_step": 0.01, "volume_min": 0.01,
                "volume_max": 50.0}

    def get_positions(self, symbol=None):
        out = []
        if self.world.hedge_lots:
            side = PositionSide.LONG if self.world.hedge_lots > 0 else PositionSide.SHORT
            out.append(Position("mt5", "XAUUSD", side, abs(self.world.hedge_lots), 3700.0,
                                position_id="t1", raw={"magic": 77100}))
        out.append(Position("mt5", "XAUUSD", PositionSide.LONG, 9.0, 3700.0,
                            position_id="other", raw={"magic": 5}))        # not ours
        return out

    def place_order(self, symbol, side, amount, order_type, price=None, **kw):
        assert kw.get("magic") == 77100
        self.world.hedges.append((side.value, amount, kw.get("position")))
        self.world.hedge_lots = round(self.world.hedge_lots
                                      + (amount if side == OrderSide.BUY else -amount), 8)
        return Order("mt5", "h1", symbol, side, order_type, amount, None, filled=amount,
                     status=OrderStatus.FILLED, raw={"price": self.world.xau})

    def disconnect(self):
        pass


class World:
    def __init__(self):
        self.quotes = {FUT: (3727.9, 3728.1)}
        self.xau = 3700.0
        self.orders, self.hedges = [], []
        self.option_positions = {}
        self.hedge_lots = 0.0
        self.clients = {}


def _bot(tmp: Path, world: World, **strategy) -> G.GammaBot:
    sdir = tmp / "proj" / "strategies" / "gamma_scalp_bot"
    sdir.mkdir(parents=True)
    cfg = C.Settings(PROJECT, {**STRATEGY, **strategy}, strategy_dir=sdir)
    clock = {"t": NOW}

    def ibkr(symbol, *, readonly, client_name, opts, log):
        c = FakeIbkr(world, symbol, readonly)
        world.clients[symbol] = c
        return c

    def mt5(**kw):
        return FakeMT5(world)

    bot = G.GammaBot(cfg, ibkr_factory=ibkr, mt5_factory=mt5, clock=lambda: clock["t"])
    bot._clock = clock
    return bot


def _seed(bot: G.GammaBot, mean=30.0, std=1.0, last=None, last_s=40):
    """A full band window at mean ± std, its last ``last_s`` seconds at ``last``."""
    n = bot.samples.per_window
    t0 = NOW - n
    for i in range(n):
        ts = t0 + i
        v = mean + (std if i % 2 else -std)
        if last is not None and ts >= NOW - last_s:
            v = last
        bot.samples.add(ts, v)
    bot._t["sample"] = NOW


class LogicTest(unittest.TestCase):

    def test_option_book_average_cost(self):
        leg = L.Leg("s", "call", 3700.0, 0.0, 100.0)
        L.book_fill(leg, "buy", 1, 120.0, ts=5.0)
        L.book_fill(leg, "buy", 1, 130.0)
        self.assertEqual((leg.contracts, leg.avg_price, leg.opened_ts), (2, 125.0, 5.0))
        self.assertAlmostEqual(L.book_fill(leg, "sell", 1, 135.0), 1000.0)
        L.book_fill(leg, "sell", 5, 100.0)          # more than held: down to zero
        self.assertEqual((leg.contracts, leg.avg_price), (0.0, 0.0))
        self.assertEqual(L.basis_position([L.Leg("c", "call", 1, 0, 100, contracts=2),
                                           L.Leg("p", "put", 1, 0, 100, contracts=1)]), 1)

    def test_hedge_book(self):
        h = L.HedgeBook()
        h.fill(-50, 3700.0)
        h.fill(-50, 3710.0)
        self.assertEqual((h.oz, h.avg), (-100.0, 3705.0))
        self.assertAlmostEqual(h.fill(30, 3695.0), 300.0)          # short covered lower
        self.assertAlmostEqual(h.unrealized(3700.0), -70 * -5.0)
        h.fill(100, 3700.0)                                        # through zero
        self.assertEqual((h.oz, h.avg), (30.0, 3700.0))

    def test_hedge_lots_only_outside_the_band(self):
        self.assertEqual(L.hedge_lots(9.9, 10, 100, 0.01, 0.01), 0.0)
        self.assertEqual(L.hedge_lots(52.3, 10, 100, 0.01, 0.01), -0.52)
        self.assertEqual(L.hedge_lots(-15.0, 10, 100, 0.01, 0.01), 0.15)
        self.assertEqual(L.hedge_lots(-16.0, 10, 100, 0.1, 0.1), 0.2)   # nearest step

    def test_option_delta_needs_a_volatility(self):
        leg = L.Leg("s", "call", 3700.0, NOW + 0.17 * O.SECONDS_PER_YEAR, 100.0, contracts=2)
        self.assertIsNone(L.option_delta_oz([leg], 3700.0, NOW, 0.04))
        d = L.option_delta_oz([leg], 3700.0, NOW, 0.04, iv_default=0.2)
        self.assertAlmostEqual(d, 200 * O.black76(3700, 3700, 0.17, 0.2, 0.04, "c").delta,
                               places=3)

    def test_work_price_walks_to_the_far_touch(self):
        p = [L.work_price("buy", 100.0, 102.0, 0.1, t, 3.0, 30.0) for t in (0, 2.9, 3, 15, 30)]
        self.assertEqual(p, [101.0, 101.0, 101.1, 101.5, 102.0])
        s = [L.work_price("sell", 100.0, 102.0, 0.1, t, 3.0, 30.0) for t in (0, 3, 30, 99)]
        self.assertEqual(s, [101.0, 100.9, 100.0, 100.0])

    def test_samples_window_and_seed(self):
        s = L.SpreadSamples(1.0, 10.0)
        for i in range(30):
            s.add(1000.0 + i, float(i))
        self.assertIsNone(s.window(1030.0))
        n = s.seed([[970.0 + i, -1.0] for i in range(30)] + [[1005.0, 99.0]], 1030.0)
        self.assertEqual(n, 30)                    # an overlapping row is not taken
        self.assertEqual(len(s.window(1030.0)), 60)
        self.assertAlmostEqual(s.average(1029.0), sum(range(19, 30)) / 11)


class SettingsTest(unittest.TestCase):

    def test_identity_and_validation(self):
        cfg = C.Settings(PROJECT, STRATEGY)
        self.assertEqual(cfg.SIGNAL_SYMBOL, FUT)
        C.Settings(PROJECT, {**STRATEGY, "MAX_LONG_CONTRACTS": 2, "MAX_SHORT_CONTRACTS": 2,
                             "BB_ENTRY_LADDER": [(0.5, 1.0), (1.0, 1.5)]})       # whole slices
        self.assertIn("BB_PERIOD_MIN", cfg.overrides)
        for bad in ({"MT5_MAGIC": 0}, {"EXCHANGE_ID": "okx"}, {"OPTION_PREFIX": ""}):
            with self.assertRaises(C.SettingsError, msg=bad):
                C.Settings({**PROJECT, **bad}, STRATEGY)
        for bad in ({"CARRY_ANNUAL_PCT": None}, {"BB_ENTRY_LADDER": [(0.5, 1.0)]},
                    {"DELTA_BAND_OZ": 0}, {"OPT_CLOSE_DAYS": 9, "OPT_NO_ENTRY_DAYS": 7},
                    {"BB_ENTRY_LADDER": [(0.5, 1.0), (1.0, 1.5)]},      # cap 1: half slices
                    {"MAX_LONG_CONTRACTS": 3, "BB_EXIT_LADDER": [(0.5, 1.0), (1.0, 0.0)]},
                    {"MAX_DAILY_LOSS_USD": None}, {"MAX_DAILY_VOLUME_USD": 0}):
            with self.assertRaises(C.SettingsError, msg=bad):
                C.Settings(PROJECT, {**STRATEGY, **bad})

    def test_the_project_template_has_the_identity(self):
        from atjte.templates import IDENTITY_NAMES, project_settings_template
        text = project_settings_template("gamma").read_text(encoding="utf-8")
        for n in IDENTITY_NAMES["gamma"]:
            self.assertIn(f"\n{n} = ", text)


class BotTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.w = World()

    def tearDown(self):
        self._tmp.cleanup()

    def _cycle_to_long(self, bot):
        """Spread 28 (under the 29 entry), the ATM call quoted at 123/124."""
        bot.start()
        _seed(bot, last=28.0)
        self.w.quotes[FUT] = (3727.9, 3728.1)                     # spread 28.0
        call = f"{PREFIX}-3725-C"
        self.w.quotes[call] = (123.0, 124.0)
        bot.step()
        return call

    def test_a_long_basis_level_buys_the_atm_call_and_the_fill_is_hedged(self):
        bot = _bot(self.tmp, self.w)
        call = self._cycle_to_long(bot)
        place = [o for o in self.w.orders if o[0] == "place"]
        self.assertEqual(place, [("place", call, "buy", 1.0, 123.5, {"reduceOnly": False})])
        self.assertFalse(self.w.clients[call].readonly)
        self.assertTrue(self.w.clients[FUT].readonly)              # the future: read-only
        # two re-price steps on, the order is a tick nearer the ask
        bot._clock["t"] += 6.0
        bot.step()
        self.assertEqual(self.w.orders[-1][0], "amend")
        # the fill: booked, then hedged to the band at once
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.6, fee=2.5))
        bot.step()
        leg = bot.book[call]
        self.assertEqual((leg.contracts, leg.avg_price), (1.0, 123.6))
        self.assertIsNotNone(leg.iv)
        self.assertAlmostEqual(leg.iv, O.implied_vol(123.5, 3728.0, 3725.0,
                                                     O.years_to(leg.expiry_ts, bot._clock["t"]),
                                                     0.04, "call"), places=6)
        self.assertEqual(len(self.w.hedges), 1)
        side, lots, pos = self.w.hedges[0]
        delta_oz = L.option_delta_oz([leg], 3728.0, bot._clock["t"], 0.04)
        self.assertEqual((side, pos), ("sell", None))
        self.assertAlmostEqual(lots, round(delta_oz / 100.0, 2))
        self.assertLessEqual(abs(bot.net_delta), 10.0)
        self.assertIsNone(bot.working)                             # done: fully filled
        # the same fill again, now with its fee: the fee only
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.6, fee=3.0))
        bot.step()
        self.assertEqual((leg.contracts, leg.fees_usd), (1.0, 3.0))
        bot._t["state"] = 0.0                                     # written once a second
        bot._write_state(bot._clock["t"])
        state = json.loads((bot.dir / "bot_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["options"]["legs"][0]["symbol"], call)
        self.assertLess(state["theta_usd_day"], 0)
        rows = (bot.dir / "report" / "gamma_trades.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(r)["kind"] for r in rows], ["option", "hedge"])

        # the exit level: the spread up through mean + 1 sigma — the call is sold
        self.w.quotes[FUT] = (3731.4, 3731.6)                       # spread 31.5
        for i in range(40):
            bot._clock["t"] += 1.0
            bot.samples.add(bot._clock["t"], 31.5)
        bot._t["sample"] = bot._clock["t"]
        self.w.quotes[call] = (125.0, 126.0)
        bot.step()
        sells = [o for o in self.w.orders if o[0] == "place" and o[2] == "sell"]
        self.assertEqual(sells, [("place", call, "sell", 1.0, 125.5, {"reduceOnly": True})])
        bot._on_fill(call, Trade("ibkr", "x2", call, OrderSide.SELL, 1.0, 125.5))
        bot.step()
        self.assertNotIn(call, bot.book)                            # flat: the leg is gone
        self.assertEqual(self.w.hedge_lots, 0.0)                    # and so is its hedge
        self.assertEqual(self.w.hedges[-1][2], "t1")                # closed by ticket

    def test_dry_run_sends_nothing(self):
        bot = _bot(self.tmp, self.w, LIVE_TRADING=False)
        self._cycle_to_long(bot)
        self.assertEqual(self.w.orders, [])
        self.assertEqual(self.w.hedges, [])

    def test_a_wide_option_is_not_entered(self):
        bot = _bot(self.tmp, self.w, OPT_MAX_SPREAD=0.5)
        self._cycle_to_long(bot)
        self.assertEqual([o for o in self.w.orders if o[0] == "place"], [])

    def test_a_level_no_longer_crossed_cancels_the_entry(self):
        bot = _bot(self.tmp, self.w)
        self._cycle_to_long(bot)
        self.w.quotes[FUT] = (3729.9, 3730.1)                       # spread back to 30
        bot._clock["t"] += 1.0
        bot.step()
        self.assertEqual(self.w.orders[-1][0], "cancel")
        bot.step()
        self.assertIsNone(bot.working)

    def test_inside_the_close_days_every_leg_is_sold(self):
        bot = _bot(self.tmp, self.w)
        call = self._cycle_to_long(bot)
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.5))
        bot.step()
        bot._clock["t"] = EXPIRY_MS / 1000.0 - 86400.0              # a day before expiry
        self.w.quotes[call] = (40.0, 41.0)
        for _ in range(3):
            bot._clock["t"] += 1.0
            bot.step()
        sells = [o for o in self.w.orders if o[0] == "place" and o[2] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(bot.working.purpose, "expiry")

    def test_the_gateways_position_wins_the_reconcile(self):
        call = f"{PREFIX}-3700-C"
        self.w.option_positions[call] = 2.0
        bot = _bot(self.tmp, self.w)
        bot.start()
        self.assertEqual(bot.book[call].contracts, 2.0)
        self.assertIn(call, bot.legs)
        self.w.option_positions[call] = -1.0                        # short: not ours
        bot._reconcile(force=True)
        self.assertIn("SHORT", bot.halted)

    def test_dry_run_needs_no_daily_limits(self):
        C.Settings(PROJECT, {**STRATEGY, "LIVE_TRADING": False, "MAX_DAILY_LOSS_USD": None,
                             "MAX_DAILY_VOLUME_USD": None})

    def test_the_daily_loss_limit_stops_entries_not_the_hedge(self):
        bot = _bot(self.tmp, self.w, MAX_DAILY_LOSS_USD=500.0)
        call = self._cycle_to_long(bot)
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.5))
        bot.step()
        self.assertEqual(bot.day["date"], "2026-11-24")
        self.assertIsNone(bot.day["stopped"])
        self.assertGreater(bot.day["volume_usd"], 0)        # the option + its hedge
        self.w.quotes[call] = (110.0, 111.0)                # -1,300 USD on the call
        bot.step()
        self.assertIn("MAX_DAILY_LOSS_USD", bot.day["stopped"])
        self.assertIsNone(bot._choose_action(bot._clock["t"]))   # no entry
        hedges = len(self.w.hedges)
        self.w.quotes[FUT] = (3849.9, 3850.1)               # +122: still re-hedged
        self.w.quotes[call] = (179.0, 181.0)
        bot._clock["t"] += 2.0
        bot.step()
        self.assertGreater(len(self.w.hedges), hedges)
        bot._clock["t"] += 86400.0                          # the next UTC day
        bot.step()
        self.assertIsNone(bot.day["stopped"])

    def test_the_daily_volume_cap_stops_entries(self):
        bot = _bot(self.tmp, self.w, MAX_DAILY_VOLUME_USD=100_000.0)
        call = self._cycle_to_long(bot)
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.5))
        bot.step()                                          # 1 x 100 oz x 3728 = 372,800
        self.assertIn("MAX_DAILY_VOLUME_USD", bot.day["stopped"])

    def test_state_survives_a_restart(self):
        bot = _bot(self.tmp, self.w)
        call = self._cycle_to_long(bot)
        bot._on_fill(call, Trade("ibkr", "x1", call, OrderSide.BUY, 1.0, 123.5))
        bot.step()
        self.w.option_positions[call] = 1.0
        cfg = bot.cfg
        again = G.GammaBot(cfg, ibkr_factory=lambda s, **k: FakeIbkr(self.w, s, k["readonly"]),
                           mt5_factory=lambda **k: FakeMT5(self.w), clock=lambda: NOW)
        again.start()
        self.assertEqual(again.book[call].avg_price, 123.5)
        self.assertIn("x1", again._seen_fills)


if __name__ == "__main__":
    unittest.main(verbosity=2)
