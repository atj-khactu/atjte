"""The GAMMA engine: long gold options on the futures bot's signal,
delta-hedged on MT5 (``ENGINE = 'gamma'``; strategy type
``atjte.strategy_types.gamma.gamma_scalp_bot``).

What it does, every pass (``LOOP_S``):

1. **Prices.** The future (``SIGNAL_SYMBOL``, e.g. GCG7) on a READ-ONLY
   lease of the IBKR gateway that trades the options; the MT5 symbol on the
   signal's MT5 gateway (read-only) and the hedge's; each held or working
   option on its own TRADING lease (one lease per contract: a gateway lease
   names one symbol).
2. **Signal.** spread = future mid − ``HEDGE_RATIO`` × MT5 mid, sampled
   once a second into the same 240-minute window the Bollinger fair-basis
   futures bot keeps (seeded from its ``spread_1s.json`` with
   ``SIGNAL_SEED_DIR``), its σ-ladder for the signed position (calls = long
   the basis, puts = short), filtered by the fair basis exactly as that bot
   is (:mod:`atjte.engines.common.bollinger_signal`). A level acts once the
   live spread AND its ``SIGNAL_WINDOW_S`` average are through it.
3. **Options.** A long-basis entry BUYS the ATM call of ``OPTION_PREFIX``'s
   expiry (the strike nearest the future), a short-basis entry the ATM put;
   an exit SELLS what is held (the newest leg first). One option order works
   at a time: at the mid, stepped toward the far touch every
   ``OPT_REPRICE_S``, crossing from ``OPT_MAX_WAIT_S``; an entry is placed
   only while the option's bid-ask is within ``OPT_MAX_SPREAD``, and a
   working order whose level is no longer crossed is cancelled.
4. **Hedge.** net = Σ option delta (Black-76 at each leg's implied vol, oz of
   the future) × ``HEDGE_RATIO`` + the MT5 hedge (oz, this magic). Outside
   ``DELTA_BAND_OZ`` the hedge trades it back to zero (whole lot steps,
   ``send_split``; a reduction closes this magic's own tickets first, so a
   hedging account never stacks both sides). ``MAX_HEDGE_FAILURES`` in a
   row HALT the bot.
5. **Expiry.** No entries within ``OPT_NO_ENTRY_DAYS``; from
   ``OPT_CLOSE_DAYS`` every leg is sold whatever the signal says — an OG
   option left to expire would be exercised into the future.

The option book is the fills (``position_state.json``), checked against
the gateway's positions every ``RECONCILE_S`` (the gateway's count wins).
``LIVE_TRADING = False`` runs everything but sends nothing.
``bot_state.json`` is the heartbeat (the Greeks, the net delta, the PnL
split, realized vs implied volatility); ``report/gamma_trades.jsonl`` logs
every option fill and hedge.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from atjte.clients.base import OrderSide, OrderType, PositionSide, Trade
from atjte.engines.common import bollinger_signal as BS
from atjte.engines.common import options as O
from atjte.engines.common.delivery import first_delivery_day
from atjte.engines.common.hedge_orders import mt5_comment, send_split
from atjte.reporting import atomic_write_json

from . import logic as L
from .config import Settings

STATE_FILE = "bot_state.json"
POSITION_FILE = "position_state.json"
SAMPLES_FILE = "spread_1s.json"
STOP_FILE = "stop.signal"
TRADES_FILE = "gamma_trades.jsonl"
STATE_EVERY_S = 1.0
SAMPLES_PERSIST_S = 10.0


def _log(msg: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── the clients (factories, so a test can hand fakes in) ─────────────────────

def ibkr_lease(symbol: str, *, readonly: bool, client_name: str, opts: dict,
               log: Callable[[str], None]):
    """A connected IBKR gateway connector for ONE symbol."""
    from atjte.clients.gateway import IbkrGatewayClient
    o = dict(opts)
    c = IbkrGatewayClient(gateway_port=o.pop("gateway_port", None),
                          gateway_host=o.pop("gateway_host", "127.0.0.1"),
                          network=o.pop("network", "paper"), account=o.pop("account", "main"),
                          symbol=symbol, client_name=client_name, readonly=readonly,
                          dms_s=float(o.pop("dms_s", 60.0)), log=log,
                          attach_timeout_s=float(o.pop("attach_timeout_s", 60.0)))
    c.connect()
    return c


def mt5_lease(*, magic: int, readonly: bool, client_name: str, opts: dict,
              log: Callable[[str], None]):
    from atjte.clients.gateway import MT5GatewayClient
    o = dict(opts)
    c = MT5GatewayClient(magic=magic, gateway_port=o.pop("gateway_port", None),
                         gateway_host=o.pop("gateway_host", "127.0.0.1"),
                         client_name=client_name, readonly=readonly,
                         dms_s=float(o.pop("dms_s", 60.0)), log=log)
    c.connect()
    return c


class OptionLeg:
    """One option's lease, feed and book."""

    def __init__(self, leg: L.Leg, client, on_fill: Callable[[str, Trade], None]) -> None:
        self.leg = leg
        self.client = client
        self.feed = client.make_feed(on_fill=lambda t, s=leg.symbol: on_fill(s, t))
        m = client._x.market(leg.symbol)
        self.tick = float(((m.get("precision") or {}).get("price")) or 0.1)

    def quote(self) -> Optional[tuple[float, float]]:
        t = self.feed.get_ticker()
        if t is None or not t.bid or not t.ask or not self.feed.public_ok:
            return None
        return float(t.bid), float(t.ask)


class Working:
    """The one option order being worked."""

    def __init__(self, symbol: str, side: str, qty: float, purpose: str, key: str,
                 started: float) -> None:
        self.symbol, self.side, self.qty, self.purpose, self.key = symbol, side, qty, purpose, key
        self.started = started
        self.order_id: Optional[str] = None
        self.price: Optional[float] = None
        self.filled = 0.0
        self.cancelled = False
        self.last_reprice = 0.0

    def as_dict(self, now: float) -> dict:
        return {"symbol": self.symbol, "side": self.side, "qty": self.qty,
                "purpose": self.purpose, "key": self.key, "order_id": self.order_id,
                "price": self.price, "filled": self.filled, "age_s": round(now - self.started, 1)}


class GammaBot:

    def __init__(self, cfg: Settings, *, ibkr_factory=ibkr_lease, mt5_factory=mt5_lease,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.dir = cfg.strategy_dir
        self.name = f"{self.dir.parents[1].name}/{self.dir.name}" if self.dir else "gamma"
        self._ibkr, self._mt5f, self.clock = ibkr_factory, mt5_factory, clock
        self.live = bool(cfg.LIVE_TRADING)
        self.samples = L.SpreadSamples(cfg.BB_PERIOD_MIN, cfg.SIGNAL_WINDOW_S)
        self.minutes = L.Minutes()
        self.legs: dict[str, OptionLeg] = {}
        self.book: dict[str, L.Leg] = {}
        self.hedge_book = L.HedgeBook()
        self.working: Optional[Working] = None
        self.fills: "queue.Queue[tuple[str, Trade]]" = queue.Queue()
        self._seen_fills: dict[str, float] = {}      # trade id -> fee booked
        self.halted: Optional[str] = None
        self.hedge_failures = 0
        self.last_hedge_t = 0.0
        self.hedge_lots_now = 0.0                     # signed, this magic
        self._hedge_read_t = 0.0
        self._msgs: dict[str, str] = {}
        self._t = {"sample": 0.0, "state": 0.0, "persist": 0.0, "reconcile": 0.0, "vol": 0.0}
        self.F = self.X = self.Xh = None
        self.spread = self.avg = None
        self.bands: Optional[tuple] = None
        self.fair: Optional[float] = None
        self.exits_held = False
        self.targets: list = []
        self.net_delta: Optional[float] = None
        self.opt_delta: Optional[float] = None
        self.options: dict[str, dict] = {}            # the expiry's option markets
        self.expiry_ts: Optional[float] = None
        self.stop_reason: Optional[str] = None
        self._quote_wait: dict[str, float] = {}       # symbol -> first asked for a quote
        #: the UTC day's limits: its date, the PnL total at its start, the
        #: notional traded, and why entries stopped (None = they go on)
        self.day: dict = {"date": None, "base": None, "volume_usd": 0.0, "stopped": None}

    # ── logging ──────────────────────────────────────────────────────────────
    def _once(self, key: str, msg: str) -> None:
        if self._msgs.get(key) != msg:
            self._msgs[key] = msg
            _log(msg)

    def _clear(self, key: str) -> None:
        self._msgs.pop(key, None)

    def _record(self, rec: dict) -> None:
        if self.dir is None:
            return
        d = self.dir / "report"
        try:
            d.mkdir(exist_ok=True)
            with open(d / TRADES_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except OSError as e:
            self._once("record", f"WARNING: cannot write {TRADES_FILE}: {e}")

    # ── start ────────────────────────────────────────────────────────────────
    def start(self) -> None:
        c = self.cfg
        _log(f"gamma {self.name}: {'LIVE' if self.live else 'DRY RUN (nothing is sent)'}"
             f"{' — CLOSE ONLY' if c.CLOSE_ONLY else ''}")
        _log(f"signal: {c.SIGNAL_SYMBOL} − {c.HEDGE_RATIO:g} × {c.SYMBOL_MT5}, Bollinger "
             f"{c.BB_PERIOD_MIN} min, entry {c.BB_ENTRY_LADDER} exit {c.BB_EXIT_LADDER}, "
             f"fair basis {c.CARRY_ANNUAL_PCT:g}%/yr, armed by the live spread and its "
             f"{c.SIGNAL_WINDOW_S:g} s average")
        _log(f"options: {c.OPTION_PREFIX}-*, ATM call long / ATM put short, ≤ "
             f"{c.MAX_LONG_CONTRACTS:g} calls / {c.MAX_SHORT_CONTRACTS:g} puts, clip "
             f"{c.CLIP_CONTRACTS:g}; hedge {c.SYMBOL_MT5} magic {c.MT5_MAGIC} outside ±"
             f"{c.DELTA_BAND_OZ:g} oz")
        if c.overrides:
            _log(f"engine defaults overridden: {', '.join(c.overrides)}")
        opts = dict(c.OPTION_CLIENT_OPTIONS)
        self.fut = self._ibkr(c.SIGNAL_SYMBOL, readonly=True,
                              client_name=f"gamma_{c.MT5_MAGIC}_ref", opts=opts, log=_log)
        self.fut_feed = self.fut.make_feed(on_fill=lambda _t: None)
        self.hedge = self._mt5f(magic=c.MT5_MAGIC, readonly=not self.live,
                                client_name=f"gamma_{c.MT5_MAGIC}", opts=c.MT5_CLIENT_OPTIONS,
                                log=_log)
        self.ref = (self._mt5f(magic=c.MT5_MAGIC, readonly=True, client_name=f"gamma_{c.MT5_MAGIC}_sig",
                               opts=c.SIGNAL_MT5_CLIENT_OPTIONS, log=_log)
                    if c.SIGNAL_MT5_CLIENT_OPTIONS else self.hedge)
        self.spec = self.hedge.get_symbol_specs(c.SYMBOL_MT5)
        self.cs_mt5 = float(self.spec["contract_size"])
        _log(f"{c.SYMBOL_MT5}: 1 lot = {self.cs_mt5:g} oz, step {self.spec['volume_step']:g}, "
             f"min {self.spec['volume_min']:g}, max {self.spec['volume_max']:g}")
        self._load_markets()
        self._load_state()
        self._seed_samples()
        for sym in list(self.book):
            self._open_leg(sym)
        self._read_hedge(force=True)
        self._reconcile(force=True)

    def _load_markets(self) -> None:
        c = self.cfg
        mk = self.fut._x.markets
        self.options = {s: m for s, m in mk.items()
                        if m.get("option") and s.startswith(c.OPTION_PREFIX + "-")}
        if not self.options:
            raise RuntimeError(f"the IBKR gateway lists no option {c.OPTION_PREFIX}-* — add the "
                               f"FOP expiry to its gateway.json contracts")
        exp = {m.get("expiry") for m in self.options.values()}
        if len(exp) != 1 or None in exp:
            raise RuntimeError(f"{c.OPTION_PREFIX}: one expiry expected, got {sorted(map(str, exp))}")
        self.expiry_ts = float(exp.pop()) / 1000.0 + float(c.OPTION_EXPIRY_HOUR_UTC) * 3600.0
        strikes = sorted({float(m["strike"]) for m in self.options.values()})
        _log(f"options listed: {len(self.options)} ({strikes[0]:g}..{strikes[-1]:g}), last "
             f"trade {_utc(self.expiry_ts)}")
        fm = mk.get(c.SIGNAL_SYMBOL) or {}
        d = (date.fromisoformat(str(c.CONVERGENCE_DATE)) if c.CONVERGENCE_DATE else
             first_delivery_day(((fm.get("info") or {}).get("contractMonth"))))
        if d is None and fm.get("expiry"):
            d = datetime.fromtimestamp(float(fm["expiry"]) / 1000.0, tz=timezone.utc).date()
        if d is None:
            raise RuntimeError(f"{c.SIGNAL_SYMBOL}: no delivery month — set CONVERGENCE_DATE")
        self.convergence_ts = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()

    def _leg_from_market(self, sym: str) -> L.Leg:
        m = self.options[sym]
        return L.Leg(symbol=sym, right=str(m["optionType"]), strike=float(m["strike"]),
                     expiry_ts=self.expiry_ts, contract_size=float(m.get("contractSize") or 100))

    def _open_leg(self, sym: str) -> OptionLeg:
        if sym in self.legs:
            return self.legs[sym]
        if sym not in self.options:
            raise RuntimeError(f"{sym} is not among the listed options")
        leg = self.book.setdefault(sym, self._leg_from_market(sym))
        client = self._ibkr(sym, readonly=not self.live,
                            client_name=f"gamma_{self.cfg.MT5_MAGIC}_{sym.rsplit('-', 2)[-2]}"
                                        f"{sym[-1]}",
                            opts=dict(self.cfg.OPTION_CLIENT_OPTIONS), log=_log)
        ol = OptionLeg(leg, client, self._on_fill)
        self.legs[sym] = ol
        _log(f"option lease: {sym}")
        return ol

    def _close_leg(self, sym: str) -> None:
        ol = self.legs.pop(sym, None)
        if ol is not None:
            try:
                ol.client.disconnect()
            except Exception:                           # noqa: BLE001
                pass
        if sym in self.book and self.book[sym].contracts <= L.EPS:
            self.book.pop(sym)

    # ── state ────────────────────────────────────────────────────────────────
    def _load_state(self) -> None:
        p = self.dir / POSITION_FILE if self.dir else None
        if p is None or not p.is_file():
            return
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise RuntimeError(f"{p.name} unreadable ({e}) — fix or remove it") from e
        for row in d.get("legs") or []:
            leg = L.Leg.from_dict(row)
            if leg.contracts > L.EPS:
                self.book[leg.symbol] = leg
        h = d.get("hedge") or {}
        self.hedge_book = L.HedgeBook(float(h.get("oz") or 0), float(h.get("avg") or 0),
                                      float(h.get("realized_usd") or 0))
        self._seen_fills = dict(d.get("seen_fills") or {})
        day = d.get("day")
        if isinstance(day, dict) and day.get("date"):
            self.day.update({k: day.get(k) for k in ("date", "base", "volume_usd", "stopped")})
            self.day["volume_usd"] = float(self.day.get("volume_usd") or 0.0)
        _log(f"state: {len(self.book)} leg(s) held, hedge book {self.hedge_book.oz:+g} oz")

    def _save_state(self) -> None:
        if self.dir is None:
            return
        seen = dict(list(self._seen_fills.items())[-500:])
        atomic_write_json(self.dir / POSITION_FILE, {
            "updated_utc": _utc(self.clock()),
            "legs": [leg.as_dict() for leg in self.book.values()],
            "hedge": {"oz": self.hedge_book.oz, "avg": self.hedge_book.avg,
                      "realized_usd": self.hedge_book.realized_usd},
            "seen_fills": seen, "day": self.day})

    def _seed_samples(self) -> None:
        now = self.clock()
        files = [self.dir / SAMPLES_FILE] if self.dir else []
        if self.cfg.SIGNAL_SEED_DIR:
            files.append(Path(self.cfg.SIGNAL_SEED_DIR) / SAMPLES_FILE)
        for f in files:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if abs(float(d.get("hedge_ratio") or self.cfg.HEDGE_RATIO) - self.cfg.HEDGE_RATIO) > 1e-9:
                _log(f"spread samples: {f} is at hedge ratio {d.get('hedge_ratio')} — not used")
                continue
            n = self.samples.seed(d.get("samples") or [], now)
            _log(f"spread samples: {n} seeded from {f}")

    def _persist_samples(self, now: float) -> None:
        if self.dir is None or now - self._t["persist"] < SAMPLES_PERSIST_S:
            return
        self._t["persist"] = now
        try:
            atomic_write_json(self.dir / SAMPLES_FILE, {
                "updated_utc": _utc(now), "interval_s": 1.0,
                "hedge_ratio": self.cfg.HEDGE_RATIO, "samples": self.samples.rows()}, indent=None)
        except OSError as e:
            self._once("samples", f"WARNING: cannot write {SAMPLES_FILE}: {e}")

    # ── fills ────────────────────────────────────────────────────────────────
    def _on_fill(self, sym: str, t: Trade) -> None:
        self.fills.put((sym, t))                        # booked on the loop thread

    def _book_fills(self) -> None:
        while True:
            try:
                sym, t = self.fills.get_nowait()
            except queue.Empty:
                return
            leg = self.book.get(sym)
            if leg is None:
                _log(f"WARNING: fill {t.trade_id} on {sym}, which this bot does not hold — "
                     f"ignored (the reconcile adopts the gateway's position)")
                continue
            fee = float(t.fee or 0.0)
            if t.trade_id in self._seen_fills:          # the same fill, with its fee now
                extra = fee - float(self._seen_fills[t.trade_id] or 0.0)
                if abs(extra) > 1e-12:
                    leg.fees_usd += extra
                    self._seen_fills[t.trade_id] = fee
                continue
            self._seen_fills[t.trade_id] = fee
            side = t.side.value if hasattr(t.side, "value") else str(t.side)
            pnl = L.book_fill(leg, side, float(t.amount), float(t.price), fee, self.clock())
            self.day["volume_usd"] += float(t.amount) * leg.contract_size * float(self.F or leg.strike)
            w = self.working
            if w is not None and w.symbol == sym and w.side == side:
                w.filled += float(t.amount)
            _log(f"OPTION FILL {side.upper()} {float(t.amount):g} {sym} @ {float(t.price):g}"
                 f" — held {leg.contracts:g}" + (f", realized {pnl:+.2f} USD" if side == "sell"
                                                 else ""))
            self._record({"ts": _utc(self.clock()), "kind": "option", "symbol": sym,
                          "side": side, "qty": float(t.amount), "price": float(t.price),
                          "fee": fee, "id": t.trade_id, "realized_usd": pnl,
                          "held": leg.contracts})
            self._save_state()
            self.last_hedge_t = 0.0                     # re-hedge at once

    # ── prices ───────────────────────────────────────────────────────────────
    def _prices(self) -> bool:
        c = self.cfg
        t = self.fut_feed.get_ticker()
        fresh = (t is not None and t.bid and t.ask and self.fut_feed.public_ok
                 and self.fut_feed.ticker_age_s <= c.FEED_STALE_S)
        self.F = (float(t.bid) + float(t.ask)) / 2.0 if fresh else None
        self.X = self._mt5_mid(self.ref)
        self.Xh = self.X if self.ref is self.hedge else self._mt5_mid(self.hedge)
        if self.F is None or self.X is None:
            why = (f"{c.SIGNAL_SYMBOL} " + ("no fresh quote" if self.F is None else "ok") + ", "
                   f"{c.SYMBOL_MT5} " + ("no price" if self.X is None else "ok"))
            self._once("prices", f"prices: {why} — no signal, no new orders, no re-hedge")
            return False
        if self._msgs.pop("prices", None):
            _log("prices: back")
        return True

    def _mt5_mid(self, client) -> Optional[float]:
        try:
            if not client.ready:
                return None
            t = client.get_ticker(self.cfg.SYMBOL_MT5)
        except Exception:                               # noqa: BLE001
            return None
        return (float(t.bid) + float(t.ask)) / 2.0 if t and t.bid and t.ask else None

    # ── the signal ───────────────────────────────────────────────────────────
    def _signal(self, now: float) -> None:
        c = self.cfg
        self.spread = self.F - c.HEDGE_RATIO * self.X
        if now - self._t["sample"] >= 1.0:
            self._t["sample"] = now
            self.samples.add(now, self.spread)
            self.minutes.add(now, self.F)
        self.avg = self.samples.average(now)
        vals = self.samples.window(now)
        if vals is None:
            self.bands = None
            if now - self._t.get("warm", 0.0) >= 300.0:     # every 5 min, not every sample
                self._t["warm"] = now
                n = self.samples.fresh_count(now)
                left = max(self.samples.per_window - n, 0)
                _log(f"bollinger warm-up: {n}/{self.samples.per_window} fresh 1 s samples — "
                     f"no signal for about {left / 60:.0f} more min")
            self.targets = []
            return
        if self._t.pop("warm", None) is not None:
            _log("bollinger: a full window — the signal is live")
        mean, std, raw = BS.bands(vals, c.BB_MIN_STD)
        self.bands = (mean, std, raw)
        pos = L.basis_position(self.book.values())
        orders = BS.ladder_orders(pos, mean, std, long_cap=c.MAX_LONG_CONTRACTS,
                                  short_cap=c.MAX_SHORT_CONTRACTS if c.BB_SHORT else 0,
                                  clip=c.CLIP_CONTRACTS, entry_ladder=c.BB_ENTRY_LADDER,
                                  exit_ladder=c.BB_EXIT_LADDER, min_size=1.0,
                                  zero_rule=c.BB_ZERO_RULE, short=c.BB_SHORT)
        days = (self.convergence_ts - now) / 86400.0
        self.fair = BS.fair_basis(self.X, c.CARRY_ANNUAL_PCT, days, c.CARRY_OFFSET)
        orders, held = BS.filter_orders(orders, self.fair, self.spread, c.BB_CARRY_GATE,
                                        c.BB_EXIT_HOLD_DISTANCE, c.BB_CARRY_GATE_TOLERANCE)
        if held != self.exits_held:
            _log(f"exit hold {'ON' if held else 'off'}: spread {self.spread:+.3f}, fair basis "
                 f"{self.fair:+.3f}")
        self.exits_held = held
        self.targets = orders

    def _armed(self, d) -> bool:
        return BS.crossed(d, self.spread) and BS.crossed(d, self.avg)

    # ── option orders ────────────────────────────────────────────────────────
    def _days_left(self, now: float) -> float:
        return (self.expiry_ts - now) / 86400.0

    def _choose_action(self, now: float) -> Optional[tuple]:
        """``(side, symbol, qty, purpose, key)`` of the next option order, or
        None. Expiry close-out first, then exits, then entries."""
        c = self.cfg
        held = [lg for lg in sorted(self.book.values(), key=lambda g: g.opened_ts, reverse=True)
                if lg.contracts > L.EPS]
        if self._days_left(now) <= c.OPT_CLOSE_DAYS and held:
            lg = held[0]
            return ("sell", lg.symbol, min(lg.contracts, c.CLIP_CONTRACTS), "expiry", "expiry")
        armed = [d for d in self.targets if self._armed(d)]
        for d in armed:
            if d.purpose != "exit":
                continue
            right = "call" if d.side == "sell" else "put"     # sell the basis = exit the long
            mine = [lg for lg in held if lg.right == right]
            if mine:
                return ("sell", mine[0].symbol, min(d.size, mine[0].contracts), "exit", d.key)
        if c.CLOSE_ONLY or self.day.get("stopped") or self._days_left(now) <= c.OPT_NO_ENTRY_DAYS:
            return None
        for d in armed:
            if d.purpose != "entry":
                continue
            right = "call" if d.side == "buy" else "put"      # buy the basis = long calls
            sym = self._atm(right)
            if sym is None:
                self._once("atm", f"entry {d.key}: no {right} strike listed near {self.F:g}")
                return None
            return ("buy", sym, d.size, "entry", d.key)
        return None

    def _atm(self, right: str) -> Optional[str]:
        cands = {float(m["strike"]): s for s, m in self.options.items()
                 if m.get("optionType") == right}
        k = O.nearest_strike(cands, self.F)
        return None if k is None else cands[k]

    def _premium_ok(self, sym: str, qty: float, ask: float) -> bool:
        cap = self.cfg.MAX_PREMIUM_USD
        if cap is None:
            return True
        paid = sum(lg.contracts * lg.avg_price * lg.contract_size for lg in self.book.values())
        add = qty * ask * float(self.options[sym].get("contractSize") or 100)
        if paid + add > float(cap):
            self._once("premium", f"entry {sym}: premium {paid + add:,.0f} USD would pass "
                                  f"MAX_PREMIUM_USD {float(cap):,.0f} — not sent")
            return False
        return True

    def _start_order(self, now: float) -> None:
        act = self._choose_action(now)
        if act is None:
            return
        side, sym, qty, purpose, key = act
        if purpose == "entry" and not self.live:
            self._once("would", f"DRY RUN: would BUY {qty:g} {sym} ({key}, spread "
                                f"{self.spread:+.3f}, avg {self.avg:+.3f})")
            return
        if purpose != "entry" and not self.live:
            self._once("would", f"DRY RUN: would SELL {qty:g} {sym} ({key})")
            return
        try:
            ol = self._open_leg(sym)
        except Exception as e:                          # noqa: BLE001
            self._once("lease", f"option lease {sym} failed: {type(e).__name__}: {e}")
            return
        q = ol.quote()
        if q is None:                   # a new lease's first quote: waited for, never blocking
            t0 = self._quote_wait.setdefault(sym, now)
            if now - t0 >= float(self.cfg.OPT_QUOTE_WAIT_S):
                self._quote_wait.pop(sym, None)
                self._once("quote", f"{sym}: no quote within {self.cfg.OPT_QUOTE_WAIT_S:g}s — "
                                    f"{purpose} skipped for now")
                if purpose == "entry" and self.book[sym].contracts <= L.EPS:
                    self._close_leg(sym)
            return
        self._quote_wait.pop(sym, None)
        bid, ask = q
        if purpose == "entry":
            if ask - bid > self.cfg.OPT_MAX_SPREAD:
                self._once("wide", f"entry {sym}: bid-ask {bid:g}/{ask:g} wider than "
                                   f"OPT_MAX_SPREAD {self.cfg.OPT_MAX_SPREAD:g} — waiting")
                return
            if not self._premium_ok(sym, qty, ask):
                return
        self.working = Working(sym, side, float(qty), purpose, key, now)
        self._work(now)

    def _work(self, now: float) -> None:
        """Place, re-price, or retire the working order."""
        w, c = self.working, self.cfg
        if w is None:
            return
        ol = self.legs.get(w.symbol)
        leg = self.book.get(w.symbol)
        done = w.filled >= w.qty - L.EPS or (w.side == "sell" and leg is not None
                                             and leg.contracts <= L.EPS)
        still = w.purpose == "expiry" or any(d.key == w.key and self._armed(d)
                                             for d in self.targets)
        if done or w.cancelled or not still:
            if w.order_id and not done and not w.cancelled:
                self._cancel(w, "its level is no longer crossed")
            if w.order_id is None or done or w.cancelled:
                _log(f"option order {w.side} {w.symbol} {w.key}: "
                     f"{'done' if done else 'retired'} ({w.filled:g}/{w.qty:g} filled)")
                self.working = None
                if leg is not None and leg.contracts <= L.EPS and w.side == "sell":
                    self._close_leg(w.symbol)
                elif leg is not None and leg.contracts <= L.EPS and w.filled <= L.EPS:
                    self._close_leg(w.symbol)
            return
        q = ol.quote() if ol else None
        if q is None:
            return
        bid, ask = q
        px = L.work_price(w.side, bid, ask, ol.tick, now - w.started, c.OPT_REPRICE_S,
                          c.OPT_MAX_WAIT_S)
        remaining = round(w.qty - w.filled, 8)
        if w.side == "sell":
            remaining = min(remaining, leg.contracts if leg else 0.0)
        if remaining <= L.EPS:
            return
        if w.order_id is None:
            try:
                o = ol.client.place_order(w.symbol, OrderSide(w.side), remaining,
                                          OrderType.LIMIT, price=px,
                                          params={"reduceOnly": w.side == "sell"})
            except Exception as e:                      # noqa: BLE001
                _log(f"option order {w.side} {remaining:g} {w.symbol} @ {px:g} refused: "
                     f"{type(e).__name__}: {e}")
                self.working = None
                return
            w.order_id, w.price, w.last_reprice = o.order_id, px, now
            _log(f"OPTION ORDER {w.side.upper()} {remaining:g} {w.symbol} @ {px:g} "
                 f"({w.purpose} {w.key}; book {bid:g}/{ask:g}) id {o.order_id}")
            return
        if abs(px - (w.price or 0.0)) > 1e-9:
            try:
                ol.client.modify_order(w.order_id, w.symbol, price=px, amount=remaining)
                w.price, w.last_reprice = px, now
            except Exception as e:                      # noqa: BLE001
                self._once("amend", f"option order {w.order_id} re-price to {px:g} failed: "
                                    f"{type(e).__name__}: {e}")

    def _cancel(self, w: Working, why: str) -> None:
        ol = self.legs.get(w.symbol)
        try:
            if ol is not None and w.order_id:
                ol.client.cancel_order(w.order_id, w.symbol)
            _log(f"option order {w.order_id} cancelled: {why}")
        except Exception as e:                          # noqa: BLE001
            _log(f"option order {w.order_id} cancel failed ({why}): {type(e).__name__}: {e}")
        w.cancelled = True

    # ── implied volatility and the delta ─────────────────────────────────────
    def _update_ivs(self, now: float) -> None:
        r = self.cfg.RISK_FREE_RATE
        for sym, ol in self.legs.items():
            q = ol.quote()
            if q is None or self.F is None:
                continue
            leg = ol.leg
            iv = O.implied_vol((q[0] + q[1]) / 2.0, self.F, leg.strike,
                               O.years_to(leg.expiry_ts, now), r, leg.right)
            if iv is not None:
                leg.iv = iv

    def _delta(self, now: float) -> None:
        c = self.cfg
        held = [lg for lg in self.book.values() if lg.contracts > L.EPS]
        self.opt_delta = L.option_delta_oz(held, self.F, now, c.RISK_FREE_RATE, c.IV_FALLBACK)
        hedge_oz = self.hedge_lots_now * self.cs_mt5
        self.net_delta = (None if self.opt_delta is None
                          else self.opt_delta * c.HEDGE_RATIO + hedge_oz)

    # ── the hedge ────────────────────────────────────────────────────────────
    def _read_hedge(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._hedge_read_t < 2.0:
            return
        self._hedge_read_t = now
        lots = 0.0
        self._tickets = []
        for p in self.hedge.get_positions(self.cfg.SYMBOL_MT5) or []:
            if int((p.raw or {}).get("magic") or 0) != self.cfg.MT5_MAGIC:
                continue
            s = 1.0 if p.side == PositionSide.LONG else -1.0
            lots += s * float(p.size)
            self._tickets.append((p.position_id, s, float(p.size)))
        self.hedge_lots_now = round(lots, 8)

    def _rehedge(self, now: float) -> None:
        c = self.cfg
        if self.net_delta is None:
            held = [lg.symbol for lg in self.book.values() if lg.contracts > L.EPS and lg.iv is None]
            if held:
                self._once("noiv", f"hedge: no implied vol yet for {', '.join(held)} — not "
                                   f"re-hedging (IV_FALLBACK sets one)")
            return
        self._clear("noiv")
        if abs(self.net_delta) <= c.DELTA_BAND_OZ or now - self.last_hedge_t < c.HEDGE_MIN_INTERVAL_S:
            return
        self._read_hedge(force=True)
        self._delta(now)
        lots = L.hedge_lots(self.net_delta, c.DELTA_BAND_OZ, self.cs_mt5,
                            self.spec["volume_step"], self.spec["volume_min"])
        if not lots:
            return
        self.last_hedge_t = now
        if abs(lots) > c.MAX_HEDGE_LOTS:
            self._halt(f"a re-hedge of {lots:+g} lot is more than MAX_HEDGE_LOTS "
                       f"{c.MAX_HEDGE_LOTS:g} — refused")
            return
        if not self.live:
            self._once("wouldhedge", f"DRY RUN: would hedge {lots:+g} lot {c.SYMBOL_MT5} (net "
                                     f"delta {self.net_delta:+.1f} oz)")
            return
        if not self.hedge.ready:
            self._once("hedgedown", "hedge: the MT5 gateway is not ready — re-hedge waits")
            return
        self._clear("hedgedown")
        done = self._send_hedge(lots)
        if done is None:
            self.hedge_failures += 1
            if self.hedge_failures >= c.MAX_HEDGE_FAILURES:
                self._halt(f"{self.hedge_failures} re-hedges in a row failed")
        else:
            self.hedge_failures = 0

    def _send_hedge(self, lots: float) -> Optional[float]:
        """Trade ``lots`` (signed) on the hedge: this magic's opposite
        tickets are closed first (by ticket), the rest opened. Returns the
        lots filled, None on a failure."""
        c = self.cfg
        side = OrderSide.BUY if lots > 0 else OrderSide.SELL
        want = abs(lots)
        filled = 0.0
        comment = mt5_comment(f"{c.HEDGE_COMMENT} {c.MT5_MAGIC}")
        before = self.net_delta
        try:
            for pid, s, size in list(getattr(self, "_tickets", [])):
                if want - filled <= L.EPS:
                    break
                if (s > 0) == (lots > 0):
                    continue                            # same side: nothing to close
                q = round(min(size, want - filled), 8)
                o = self.hedge.place_order(c.SYMBOL_MT5, side, q, OrderType.MARKET,
                                           magic=c.MT5_MAGIC, comment=comment, position=pid)
                got = q if getattr(o, "filled", None) is None else float(o.filled)
                filled += got
                self._book_hedge(side, got, o)
                if got < q - L.EPS:
                    raise RuntimeError(f"close of ticket {pid} filled {got:g} of {q:g}")
            rest = round(want - filled, 8)
            if rest > L.EPS:
                def place(sd, chunk):
                    o = self.hedge.place_order(c.SYMBOL_MT5, sd, chunk, OrderType.MARKET,
                                               magic=c.MT5_MAGIC, comment=comment)
                    self._book_hedge(sd, chunk if getattr(o, "filled", None) is None
                                     else float(o.filled), o)
                    return o
                res = send_split(place, side, rest, self.spec["volume_max"],
                                 self.spec["volume_step"], self.spec["volume_min"])
                filled += res.filled_lots
                if res.error is not None:
                    raise res.error
        except Exception as e:                          # noqa: BLE001
            _log(f"HEDGE FAILED {side.value} {want:g} lot {c.SYMBOL_MT5} ({filled:g} filled): "
                 f"{type(e).__name__}: {e}")
            self._read_hedge(force=True)
            return None
        self._read_hedge(force=True)
        self._delta(self.clock())
        _log(f"HEDGE {side.value.upper()} {filled:g} lot {c.SYMBOL_MT5}: net delta "
             f"{before:+.1f} -> {self.net_delta if self.net_delta is not None else 0:+.1f} oz "
             f"(options {self.opt_delta or 0:+.1f} oz, hedge {self.hedge_lots_now:+g} lot)")
        return filled

    def _book_hedge(self, side: OrderSide, lots: float, o: Any) -> None:
        if lots <= 0:
            return
        raw = getattr(o, "raw", None) or {}
        px = raw.get("price") or getattr(o, "price", None) or self.Xh
        oz = lots * self.cs_mt5 * (1.0 if side == OrderSide.BUY else -1.0)
        pnl = self.hedge_book.fill(oz, float(px)) if px else 0.0
        self.day["volume_usd"] += abs(oz) * float(px or 0.0)
        self._record({"ts": _utc(self.clock()), "kind": "hedge", "symbol": self.cfg.SYMBOL_MT5,
                      "side": side.value, "lots": lots, "price": px, "realized_usd": pnl,
                      "order": getattr(o, "order_id", None)})
        self._save_state()

    def _halt(self, why: str) -> None:
        if self.halted:
            return
        self.halted = why
        _log(f"HALT: {why}. Option orders cancelled; positions and the hedge are left as "
             f"they are. Restart to clear.")
        if self.working is not None and self.working.order_id:
            self._cancel(self.working, "halt")
        self.working = None

    # ── reconcile ────────────────────────────────────────────────────────────
    def _reconcile(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._t["reconcile"] < self.cfg.RECONCILE_S:
            return
        self._t["reconcile"] = now
        if self.working is not None:
            return                                      # fills in flight: next time
        try:
            pos = self.fut.get_positions()
        except Exception as e:                          # noqa: BLE001
            self._once("recon", f"reconcile: positions unreadable ({type(e).__name__}: {e})")
            return
        self._clear("recon")
        real = {}
        for p in pos:
            if p.symbol in self.options:
                real[p.symbol] = real.get(p.symbol, 0.0) + (
                    p.size if p.side == PositionSide.LONG else -p.size)
        for sym in sorted(set(real) | {s for s, lg in self.book.items() if lg.contracts > L.EPS}):
            mine = self.book[sym].contracts if sym in self.book else 0.0
            theirs = real.get(sym, 0.0)
            if abs(mine - theirs) <= L.EPS:
                continue
            if theirs < -L.EPS:
                self._halt(f"the account is SHORT {theirs:g} {sym} — this strategy only buys "
                           f"options; check the account")
                continue
            _log(f"RECONCILE {sym}: book {mine:g}, gateway {theirs:g} — the gateway's count "
                 f"is adopted")
            leg = self.book.setdefault(sym, self._leg_from_market(sym))
            if theirs > L.EPS and leg.contracts <= L.EPS:
                avg = next((p.entry_price for p in pos if p.symbol == sym), 0.0)
                leg.avg_price, leg.opened_ts = float(avg or 0.0), now
            leg.contracts = max(theirs, 0.0)
            if leg.contracts > L.EPS:
                self._open_leg(sym)
            else:
                self._close_leg(sym)
            self._save_state()

    # ── monitoring ───────────────────────────────────────────────────────────
    def _vol_line(self, now: float) -> Optional[dict]:
        rv = O.realized_vol(self.minutes.since(now - self.cfg.RV_WINDOW_H * 3600.0))
        ivs = [lg.iv for lg in self.book.values() if lg.contracts > L.EPS and lg.iv]
        atm = self._atm("call") if self.F else None
        if not ivs and atm and atm in self.legs and self.legs[atm].leg.iv:
            ivs = [self.legs[atm].leg.iv]
        iv = sum(ivs) / len(ivs) if ivs else None
        return {"realized": rv, "implied": iv}

    def _greeks(self, now: float) -> list[dict]:
        out = []
        for lg in self.book.values():
            if lg.contracts <= L.EPS:
                continue
            ol = self.legs.get(lg.symbol)
            q = ol.quote() if ol else None
            g = L.leg_greeks(lg, self.F, now, self.cfg.RISK_FREE_RATE, None) if self.F else None
            n = lg.contracts * lg.contract_size
            mid = (q[0] + q[1]) / 2.0 if q else None
            out.append({"symbol": lg.symbol, "right": lg.right, "strike": lg.strike,
                        "contracts": lg.contracts, "avg_price": lg.avg_price,
                        "bid": q[0] if q else None, "ask": q[1] if q else None,
                        "iv": lg.iv, "delta_oz": g.delta * n if g else None,
                        "gamma_oz": g.gamma * n if g else None,
                        "theta_usd_day": g.theta * n / 365.0 if g else None,
                        "vega_usd_pt": g.vega * n / 100.0 if g else None,
                        "unrealized_usd": (mid - lg.avg_price) * n if mid is not None else None,
                        "realized_usd": lg.realized_usd, "fees_usd": lg.fees_usd})
        return out

    def _pnl_total(self, now: float) -> Optional[float]:
        """Options (realized + marked at mid, fees off) + hedge (realized +
        unrealized), USD; None while a held leg has no quote."""
        total = 0.0
        for lg in self.book.values():
            total += lg.realized_usd - lg.fees_usd
            if lg.contracts > L.EPS:
                ol = self.legs.get(lg.symbol)
                q = ol.quote() if ol else None
                if q is None:
                    return None
                total += ((q[0] + q[1]) / 2.0 - lg.avg_price) * lg.contracts * lg.contract_size
        if self.hedge_book.oz and self.Xh is None:
            return None
        return total + self.hedge_book.realized_usd + self.hedge_book.unrealized(self.Xh)

    def _daily(self, now: float) -> None:
        """The UTC day's loss limit and volume cap: either one passed stops
        ENTRIES until the next day (exits and the hedge go on)."""
        c = self.cfg
        date = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        total = self._pnl_total(now)
        if self.day.get("date") != date:
            if total is None:
                return                                  # wait for marks to set the base
            if self.day.get("stopped"):
                _log(f"daily limits: new UTC day {date} — entries allowed again")
            self.day = {"date": date, "base": total, "volume_usd": 0.0, "stopped": None}
            self._save_state()
        if self.day.get("stopped"):
            return
        why = None
        if (c.MAX_DAILY_LOSS_USD and total is not None and self.day.get("base") is not None
                and total - float(self.day["base"]) < -float(c.MAX_DAILY_LOSS_USD)):
            why = (f"today's PnL {total - float(self.day['base']):+,.0f} USD is past "
                   f"MAX_DAILY_LOSS_USD {float(c.MAX_DAILY_LOSS_USD):,.0f}")
        elif c.MAX_DAILY_VOLUME_USD and self.day["volume_usd"] >= float(c.MAX_DAILY_VOLUME_USD):
            why = (f"{self.day['volume_usd']:,.0f} USD traded today reached "
                   f"MAX_DAILY_VOLUME_USD {float(c.MAX_DAILY_VOLUME_USD):,.0f}")
        if why:
            self.day["stopped"] = why
            _log(f"DAILY LIMIT: {why} — CLOSE-ONLY until the next UTC day (exits and the "
                 f"hedge go on)")
            if self.working is not None and self.working.purpose == "entry"                     and self.working.order_id:
                self._cancel(self.working, "daily limit")
            self._save_state()

    def _write_state(self, now: float, alive: bool = True) -> None:
        if self.dir is None or (alive and now - self._t["state"] < STATE_EVERY_S):
            return
        self._t["state"] = now
        greeks = self._greeks(now) if self.F else []
        opt_unr = sum(g["unrealized_usd"] or 0.0 for g in greeks)
        opt_real = sum(lg.realized_usd for lg in self.book.values())
        fees = sum(lg.fees_usd for lg in self.book.values())
        h_unr = self.hedge_book.unrealized(self.Xh)
        vol = self._vol_line(now)
        try:
            atomic_write_json(self.dir / STATE_FILE, {
                "engine": "gamma", "alive": alive, "ts": now, "updated_utc": _utc(now),
                "pid": os.getpid(), "mode": "live" if self.live else "dry_run",
                "close_only": bool(self.cfg.CLOSE_ONLY), "halted": self.halted,
                "stop_reason": self.stop_reason,
                "prices": {"future": self.F, "mt5_signal": self.X, "mt5_hedge": self.Xh},
                "signal": {"spread": self.spread, "avg": self.avg,
                           "bands": (dict(zip(("mean", "std", "std_raw"), self.bands))
                                     if self.bands else None),
                           "fair_basis": self.fair, "exits_held": self.exits_held,
                           "basis_position": L.basis_position(self.book.values()),
                           "levels": [{"key": d.key, "side": d.side, "purpose": d.purpose,
                                       "level": d.level, "size": d.size,
                                       "armed": self._armed(d)} for d in self.targets]},
                "options": {"prefix": self.cfg.OPTION_PREFIX,
                            "last_trade_utc": _utc(self.expiry_ts),
                            "days_left": round(self._days_left(now), 2),
                            "legs": greeks,
                            "working": self.working.as_dict(now) if self.working else None},
                "delta": {"options_oz": self.opt_delta, "hedge_lots": self.hedge_lots_now,
                          "hedge_oz": self.hedge_lots_now * self.cs_mt5,
                          "net_oz": self.net_delta, "band_oz": self.cfg.DELTA_BAND_OZ},
                "pnl_usd": {"options_realized": opt_real, "options_unrealized": opt_unr,
                            "option_fees": fees, "hedge_realized": self.hedge_book.realized_usd,
                            "hedge_unrealized": h_unr,
                            "total": opt_real + opt_unr - fees
                            + self.hedge_book.realized_usd + h_unr},
                "theta_usd_day": sum(g["theta_usd_day"] or 0.0 for g in greeks),
                "daily": {**self.day, "max_loss_usd": self.cfg.MAX_DAILY_LOSS_USD,
                          "max_volume_usd": self.cfg.MAX_DAILY_VOLUME_USD},
                "vol": vol,
            })
        except OSError as e:
            self._once("state", f"WARNING: cannot write {STATE_FILE}: {e}")

    def _log_vol(self, now: float) -> None:
        if now - self._t["vol"] < self.cfg.VOL_LOG_MIN * 60.0:
            return
        self._t["vol"] = now
        v = self._vol_line(now)
        rv, iv = v["realized"], v["implied"]
        _log(f"vol: realized {self.cfg.RV_WINDOW_H:g} h "
             + (f"{rv * 100:.1f}%" if rv else "n/a") + ", implied "
             + (f"{iv * 100:.1f}%" if iv else "n/a")
             + (" — gamma scalping earns its theta only while realized > implied"
                if rv and iv else ""))

    # ── the loop ─────────────────────────────────────────────────────────────
    def step(self) -> None:
        now = self.clock()
        self._book_fills()
        ok = self._prices()
        if ok:
            self._signal(now)
            self._update_ivs(now)
            self._persist_samples(now)
        if self.F is not None:
            self._delta(now)
        self._daily(now)
        if not self.halted:
            if self.working is not None:
                self._work(now)
            elif ok:
                self._start_order(now)
            if ok:
                self._rehedge(now)
            self._reconcile()
        if ok:
            self._log_vol(now)
        self._write_state(now)

    def stop_requested(self) -> Optional[str]:
        if self.dir is not None and (self.dir / STOP_FILE).exists():
            return "stop.signal"
        return None

    def run(self) -> int:
        self.start()
        try:
            while True:
                why = self.stop_requested()
                if why:
                    self.stop_reason = why
                    break
                try:
                    self.step()
                except Exception as e:                  # noqa: BLE001
                    self._once("step", f"ERROR in the loop: {type(e).__name__}: {e}\n"
                                       f"{traceback.format_exc()}")
                time.sleep(self.cfg.LOOP_S)
        except KeyboardInterrupt:
            self.stop_reason = "Ctrl+C"
        finally:
            self.shutdown()
        return 0

    def shutdown(self) -> None:
        _log(f"stopping ({self.stop_reason or 'exit'}): working option order cancelled, "
             f"options and the hedge stay")
        if self.working is not None and self.working.order_id:
            self._cancel(self.working, "stop")
        self._book_fills()
        self._save_state()
        self._write_state(self.clock(), alive=False)
        for sym in list(self.legs):
            try:
                self.legs[sym].client.disconnect()
            except Exception:                           # noqa: BLE001
                pass
        for c in {id(x): x for x in (getattr(self, "fut", None), getattr(self, "hedge", None),
                                     getattr(self, "ref", None)) if x is not None}.values():
            try:
                c.disconnect()
            except Exception:                           # noqa: BLE001
                pass
        if self.dir is not None:
            try:
                (self.dir / STOP_FILE).unlink()
            except OSError:
                pass


def main(strategy_dir: Optional[Path] = None) -> int:
    from atjte.instance_lock import InstanceLock
    from . import config
    d = Path(strategy_dir) if strategy_dir else Path(sys.path[0])
    cfg = config.load(d)
    lock = InstanceLock(cfg.strategy_dir).acquire()
    try:
        return GammaBot(cfg).run()
    finally:
        lock.close()
