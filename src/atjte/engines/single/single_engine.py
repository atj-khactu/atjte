"""SINGLE-EXCHANGE engine (``ENGINE = 'single'``): one venue market, no hedge.

A strategy subclasses :class:`SingleExchangeEngine` (through
:mod:`atjte.sdk.single_exchange`) and supplies ONE decision,
:meth:`SingleExchangeEngine.quotes`: the orders that should rest now, each
an absolute limit price and a size in base units. The engine does the rest:

- the venue through its GATEWAY only (``VENUE_CLIENT``; this process holds
  no key and opens no venue connection), its ticker and this bot's fills
  streamed on the lease;
- **websocket or sleep**: no ticker, a silent public stream, a stale ticker
  (``VENUE_TICKER_STALE_S``), an unconfirmed fills stream or an order path
  that cannot send = every resting order cancelled and nothing priced;
- the limits, applied to whatever the strategy asks (:mod:`.logic`): the
  position caps counting every resting order of a side as filled,
  ``CLOSE_ONLY``, the risk day's loss and volume limits (reached = close-only
  until the next risk day), the venue minimum; a LIVE start needs the caps
  and the loss limit set;
- the book: places, amends (where the gateway can; else cancel + place on
  the same lease) and cancels to turn what rests into what is wanted, paced
  by ``ORDER_OPS_PER_S``; the venue's position read back every
  ``POSITION_READ_S`` (it is the truth), stray orders on the symbol
  cancelled;
- a venue that takes MARKET orders only (an MT5 symbol through its MT5
  gateway, ``MT5VenueClient.market_orders``): nothing rests. A wanted order
  fires as ONE market order once the touch reaches its price
  (:func:`.logic.marketable`), at most one per turn, and its answer IS the
  fill (booked at once: there is no fill stream). A refused order is not
  sent again for ``MARKET_REFUSED_HOLD_S``; after a fill the position read
  waits ``MARKET_SETTLE_S`` for the broker's book;
- ``LIVE_TRADING = False``: DRY RUN — the loop runs and the heartbeat shows
  every intended order; nothing is sent;
- the heartbeat (``bot_state.json``), ``report/`` (snapshot, fills, 1 m
  bars) for the panel, the stop signal and the panel's lease; at exit every
  order of this bot is cancelled. The per-bot dead man's switch is the
  gateway's reaper, as for every bot.

Settings resolve in three layers like the arb engine's: :mod:`.base_settings`,
the project's ``project_settings.py`` (loaded by path), the strategy's
``strategy_settings.py`` (first on sys.path, bound by
:func:`atjte.runtime.bind_strategy`). ONE strategy per process.
"""
from __future__ import annotations

import importlib.util
import json
import os
import queue
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:
    import strategy_settings as _settings                            # noqa: E402
except ImportError as _e:
    raise ImportError("atjte.engines.single.single_engine must be imported with the "
                      "strategy folder first on sys.path: run it with `python -m atjte "
                      "bot <strategy_dir>`") from _e

from atjte import clock as _clock
from atjte import reporting as _reporting
from atjte import workspace as _ws
from atjte.clients.base import OrderSide
from atjte.instance_lock import InstanceLock as _InstanceLock

from . import base_settings as _base
from .logic import DayBook, Live, Quote, check_quote, clamp, diff, limit_reasons, marketable

STRATEGY_DIR = Path(_settings.__file__).resolve().parent
PROJECT_DIR = STRATEGY_DIR.parent.parent
PROJECT_SETTINGS_FILE = PROJECT_DIR / "project_settings.py"


def _load_project():
    if not PROJECT_SETTINGS_FILE.is_file():
        raise RuntimeError(f"{STRATEGY_DIR} is not inside a project: no "
                           f"{PROJECT_SETTINGS_FILE.name} at {PROJECT_DIR}")
    spec = importlib.util.spec_from_file_location("project_settings", PROJECT_SETTINGS_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_project = _load_project()
_MISSING = object()


def _cfg(name: str):
    """The strategy's value, else the project's, else the engine default."""
    for src in (_settings, _project):
        v = getattr(src, name, _MISSING)
        if v is not _MISSING:
            return v
    v = getattr(_base, name, _MISSING)
    if v is _MISSING:
        raise RuntimeError(f"{PROJECT_SETTINGS_FILE} must define {name} (project identity)")
    return v


ENGINE_SETTING_NAMES = sorted(n for n in dir(_base) if n.isupper())
EXCHANGE_ID = str(_cfg("EXCHANGE_ID") or "").lower()
SYMBOL_VENUE = str(_cfg("SYMBOL_VENUE") or "")
if not EXCHANGE_ID or not SYMBOL_VENUE:
    raise RuntimeError(f"{PROJECT_SETTINGS_FILE} must set EXCHANGE_ID and SYMBOL_VENUE")
SYMBOL_MT5 = None                  # (no hedge leg: read by the runtime's check report)
MT5_MAGIC = None
MT5_CLIENT = None
MT5_CLIENT_OPTIONS: dict = {}
LIVE_TRADING = bool(_cfg("LIVE_TRADING"))
CLOSE_ONLY = bool(_cfg("CLOSE_ONLY"))
MARKET_KIND = str(_cfg("MARKET_KIND") or "auto").lower()
UNIT_LABEL = str(_cfg("UNIT_LABEL") or "units")
ACCOUNT = str(_cfg("ACCOUNT") or "")
VENUE_CLIENT = str(_cfg("VENUE_CLIENT") or "")
VENUE_CLIENT_OPTIONS = dict(_cfg("VENUE_CLIENT_OPTIONS") or {})
BASE_INVENTORY_UNITS = float(_cfg("BASE_INVENTORY_UNITS") or 0.0)
MAX_POSITION_UNITS = _cfg("MAX_POSITION_UNITS")
MAX_SHORT_UNITS = _cfg("MAX_SHORT_UNITS")
if MAX_SHORT_UNITS is None:
    MAX_SHORT_UNITS = MAX_POSITION_UNITS
MAX_DAILY_LOSS_USD = _cfg("MAX_DAILY_LOSS_USD")
MAX_DAILY_VOLUME_USD = _cfg("MAX_DAILY_VOLUME_USD")
QUOTE_INTERVAL_S = float(_cfg("QUOTE_INTERVAL_S"))
REQUOTE_MIN_MOVE = float(_cfg("REQUOTE_MIN_MOVE") or 0.0)
ORDER_OPS_PER_S = float(_cfg("ORDER_OPS_PER_S") or 2.0)
VENUE_TICKER_STALE_S = float(_cfg("VENUE_TICKER_STALE_S"))
POSITION_READ_S = float(_cfg("POSITION_READ_S"))
REPORT_SNAPSHOT_S = float(_cfg("REPORT_SNAPSHOT_S"))
STATE_WRITE_S = float(_cfg("STATE_WRITE_S"))
_lease = _cfg("PANEL_LEASE_S")
PANEL_LEASE_S = None if _lease is None else float(_lease)
# the names this project / strategy override (the banner lists them)
PROJECT_OVERRIDES = sorted(n for n in ENGINE_SETTING_NAMES if hasattr(_project, n)
                           and getattr(_project, n) != getattr(_base, n))
ENGINE_OVERRIDES = sorted(n for n in ENGINE_SETTING_NAMES if hasattr(_settings, n))

STATE_FILE = STRATEGY_DIR / "bot_state.json"
BOOK_FILE = STRATEGY_DIR / "position_state.json"
STOP_FILE = Path(os.environ.get("ATJ_STOP_FILE") or (STRATEGY_DIR / "stop.signal"))
PANEL_HEARTBEAT_FILE = (Path(os.environ["ATJ_PANEL_HEARTBEAT"])
                        if os.environ.get("ATJ_PANEL_HEARTBEAT") else None)
#: a fill this much older than the bot's start is a replay of the past
FILL_REPLAY_GRACE_S = 5.0
#: an order the venue no longer lists, placed longer ago than this, is gone
GONE_AFTER_S = 5.0
#: market-order venues: a refused order's key is not fired again for this long
MARKET_REFUSED_HOLD_S = 30.0
#: ...and after a fill the venue's position is not read back for this long
#: (the fill is booked from the order's answer; a read before the broker
#: lists the ticket would undo it and fire the order twice)
MARKET_SETTLE_S = 10.0


def _risk_zone():
    try:
        w = _ws.current(STRATEGY_DIR)
        return _clock.zone_name(w), _clock.zone(w)
    except Exception:                                        # noqa: BLE001
        return "", None


RISK_TZ_NAME, RISK_TZ = _risk_zone()


def _day(ts: Optional[float] = None) -> str:
    return _clock.day_key(ts, tz=RISK_TZ)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def _atomic_write(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


class _StartupStopped(Exception):
    """A stop arrived while the bot was still starting."""


class SingleExchangeEngine:
    """Subclass and implement :meth:`quotes`; see the module docstring."""

    STRATEGY_KEY = "single"
    STRATEGY_LABEL = "single-exchange bot"

    # ── what a strategy writes ───────────────────────────────────────────────
    def quotes(self) -> list[Quote]:
        """The orders that should rest NOW (keyed; absolute prices)."""
        raise NotImplementedError("a single-exchange strategy implements quotes()")

    def state(self) -> dict:
        """Strategy figures for the heartbeat (JSON values)."""
        return {}

    def banner_lines(self) -> list[str]:
        return []

    def on_fill(self, side: str, units: float, price: float, key: str) -> None:
        """Called after each of this bot's fills is booked (optional)."""

    # ── construction ─────────────────────────────────────────────────────────
    def __init__(self) -> None:
        from atjte.engines.arb.venue import Venue
        self.venue = Venue(EXCHANGE_ID, SYMBOL_VENUE, client_path=VENUE_CLIENT,
                           client_options={**VENUE_CLIENT_OPTIONS,
                                           **({"account": ACCOUNT} if ACCOUNT and
                                              "account" not in VENUE_CLIENT_OPTIONS else {}),
                                           "client_name": f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}",
                                           "symbol": SYMBOL_VENUE, "log": _log},
                           base_inventory=BASE_INVENTORY_UNITS)
        self.feed = None
        self.reporter: Optional[_reporting.Reporter] = None
        self.fill_q: "queue.Queue" = queue.Queue()
        self._seen_fills: set[str] = set()
        self._wake = threading.Event()
        self.live: dict[str, Live] = {}
        self.intended: list[Quote] = []
        self.pos_units = 0.0
        self._pos_read_t = 0.0
        self._orders_read_t = 0.0
        self.start_ts = time.time()
        self._started_utc = _utcnow()
        self.book = DayBook(day=_day())
        self.gate_reason: Optional[str] = None
        self.limit_reasons: list[str] = []
        self.clamp_notes: list[str] = []
        self.last_error = ""
        self.message = ""
        self._shutdown = False
        self._state_t = 0.0
        self._ops: list[float] = []
        self._last_msgs: dict[str, str] = {}
        self._panel_seen_t: Optional[float] = None
        self._instance_lock = None
        #: the venue takes market orders only (set at connect)
        self.market_mode = False
        self._held: dict[str, float] = {}
        self._settle_until = 0.0
        self.counters = {"placed": 0, "amended": 0, "cancelled": 0, "fills": 0,
                         "rejected": 0, "errors": 0}

    # ── helpers a strategy uses ──────────────────────────────────────────────
    def log_once(self, key: str, msg: str) -> None:
        if self._last_msgs.get(key) != msg:
            self._last_msgs[key] = msg
            _log(msg)

    def now(self) -> float:
        """The time (epoch seconds). Use it in place of ``time.time()``: the
        backtester (:mod:`atjte.backtester`) replays it bar by bar."""
        return time.time()

    def ticker(self):
        return self.feed.get_ticker() if self.feed is not None else None

    def mid(self) -> Optional[float]:
        t = self.ticker()
        if t is None or not t.bid or not t.ask:
            return None
        return (float(t.bid) + float(t.ask)) / 2.0

    def min_order_size(self) -> float:
        return max(float(self.venue.amount_min or 0.0), 1e-9)

    @property
    def tick_size(self) -> Optional[float]:
        try:
            m = self.venue.exchange.market(SYMBOL_VENUE)
            p = (m.get("precision") or {}).get("price")
            return float(p) if p else None
        except Exception:                                    # noqa: BLE001
            return None

    # ── the run ──────────────────────────────────────────────────────────────
    def run(self) -> int:
        try:
            self.startup()
        except _StartupStopped:
            return 0
        rc = 0
        try:
            while not self._shutdown:
                self._loop_once()
                self._wake.wait(QUOTE_INTERVAL_S)
                self._wake.clear()
        except KeyboardInterrupt:
            _log("interrupted")
        except Exception as e:                               # noqa: BLE001
            _log(f"FATAL: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            self.last_error = f"{type(e).__name__}: {e}"
            rc = 1
        finally:
            self.teardown()
        return rc

    def _banner(self) -> None:
        _log(f"{self.STRATEGY_LABEL} — {SYMBOL_VENUE} on {EXCHANGE_ID}, "
             f"{'LIVE' if LIVE_TRADING else 'DRY RUN (no order is sent)'}"
             f"{', CLOSE-ONLY' if CLOSE_ONLY else ''}")
        cap = lambda v: "uncapped" if v is None else f"{float(v):g} {UNIT_LABEL}"  # noqa: E731
        _log(f"limits: long {cap(MAX_POSITION_UNITS)}, short {cap(MAX_SHORT_UNITS)}, "
             f"daily loss {MAX_DAILY_LOSS_USD}, daily volume {MAX_DAILY_VOLUME_USD} "
             f"(risk day: {RISK_TZ_NAME or 'machine local'})")
        if PROJECT_OVERRIDES or ENGINE_OVERRIDES:
            _log(f"overrides: project {PROJECT_OVERRIDES or '-'}, strategy "
                 f"{ENGINE_OVERRIDES or '-'}")
        for line in self.banner_lines() or ():
            _log(str(line))

    def _assert_limits(self) -> None:
        if not LIVE_TRADING:
            return
        missing = [n for n, v in (("MAX_POSITION_UNITS", MAX_POSITION_UNITS),
                                  ("MAX_DAILY_LOSS_USD", MAX_DAILY_LOSS_USD)) if v is None]
        if missing:
            raise RuntimeError(f"a LIVE single-exchange bot needs {' and '.join(missing)} "
                               f"set — refusing to start without them")

    def _stop_reason(self) -> Optional[str]:
        if STOP_FILE.exists():
            return f"stop signal ({STOP_FILE.name})"
        age = self._panel_lease_age(time.time())
        if age is not None:
            return f"the panel is silent for {age:.0f}s (PANEL_LEASE_S)"
        return None

    def _panel_lease_age(self, now: float) -> Optional[float]:
        if PANEL_HEARTBEAT_FILE is None or not PANEL_LEASE_S:
            return None
        if self._panel_seen_t is None:
            self._panel_seen_t = now
        try:
            beat = float(json.loads(PANEL_HEARTBEAT_FILE.read_text(encoding="utf-8"))["ts"])
            self._panel_seen_t = max(self._panel_seen_t, beat)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        age = now - self._panel_seen_t
        return age if age > PANEL_LEASE_S else None

    def startup(self) -> None:
        self._banner()
        self._assert_limits()
        self._instance_lock = _InstanceLock(STRATEGY_DIR).acquire()
        if STOP_FILE.exists():
            try:
                STOP_FILE.unlink()
            except OSError:
                pass
        from atjte.clients.gateway.base import GatewayWaitStopped
        try:
            self.venue.client.stop_wait = self._stop_reason
        except AttributeError:
            pass
        try:
            self.venue.connect()
        except GatewayWaitStopped as e:
            _log(f"{e} while waiting for the venue's gateway — shutting down")
            raise _StartupStopped() from None
        if MARKET_KIND in ("spot", "swap") and self.venue.kind != MARKET_KIND:
            raise RuntimeError(f"MARKET_KIND is {MARKET_KIND!r} but {SYMBOL_VENUE} on "
                               f"{EXCHANGE_ID} is a {self.venue.kind!r} market")
        _log(f"venue: {self.venue.market_line()}")
        self.market_mode = bool(getattr(self.venue.client, "market_orders", False))
        if self.market_mode:
            _log("order path: MARKET orders only — nothing rests; a wanted order fires "
                 "once the touch reaches its price, its answer is the fill")
        self.reporter = _reporting.Reporter(
            STRATEGY_DIR, {"strategy": self.STRATEGY_KEY, "strategy_dir": STRATEGY_DIR.name,
                           "project": PROJECT_DIR.name, "engine": "single",
                           "exchange": EXCHANGE_ID, "symbol_venue": SYMBOL_VENUE,
                           "symbol_mt5": None, "magic": None},
            snapshot_interval_s=REPORT_SNAPSHOT_S, log=_log)
        self._read_position(force=True)
        self._load_book()
        self.reporter.seed_once(self.pos_units, getattr(self.venue, "entry_px", None),
                                None, None)
        if LIVE_TRADING:
            self._cancel_strays(at_start=True)
        self.feed = self.venue.client.make_feed(on_fill=self._on_fill_push,
                                                on_ticker=self._wake.set)
        self.feed.start()
        t0 = time.time()
        while self.feed.get_ticker() is None and time.time() - t0 < 10.0:
            if self._stop_reason():
                raise _StartupStopped()
            time.sleep(0.25)
        _log(f"feed: {'ticker live' if self.feed.get_ticker() else 'no ticker yet'}"
             f"{'' if self.feed.private_ok else ', fills stream not confirmed yet'}; "
             f"order ops: {self.venue.order_ops}")

    # ── one turn ─────────────────────────────────────────────────────────────
    def _loop_once(self) -> None:
        now = time.time()
        why = self._stop_reason()
        if why:
            _log(f"stopping: {why}")
            self._shutdown = True
            return
        self._drain_fills()
        self._roll_day(now)
        self._read_position()
        self._read_orders(now)
        self.gate_reason = self._gate()
        if self.gate_reason:
            self.log_once("gate", f"not quoting: {self.gate_reason}")
            self._pull_all("gate: " + self.gate_reason)
            self.intended = []
        else:
            self._last_msgs.pop("gate", None)
            self._quote(now)
        self._write_state(now)
        self._report(now)

    def _gate(self) -> Optional[str]:
        """Websocket or sleep (see the module docstring)."""
        f = self.feed
        if f.get_ticker() is None:
            return "no ticker yet" + (f" ({f.ticker_error})" if getattr(f, "ticker_error", "") else "")
        if not f.public_ok:
            return f"public stream down — {f.public_reason}"
        if f.ticker_age_s > VENUE_TICKER_STALE_S:
            return f"ticker unchanged for >{VENUE_TICKER_STALE_S:g}s (VENUE_TICKER_STALE_S)"
        if getattr(f, "private_enabled", True) and not f.private_ok:
            return f"fills stream down — {f.private_reason}"
        if LIVE_TRADING and not self.venue.order_transport_ready:
            return (f"order path ({self.venue.order_ops}) down — "
                    f"{self.venue.order_transport_reason or 'no reason given'}")
        return None

    def _quote(self, now: float) -> None:
        try:
            wanted = list(self.quotes() or [])
        except Exception as e:                               # noqa: BLE001
            self.counters["errors"] += 1
            self.last_error = f"quotes(): {type(e).__name__}: {e}"
            self.log_once("quotes_err", f"ERROR in quotes() — quotes pulled: {self.last_error}")
            self._pull_all("strategy error")
            self.intended = []
            return
        bad = [w for w in (check_quote(q) for q in wanted) if w]
        if bad:
            self.last_error = "; ".join(bad)
            self.log_once("quotes_bad", f"ERROR: quotes() returned bad orders — pulled: "
                                        f"{self.last_error}")
            self._pull_all("bad orders")
            self.intended = []
            return
        mid = self.mid()
        self.limit_reasons = limit_reasons(
            self.book, self.book.pnl(self.pos_units, mid),
            max_loss=MAX_DAILY_LOSS_USD, max_volume=MAX_DAILY_VOLUME_USD)
        if self.limit_reasons and not self.book.halted:
            self.book.halted = "; ".join(self.limit_reasons)
            _log(f"daily limit: {self.book.halted} — close-only until the next risk day")
            self._save_book()
        close_only = CLOSE_ONLY or bool(self.book.halted)
        rounded = []
        for q in wanted:
            try:
                price = self.venue.price_to_precision(q.price)
                size = self.venue.amount_to_precision(q.size)
            except Exception:                                # noqa: BLE001
                price, size = q.price, q.size
            rounded.append(Quote(q.key, q.side, float(price), float(size), q.purpose,
                                 q.post_only))
        final, notes = clamp(rounded, self.pos_units, max_long=MAX_POSITION_UNITS,
                             max_short=MAX_SHORT_UNITS, close_only=close_only,
                             min_size=self.min_order_size())
        self.clamp_notes = notes
        self.intended = final
        if not LIVE_TRADING:
            return
        if self.market_mode:
            self._fire(final, now)
            return
        place, amend, cancel = diff(final, self.live, price_tol=REQUOTE_MIN_MOVE)
        # cancels first (they free room under the caps), then the rest
        for lv in cancel:
            if not self._op_ok():
                return
            self._cancel(lv, "not wanted")
        for lv, q in amend:
            if not self._op_ok():
                return
            self._amend(lv, q)
        for q in place:
            if not self._op_ok():
                return
            self._place(q)

    def _op_ok(self) -> bool:
        """The order-op budget (ORDER_OPS_PER_S over a 1 s window)."""
        now = time.time()
        self._ops = [t for t in self._ops if now - t < 1.0]
        if len(self._ops) >= max(1.0, ORDER_OPS_PER_S):
            return False
        self._ops.append(now)
        return True

    # ── order operations (LIVE only) ─────────────────────────────────────────
    def _event(self, action: str, **kw) -> None:
        if self.reporter is not None:
            self.reporter.record_order({"ts": time.time(), "action": action, **kw})

    def _place(self, q: Quote) -> None:
        t0 = time.perf_counter()
        try:
            o = self.venue.place_limit(q.side, q.size, q.price, post_only=q.post_only,
                                       reduce_only=(q.purpose == "exit"))
        except Exception as e:                               # noqa: BLE001
            self.counters["rejected"] += 1
            self.log_once(f"place:{q.key}", f"place {q.key} {q.side} {q.size:g}@{q.price:g} "
                                            f"refused: {e}")
            self._event("place", key=q.key, side=q.side, price=q.price, amount=q.size,
                        result="failed", msg=str(e)[:300])
            return
        self.counters["placed"] += 1
        self._last_msgs.pop(f"place:{q.key}", None)
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, str(o.order_id), q.purpose,
                                placed_ts=time.time())
        self._event("place", key=q.key, side=q.side, price=q.price, amount=q.size,
                    order_id=str(o.order_id), result="ok",
                    ms=round((time.perf_counter() - t0) * 1000, 1))

    def _fire(self, wanted: list[Quote], now: float) -> None:
        """Market-order venue: the first wanted order the touch has reached,
        as one market order (one per turn: the next turn sees the fill)."""
        t = self.ticker()
        bid = float(t.bid) if t is not None and t.bid else None
        ask = float(t.ask) if t is not None and t.ask else None
        for q in wanted:
            if self._held.get(q.key, 0.0) > now or not marketable(q, bid, ask):
                continue
            if not self._op_ok():
                return
            self._send_market(q, bid, ask)
            return

    def _send_market(self, q: Quote, bid: Optional[float], ask: Optional[float]) -> None:
        t0 = time.perf_counter()
        try:
            o = self.venue.place_market(q.side, q.size)
            filled = float(self.venue.to_units(float(o.filled or 0.0)))
        except Exception as e:                               # noqa: BLE001
            o, filled, err = None, 0.0, str(e)
        else:
            raw = o.raw if isinstance(o.raw, dict) else {}
            err = "" if filled > 0 else str(raw.get("comment") or raw.get("retcode")
                                            or "nothing filled")
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if filled <= 0:
            self.counters["rejected"] += 1
            self._held[q.key] = time.time() + MARKET_REFUSED_HOLD_S
            self.log_once(f"market:{q.key}", f"market {q.key} {q.side} {q.size:g} refused: "
                                             f"{err} — not sent again for "
                                             f"{MARKET_REFUSED_HOLD_S:.0f} s")
            self._event("market", key=q.key, side=q.side, price=q.price, amount=q.size,
                        result="failed", msg=err[:300], ms=ms)
            return
        self._last_msgs.pop(f"market:{q.key}", None)
        self.counters["placed"] += 1
        price = float(o.price or 0.0) or ((ask if q.side == "buy" else bid) or q.price)
        oid = str(o.order_id or "")
        self._event("market", key=q.key, side=q.side, price=price, amount=filled,
                    order_id=oid, result="ok", ms=ms)
        self._settle_until = time.time() + MARKET_SETTLE_S
        self._book(side=q.side, units=filled, price=price, fee=None,
                   trade_id=f"mkt-{oid or int(time.time() * 1000)}", order_id=oid,
                   ts=time.time(), key=q.key, purpose=q.purpose, taker_or_maker="taker",
                   source="order")

    def _cancel(self, lv: Live, why: str) -> bool:
        try:
            self.venue.cancel(lv.order_id)
            ok = True
        except Exception as e:                               # noqa: BLE001
            ok = False
            self.counters["errors"] += 1
            self.log_once(f"cancel:{lv.key}", f"cancel {lv.key} ({lv.order_id}) failed: {e}")
        if ok:
            self.counters["cancelled"] += 1
            self.live.pop(lv.key, None)
        self._event("cancel", key=lv.key, side=lv.side, price=lv.price,
                    order_id=lv.order_id, result="ok" if ok else "failed", reason=why)
        return ok

    def _amend(self, lv: Live, q: Quote) -> None:
        if not self.venue.can_amend:
            if self._cancel(lv, "re-price (no amend on this path)"):
                self._place(q)
            return
        try:
            res = self.venue.edit_limit(lv.order_id, q.side, q.price, q.size)
        except Exception as e:                               # noqa: BLE001
            self.counters["errors"] += 1
            self.log_once(f"amend:{lv.key}", f"amend {lv.key} failed ({e}) — cancel + place")
            if self._cancel(lv, "amend failed"):
                self._place(q)
            return
        new_id = str((res or {}).get("id") or lv.order_id)
        self.counters["amended"] += 1
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, new_id, q.purpose,
                                placed_ts=time.time())
        self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                    order_id=new_id, result="ok")

    def _pull_all(self, why: str) -> None:
        if not LIVE_TRADING:
            return
        for lv in list(self.live.values()):
            self._cancel(lv, why)

    def _cancel_strays(self, at_start: bool = False) -> None:
        """Cancel every open order on the symbol this bot does not track
        (at start: all of them — the bot starts from a clean book)."""
        try:
            opens = self.venue.open_orders()
        except Exception as e:                               # noqa: BLE001
            _log(f"WARNING: could not list open orders: {e}")
            return
        ours = {lv.order_id for lv in self.live.values()}
        for o in opens:
            if str(o.order_id) in ours:
                continue
            _log(f"cancelling {'stray' if not at_start else 'leftover'} {SYMBOL_VENUE} order "
                 f"{o.order_id} ({o.side.value} {o.remaining}@{o.price})")
            try:
                self.venue.cancel(o.order_id)
            except Exception as e:                           # noqa: BLE001
                _log(f"WARNING: cancel {o.order_id} failed: {e}")

    # ── reads ────────────────────────────────────────────────────────────────
    def _read_position(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._pos_read_t < POSITION_READ_S
                          or now < self._settle_until):
            return
        self._pos_read_t = now
        try:
            self.venue.read_position()
        except Exception as e:                               # noqa: BLE001
            self.log_once("pos_read", f"position read failed: {e}")
            return
        self._last_msgs.pop("pos_read", None)
        pos = float(self.venue.position_units or 0.0)
        if abs(pos - self.pos_units) > 1e-9 and not force:
            _log(f"position read {pos:g} {UNIT_LABEL} (booked {self.pos_units:g}) — the "
                 f"venue's figure kept")
        self.pos_units = pos

    def _read_orders(self, now: float) -> None:
        """Drop tracked orders the venue no longer lists (filled or
        cancelled — their fills come on the stream) and cancel strays."""
        if not LIVE_TRADING or now - self._orders_read_t < POSITION_READ_S:
            return
        self._orders_read_t = now
        try:
            opens = {str(o.order_id) for o in self.venue.open_orders()}
        except Exception as e:                               # noqa: BLE001
            self.log_once("orders_read", f"open-orders read failed: {e}")
            return
        for key, lv in list(self.live.items()):
            if lv.order_id not in opens and now - lv.placed_ts > GONE_AFTER_S:
                self.live.pop(key, None)
        self._cancel_strays()

    # ── fills ────────────────────────────────────────────────────────────────
    def _on_fill_push(self, tr) -> None:
        """Feed thread: queue the fill, wake the loop."""
        self.fill_q.put(tr)
        self._wake.set()

    def _drain_fills(self) -> None:
        while True:
            try:
                tr = self.fill_q.get_nowait()
            except queue.Empty:
                return
            try:
                self._book_fill(tr)
            except Exception as e:                           # noqa: BLE001
                self.counters["errors"] += 1
                _log(f"ERROR booking fill {getattr(tr, 'trade_id', '?')}: {e}")

    def _book_fill(self, tr) -> None:
        if tr.symbol and tr.symbol != SYMBOL_VENUE:
            return
        ts = tr.timestamp.timestamp() if tr.timestamp else time.time()
        if ts < self.start_ts - FILL_REPLAY_GRACE_S:
            return                       # a replay of a fill from before this run
        side = "buy" if tr.side == OrderSide.BUY else "sell"
        units = float(self.venue.to_units(float(tr.amount)))
        price = float(tr.price)
        lv = next((x for x in self.live.values() if x.order_id == str(tr.order_id)), None)
        self._book(side=side, units=units, price=price, fee=self._fee_quote(tr, price),
                   trade_id=str(tr.trade_id), order_id=tr.order_id, ts=ts,
                   key=lv.key if lv else "", purpose=lv.purpose if lv else "",
                   taker_or_maker=getattr(tr, "taker_or_maker", "") or "", source="ws", lv=lv)

    def _book(self, *, side: str, units: float, price: float, fee: Optional[float],
              trade_id: str, order_id, ts: float, key: str, purpose: str,
              taker_or_maker: str, source: str, lv: Optional[Live] = None) -> None:
        """One of this bot's fills: on file, in the position and the risk day."""
        rec = _reporting.fill_record(EXCHANGE_ID, trade_id=trade_id, ts=ts, side=side,
                                     amount=units, price=price, symbol=SYMBOL_VENUE,
                                     fee_usd=fee, order_id=order_id, source=source, key=key,
                                     purpose=purpose, taker_or_maker=taker_or_maker)
        tid = str(trade_id)
        if tid in self._seen_fills:
            return                       # a re-delivery of a fill already booked
        self._seen_fills.add(tid)
        if self.reporter is not None:
            # best-effort: False is also "already on file" (a fill from before
            # this run is cut by the replay grace above) — a failed write must
            # never keep a fill out of the position and the risk day
            self.reporter.record_fill(rec)
        self.counters["fills"] += 1
        self.pos_units += units if side == "buy" else -units
        self.book.fill(side, units, price, fee or 0.0)
        self._save_book()
        if lv is not None:
            lv.size -= units
            lv.filled += units
            if lv.size <= 1e-9:
                self.live.pop(lv.key, None)
        _log(f"FILL {side} {units:g} {UNIT_LABEL} @ {price:g} ({key or 'order ' + str(order_id)})"
             f" — position {self.pos_units:g}")
        try:
            self.on_fill(side, units, price, key)
        except Exception as e:                               # noqa: BLE001
            _log(f"ERROR in on_fill(): {e}")

    def _fee_quote(self, tr, price: float) -> Optional[float]:
        """The fill's fee in the quote currency where it can be told."""
        if tr.fee is None:
            return None
        ccy = str(tr.fee_currency or "").upper()
        if not ccy or ccy == str(self.venue.quote).upper() or ccy in _reporting.STABLE_USD:
            return float(tr.fee)
        if ccy == str(self.venue.base).upper():
            return float(tr.fee) * price
        return None

    # ── the risk day ─────────────────────────────────────────────────────────
    def _load_book(self) -> None:
        try:
            d = json.loads(BOOK_FILE.read_text(encoding="utf-8")).get("day_book") or {}
        except (OSError, ValueError):
            d = {}
        if d.get("day") == _day():
            self.book = DayBook.from_dict(d)
            if self.book.halted:
                _log(f"daily limit already reached today: {self.book.halted} — close-only")
        else:
            self.book = DayBook(day=_day(), pos0=self.pos_units, mid0=None)

    def _save_book(self) -> None:
        try:
            _atomic_write(BOOK_FILE, {"engine": "single", "ts_utc": _utcnow(),
                                      "position_units": self.pos_units,
                                      "day_book": self.book.to_dict()})
        except OSError as e:
            self.log_once("book_io", f"cannot write {BOOK_FILE.name}: {e}")

    def _roll_day(self, now: float) -> None:
        mid = self.mid()
        if self.book.day != _day(now):
            pnl = self.book.pnl(self.pos_units, mid)
            _log(f"risk day {self.book.day} closed: PnL {pnl if pnl is None else round(pnl, 2)}, "
                 f"volume {self.book.notional:,.0f}" + (" — limits reset" if self.book.halted else ""))
            self.book = DayBook(day=_day(now), pos0=self.pos_units, mid0=mid)
            self._save_book()
        elif self.book.mid0 is None and mid is not None:
            self.book.mid0, self.book.pos0 = mid, self.pos_units
            self._save_book()

    # ── monitoring ───────────────────────────────────────────────────────────
    def _write_state(self, now: float, force: bool = False) -> None:
        if not force and now - self._state_t < STATE_WRITE_S:
            return
        self._state_t = now
        t = self.ticker()
        mid = self.mid()
        try:
            extra = dict(self.state() or {})
        except Exception as e:                               # noqa: BLE001
            extra = {"error": f"state(): {e}"}
        close_reasons = (["CLOSE_ONLY"] if CLOSE_ONLY else []) + \
            ([self.book.halted] if self.book.halted else [])
        state = {
            "ts_utc": _utcnow(), "engine": "single", "strategy": self.STRATEGY_KEY,
            "strategy_dir": STRATEGY_DIR.name, "project": PROJECT_DIR.name,
            "pid": os.getpid(), "alive": not self._shutdown, "started_utc": self._started_utc,
            "live_trading": LIVE_TRADING, "read_only": False, "session_open": True,
            "order_mode": "market" if self.market_mode else "limit",
            # no hedge leg: nothing to be out of parity with
            "hedge_ok": True, "hedge": None,
            "venue": {"symbol": SYMBOL_VENUE, "venue": EXCHANGE_ID,
                      "bid": t.bid if t else None, "ask": t.ask if t else None,
                      "order_ops": getattr(self.venue, "order_ops", "gateway"),
                      "feed": self.feed.status() if self.feed is not None else None},
            "pos_units": round(self.pos_units, 8), "unit_label": UNIT_LABEL,
            "quoting": self.gate_reason is None, "message": self.gate_reason or "",
            "close_only_reasons": close_reasons,
            "risk": {"day": self.book.day, "pnl": self.book.pnl(self.pos_units, mid),
                     "volume": self.book.notional, "fees": self.book.fees,
                     "fills": self.book.fills, "halted": self.book.halted,
                     "max_daily_loss": MAX_DAILY_LOSS_USD,
                     "max_daily_volume": MAX_DAILY_VOLUME_USD,
                     "max_long": MAX_POSITION_UNITS, "max_short": MAX_SHORT_UNITS},
            "orders": [{"key": lv.key, "side": lv.side, "price": lv.price, "size": lv.size,
                        "id": lv.order_id, "purpose": lv.purpose} for lv in self.live.values()],
            "intended": [{"key": q.key, "side": q.side, "price": q.price, "size": q.size,
                          "purpose": q.purpose} for q in self.intended],
            "clamped": self.clamp_notes, "counters": dict(self.counters),
            "last_error": self.last_error, "custom": extra,
        }
        try:
            _atomic_write(STATE_FILE, state)
        except OSError as e:
            self.log_once("state_io", f"cannot write {STATE_FILE.name}: {e}")

    def _venue_block(self) -> dict:
        t = self.ticker()
        mid = self.mid()
        return {"id": EXCHANGE_ID, "symbol": SYMBOL_VENUE, "market_kind": self.venue.kind,
                "unit_label": UNIT_LABEL, "base": self.venue.base, "quote": self.venue.quote,
                "contract_size": getattr(self.venue, "contract_size", None), "ts": time.time(),
                "top": ({"bid": t.bid, "ask": t.ask, "mid": mid, "ts": time.time()}
                        if t else None),
                "position": {"size": self.pos_units,
                             "entry_price": getattr(self.venue, "entry_px", None),
                             "unrealized_pnl": getattr(self.venue, "upnl", None),
                             "liquidation_price": getattr(self.venue, "liq_px", None),
                             "ts": self._pos_read_t},
                "margin": None, "balances": None, "funding": None,
                "open_orders": [{"id": lv.order_id, "side": lv.side, "price": lv.price,
                                 "amount": lv.size, "remaining": lv.size,
                                 "reduce_only": lv.purpose == "exit", "key": lv.key,
                                 "purpose": lv.purpose, "level": None}
                                for lv in self.live.values()]}

    @staticmethod
    def _no_hedge_block() -> dict:
        return {"symbol": None, "magic": None, "ok": True, "contract": None,
                "hedge_ratio": None, "ts": time.time(), "account": None, "top": None,
                "positions": []}

    def _report(self, now: float) -> None:
        if self.reporter is None:
            return
        self.reporter.mark(now, self.mid(), None, venue_live=self.gate_reason is None)
        if self.reporter.due(now):
            self.reporter.snapshot(self._venue_block(), self._no_hedge_block(),
                                   live_trading=LIVE_TRADING, now=now)

    # ── teardown ─────────────────────────────────────────────────────────────
    def teardown(self) -> None:
        self._shutdown = True
        if LIVE_TRADING and self.venue.client is not None:
            for lv in list(self.live.values()):
                self._cancel(lv, "shutdown")
            self._cancel_strays()
        try:
            self._write_state(time.time(), force=True)
        except Exception:                                    # noqa: BLE001
            pass
        if self.reporter is not None:
            try:
                self.reporter.close(self._venue_block(), self._no_hedge_block(),
                                    live_trading=LIVE_TRADING)
            except Exception:                                # noqa: BLE001
                pass
        for fn in (lambda: self.feed.stop() if self.feed else None, self.venue.disconnect,
                   lambda: self._instance_lock.close() if self._instance_lock else None):
            try:
                fn()
            except Exception:                                # noqa: BLE001
                pass
        _log("stopped")


#: the module's base class under the SDK's name (``atjte.sdk.single_exchange``)
__all__ = ["SingleExchangeEngine", "Quote", "LIVE_TRADING", "SYMBOL_VENUE", "EXCHANGE_ID",
           "UNIT_LABEL"]
