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
from collections import deque
import traceback
from dataclasses import dataclass
from dataclasses import replace as _replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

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
from .logic import (DayBook, Live, Quote, check_quote, clamp, day_totals, diff,
                    drawdown_limit, limit_reasons, marketable)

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
#: spot: "balanced" = the position is the base held minus HALF the pair's
#: value ((base + quote / mid) / 2, re-read with every balance): flat at a
#: 50 / 50 split; "fixed" = minus BASE_INVENTORY_UNITS
INVENTORY_TARGET = str(_cfg("INVENTORY_TARGET") or "fixed").strip().lower()
if INVENTORY_TARGET not in ("fixed", "balanced"):
    raise SystemExit(f"INVENTORY_TARGET = {INVENTORY_TARGET!r}: 'fixed' or 'balanced'")
BALANCED = INVENTORY_TARGET == "balanced"
INVENTORY_TARGET_STEP = float(_cfg("INVENTORY_TARGET_STEP") or 0.0)
MAX_POSITION_UNITS = _cfg("MAX_POSITION_UNITS")
MAX_SHORT_UNITS = _cfg("MAX_SHORT_UNITS")
if MAX_SHORT_UNITS is None:
    MAX_SHORT_UNITS = MAX_POSITION_UNITS
MAX_DAILY_LOSS_USD = _cfg("MAX_DAILY_LOSS_USD")
REQUIRE_DAILY_LOSS_LIMIT = bool(_cfg("REQUIRE_DAILY_LOSS_LIMIT"))
REQUIRE_POSITION_CAP = bool(_cfg("REQUIRE_POSITION_CAP"))
MAX_DAILY_VOLUME_USD = _cfg("MAX_DAILY_VOLUME_USD")
DAILY_VOLUME_ACTION = str(_cfg("DAILY_VOLUME_ACTION") or "close_only").lower()
#: a fill that pays a commission stops all trading until a restart
HALT_ON_FEE = bool(_cfg("HALT_ON_FEE"))
MAX_DAILY_DRAWDOWN_USD = _cfg("MAX_DAILY_DRAWDOWN_USD")
_UNSET = object()


def _raw_fee(tr) -> Optional[float]:
    """A fill's fee as the venue charged it, in its own coin (None: not told)."""
    try:
        return None if tr.fee is None else float(tr.fee)
    except (TypeError, ValueError):
        return None
if DAILY_VOLUME_ACTION not in ("close_only", "stop"):
    raise RuntimeError(f"DAILY_VOLUME_ACTION {DAILY_VOLUME_ACTION!r}: 'close_only' or 'stop'")
# the longest wait for a websocket event; a pass the clock starts only polls
# (stop signal, fills, position, gate, heartbeat) and only CANCELS: orders are
# placed and amended on events. QUOTE_INTERVAL_S: its old name, still read
_files = (_settings, _project)
_old_interval = next((m.QUOTE_INTERVAL_S for m in _files if hasattr(m, "QUOTE_INTERVAL_S")), None)
if _old_interval is not None and not any(hasattr(m, "POLL_INTERVAL_S") for m in _files):
    POLL_INTERVAL_S = float(_old_interval)
else:
    POLL_INTERVAL_S = float(_cfg("POLL_INTERVAL_S"))
REQUOTE_MIN_MOVE = float(_cfg("REQUOTE_MIN_MOVE") or 0.0)
REQUOTE_MIN_MOVE_BPS = float(_cfg("REQUOTE_MIN_MOVE_BPS") or 0.0)
ORDER_OPS_PER_S = float(_cfg("ORDER_OPS_PER_S") or 2.0)
VENUE_TICKER_STALE_S = float(_cfg("VENUE_TICKER_STALE_S"))
POSITION_READ_S = float(_cfg("POSITION_READ_S"))
#: the venue's funding payments of this market read this often (a thread of
#: their own), each booked once in the report (2026-12-17: the panel's
#: positions show them; no single-exchange bot recorded any before)
FUNDING_READ_S = 600.0
#: the start-up check for fills missed while the bot was down: this long
#: after the start, from this long before the last fill on file
CATCH_UP_AFTER_S = 20.0
CATCH_UP_BACK_S = 120.0
#: a fill booked within this long of its time carries the fair value of now
FILL_FAIR_MAX_S = 5.0
#: re-read this far back each time: a late payment is still booked
FUNDING_OVERLAP_S = 3 * 3600.0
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
#: the strategy's figures over time, for its own tabs' line panels
#: (:mod:`atjte.strategy_tabs`): one row every HISTORY_S, trimmed past HISTORY_MAX_BYTES
HISTORY_NAME = "state_history.jsonl"
HISTORY_S = 60.0
HISTORY_MAX_BYTES = 4_000_000
#: what a strategy keeps across restarts (:meth:`SingleExchangeEngine.remember`)
MEMORY_FILE = STRATEGY_DIR / "strategy_memory.json"
STOP_FILE = Path(os.environ.get("ATJ_STOP_FILE") or (STRATEGY_DIR / "stop.signal"))
PANEL_HEARTBEAT_FILE = (Path(os.environ["ATJ_PANEL_HEARTBEAT"])
                        if os.environ.get("ATJ_PANEL_HEARTBEAT") else None)
#: a fill this much older than the bot's start is a replay of the past
FILL_REPLAY_GRACE_S = 5.0
#: an order the venue no longer lists, placed longer ago than this, is gone
GONE_AFTER_S = 5.0
#: an order the venue no longer knows (filled or cancelled) is dropped, and its
#: key is not placed again for this long: a fill, if it filled, comes on the
#: stream first (2026-12-13, Kraken: a post-only amend refused, the order gone,
#: and the bot amended and cancelled it ten times over — "Unknown order" — until
#: MAX_ORDER_ERRORS_IN_A_ROW stopped it)
GONE_HOLD_S = 2.0


def venue_times(res) -> dict:
    """The venue's own timing from an order reply, where it gives one
    (Kraken ws v2: ``time_in`` / ``time_out``, ISO, microseconds — kept in
    the order's ``info`` by the feed). ``venue_ms``: from its engine taking
    the order to its answer; ``venue_in``: when it took it (epoch s)."""
    if not isinstance(res, dict):
        return {}
    src = res.get("info") if isinstance(res.get("info"), dict) else {}
    if not src.get("time_in"):
        src = res
    try:
        t_in = datetime.fromisoformat(str(src["time_in"]).replace("Z", "+00:00"))
        t_out = datetime.fromisoformat(str(src["time_out"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return {}
    return {"venue_ms": round((t_out - t_in).total_seconds() * 1000, 2),
            "venue_in": round(t_in.timestamp(), 6)}


class RateCounter:
    """A model of the venue's per-pair order-rate counter (Kraken's spot
    "trading rate limit"): every new order and every amend adds 1 point, a
    cancel adds a penalty by the order's age, and the counter drains at
    ``decay`` points a second. The venue refuses new orders and amends past
    ``max``; here they wait while the counter is above ``max - reserve``.

    Fitted on 2026-12-13 05:01 (Kraken, Intermediate: max 125, 2.34/s): the
    replay crossed 125 at 05:01:09.6, Kraken's first refusal came 0.7 s later.
    Amends counted 1 point each (an age penalty on amends overshot by far)."""

    #: (age below s, points) for a cancel
    CANCEL_PENALTY = ((5.0, 8.0), (10.0, 6.0), (15.0, 5.0), (45.0, 4.0), (90.0, 2.0),
                      (300.0, 1.0))

    def __init__(self, max_points: float, decay_per_s: float, reserve: float = 0.0,
                 clock: Callable[[], float] = time.monotonic):
        self.max = float(max_points)
        self.decay = max(0.0, float(decay_per_s))
        self.reserve = max(0.0, float(reserve))
        self._clock = clock
        self._v = 0.0
        self._t = clock()
        self.waits = 0

    @property
    def on(self) -> bool:
        return self.max > 0

    def value(self) -> float:
        now = self._clock()
        self._v = max(0.0, self._v - self.decay * (now - self._t))
        self._t = now
        return self._v

    def add(self, points: float) -> None:
        if self.on:
            self._v = self.value() + points

    def cancel_points(self, age_s: Optional[float]) -> float:
        if age_s is None:
            return 0.0
        return next((p for lim, p in self.CANCEL_PENALTY if age_s < lim), 0.0)

    def room(self, points: float = 1.0) -> bool:
        return not self.on or self.value() + points <= self.max - self.reserve

    def wait_s(self, points: float = 1.0) -> float:
        """Seconds until *points* fit again."""
        if not self.on or self.decay <= 0:
            return 0.0
        return max(0.0, (self.value() + points - (self.max - self.reserve)) / self.decay)

    def full(self) -> None:
        """The venue said so: the counter is at its limit."""
        if self.on:
            self.value()
            self._v = max(self._v, self.max)


def rate_limited(what) -> bool:
    """An order op the venue refused for its RATE LIMIT (CCXT's
    RateLimitExceeded, Kraken's "EOrder:Rate limit exceeded")."""
    if isinstance(what, BaseException):
        if any(c.__name__ in ("RateLimitExceeded", "DDoSProtection")
               for c in type(what).__mro__):
            return True
    t = str(what).lower()
    return "ratelimitexceeded" in t or "rate limit exceeded" in t


def stream_down(what) -> bool:
    """An order op the GATEWAY refused because its own stream of the market
    is down ("public market-data stream down", "private stream of account …
    down"): not the order's fault, nor the venue's answer to it."""
    t = str(what).lower()
    return "market-data stream down" in t or ("private stream of account" in t and "down" in t)


def order_gone(e: BaseException) -> bool:
    """The venue says it has no such order (CCXT OrderNotFound, or its text)."""
    names = {c.__name__ for c in type(e).__mro__}
    return "OrderNotFound" in names or "unknown order" in str(e).lower()


def short_of_funds(e) -> bool:
    """The venue refused an order op for the BALANCE (CCXT InsufficientFunds,
    OKX 51008 / 51502 "Insufficient ... balance"): that side is full, which is
    no error — the balances are read again and the side waits."""
    if isinstance(e, BaseException) and any(c.__name__ == "InsufficientFunds"
                                             for c in type(e).__mro__):
        return True
    t = str(e).lower()
    return ("insufficientfunds" in t or "insufficient funds" in t
            or "insufficient" in t and "balance" in t)


#: a side the venue refused for funds: no new order of it for this long, and
#: the balances are read again at once (at most once per this long)
FUNDS_HOLD_S = 3.0
#: market-order venues: a refused order's key is not fired again for this long
MARKET_REFUSED_HOLD_S = 30.0
#: an IOC order's fill awaited this long at most; then the position is read
#: back from the venue (what it holds is what filled) and the market is free
IOC_CONFIRM_S = 10.0
#: an IOC the venue refused is not sent again for this long (the strategy's
#: next cycle may send it again after that)
IOC_REFUSED_HOLD_S = 1.0
#: immediate orders (IOC, market) the venue REFUSED in a row, any market:
#: then trading is disabled until a restart (an order the venue takes, filled
#: or not, starts the count again; one the volume check holds back is not a
#: refusal)
MAX_REFUSED_IN_A_ROW = 3
#: a daily-loss breach halts the day only once the venue's own position read
#: confirms it and it has held this long (s): right after a fill the booked
#: position can lag the account by a whole order, and a mark-to-market of that
#: gap is a phantom loss (2026-12-12: −48.76 recorded for a ~−0.71 day). While
#: it is being confirmed, entries are held back (close-only), nothing is saved.
LOSS_CONFIRM_S = float(_cfg("LOSS_CONFIRM_S") or 5.0)
#: order operations that FAILED in a row, any kind (place, amend, IOC, market;
#: any market): then the bot stops, pulling its orders (0 = never). An order
#: the venue takes starts the count again.
MAX_ORDER_ERRORS_IN_A_ROW = int(float(_cfg("MAX_ORDER_ERRORS_IN_A_ROW") or 0))
#: an amend is sent on a worker thread and the loop goes on: one per order in
#: flight, its reply applied on the loop thread (_drain_amends). A price that
#: moves meanwhile goes out once the reply is in — the latest one, no queue.
#: (2026-12-13, Kraken from London: each amend waited ~75 ms for its reply,
#: and a second order waited behind the first.)
AMEND_NONBLOCKING = bool(_cfg("AMEND_NONBLOCKING"))
#: the venue refused an order op for its rate limit: every order is pulled and
#: nothing is quoted for this long, and the refusal is not an order error.
#: (2026-12-13 05:01, Kraken: BTC +1.2% in a minute, 59 amends in 10 s, the
#: account's order-rate counter full: 10 refusals in a row stopped the bot.)
_rlp = _cfg("RATE_LIMIT_PAUSE_S")
RATE_LIMIT_PAUSE_S = float(15.0 if _rlp is None else _rlp)
#: the gateway refused an order op because its stream of the market is down:
#: no error (MAX_ORDER_ERRORS_IN_A_ROW), nothing new is sent for this long
#: (2026-12-17: OKX's public websocket dropped and USDC/EUR retried its exit
#: ten times in 0.2 s, each refused, and stopped)
STREAM_DOWN_PAUSE_S = 5.0
#: the venue's order-rate counter, tracked here (see RateCounter): amends and
#: new orders wait while it is above max - reserve; cancels always go
RATE_COUNTER_MAX = float(_cfg("RATE_COUNTER_MAX") or 0.0)
RATE_COUNTER_DECAY_PER_S = float(_cfg("RATE_COUNTER_DECAY_PER_S") or 2.34)
_rcr = _cfg("RATE_COUNTER_RESERVE")
RATE_COUNTER_RESERVE = float(10.0 if _rcr is None else _rcr)


class IocTracker:
    """One market's immediate-or-cancel orders (``Quote.ioc``): one at a
    time. After one is sent the market is IN FLIGHT until its fill moves the
    position (the fills stream) — or IOC_CONFIRM_S passes, when the position
    is read back from the venue (a partial fill, nothing filled) — so a
    strategy re-planning every turn never sends the same order twice."""

    def __init__(self) -> None:
        self.flight: Optional[dict] = None
        self.held: dict[str, float] = {}

    def busy(self, pos: float, now: float, reread) -> bool:
        f = self.flight
        if f is None:
            return False
        moved = (pos - f["pos"]) * (1 if f["side"] == "buy" else -1)
        if moved >= f["units"] * 0.999 - 1e-12:
            self.flight = None
            return False
        if now - f["t"] >= IOC_CONFIRM_S:
            reread()                      # what the venue holds is what filled
            self.flight = None
            return False
        return True

    def send(self, eng, venue, q: Quote, pos: float, leg: str = "") -> None:
        now = time.time()
        if self.held.get(q.key, 0.0) > now:
            return
        where = f"leg {leg}: " if leg else ""
        if getattr(eng, "trading_disabled", None) or getattr(eng, "volume_stop", None):
            return                       # disabled this very turn (another market)
        blocked = eng.volume_blocks(q, q.size * q.price)     # before it is sent
        if blocked:
            eng.log_once(f"ioc_volume:{leg}:{q.key}", f"{where}IOC {q.key} {q.side} {q.size:g}@"
                                                      f"{q.price:g} NOT SENT: {blocked}")
            eng._event("ioc", leg=leg, key=q.key, side=q.side, price=q.price, amount=q.size,
                       result="blocked", msg=blocked[:300])
            return
        eng._last_msgs.pop(f"ioc_volume:{leg}:{q.key}", None)
        t0 = time.perf_counter()
        try:
            o = venue.place_ioc(q.side, q.size, q.price, reduce_only=(q.purpose == "exit"))
        except Exception as e:                               # noqa: BLE001
            eng.counters["rejected"] += 1
            self.held[q.key] = now + IOC_REFUSED_HOLD_S
            eng.log_once(f"ioc:{leg}:{q.key}", f"{where}IOC {q.key} {q.side} {q.size:g}@"
                                               f"{q.price:g} refused: {e}")
            eng._event("ioc", leg=leg, key=q.key, side=q.side, price=q.price, amount=q.size,
                       result="failed", msg=str(e)[:300])
            eng.order_refused(f"{where}IOC {q.key} {q.side}: {e}")
            return
        eng._last_msgs.pop(f"ioc:{leg}:{q.key}", None)
        eng.order_taken()
        eng.counters["placed"] += 1
        self.flight = {"side": q.side, "units": q.size, "pos": pos, "t": now, "key": q.key,
                       "notional": q.size * q.price}
        _log(f"{where}IOC {q.key}: {q.side} {q.size:g} {venue.symbol} at {q.price:g} or "
             f"better")
        eng._event("ioc", leg=leg, key=q.key, side=q.side, price=q.price, amount=q.size,
                   order_id=str(getattr(o, "order_id", "") or ""), result="ok",
                   ms=round((time.perf_counter() - t0) * 1000, 1))
#: ...and after a fill the venue's position is not read back for this long
#: (the fill is booked from the order's answer; a read before the broker
#: lists the ticket would undo it and fire the order twice)
MARKET_SETTLE_S = 10.0


def _risk_zone():
    """The risk day's timezone: RISK_TZ (an IANA name, e.g. 'Europe/Prague')
    when set, else the workspace's (else the machine's local)."""
    name = str(_cfg("RISK_TZ") or "").strip()
    if name:
        if name.upper() == "UTC":
            return "UTC", timezone.utc
        from zoneinfo import ZoneInfo
        return name, ZoneInfo(name)                 # a bad name fails the start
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


def _alert(level: str, title: str, text: str, key: str = "") -> None:
    """An alert to the workspace's channels (:mod:`atjte.notify`): the
    phone / PagerDuty. Sent on a thread of its own; never raises."""
    try:
        from atjte import notify
        name = f"{PROJECT_DIR.name}/{STRATEGY_DIR.name}"
        notify.send(level, f"{name}: {title}", text,
                    key=f"bot:{name}:{key or title}", source=name,
                    start=STRATEGY_DIR, log=_log)
    except Exception as e:                                   # noqa: BLE001
        _log(f"notify: not sent ({type(e).__name__}: {e})")


def _gateway_risk_halt() -> Optional[str]:
    """The gateway's risk halt this bot was told of (:mod:`atjte.gateways.risk`)."""
    try:
        from atjte.gateways.fix.client import risk_halt
        return risk_halt()
    except Exception:                                        # noqa: BLE001
        return None


def _atomic_write(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


class _TimedEvent(threading.Event):
    """The loop's wake-up: remembers when it was FIRST set since the last
    clear — the moment a price or a fill asked for a pass. An order op's
    ``wake_ms`` in orders.jsonl is measured from it."""

    def __init__(self) -> None:
        super().__init__()
        self.set_t = 0.0

    def set(self) -> None:
        if not self.is_set():
            self.set_t = time.time()
        super().set()


class AccountReads:
    """The venue's position and open orders, read on a thread of their own
    every POSITION_READ_S, so the quoting loop never waits on a REST read
    (2026-12-13, Kraken: a read could hold an amend up to ~1 s — CCXT
    throttles REST to one call a second).

    The loop TAKES the latest result (``take_position`` / ``take_orders``):
    ``(t0, t1, value)``, ``t0`` when the read was sent, so the engine can
    drop a result older than its own last action. ``lock`` is held around
    ``venue.read_position`` — the engine's own forced reads take it too."""

    def __init__(self, venue, every_s: float, orders: bool,
                 lock: Optional[threading.Lock] = None, clock=time.time) -> None:
        self.venue, self.every_s, self.orders_on = venue, float(every_s), orders
        self.lock = lock or threading.Lock()
        self._clock = clock
        self._mu = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pos = self._orders = None
        self._pos_err = self._orders_err = None
        self.counters = {"position_reads": 0, "orders_reads": 0, "errors": 0}

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="account-reads", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.read_once()
            self._stop.wait(self.every_s)

    def read_once(self) -> None:
        t0 = self._clock()
        try:
            with self.lock:
                self.venue.read_position()
                units = float(self.venue.position_units or 0.0)
        except Exception as e:                               # noqa: BLE001
            self.counters["errors"] += 1
            with self._mu:
                self._pos_err = str(e) or type(e).__name__
        else:
            self.counters["position_reads"] += 1
            with self._mu:
                self._pos, self._pos_err = (t0, self._clock(), units), None
        if not self.orders_on():
            return
        t0 = self._clock()
        try:
            opens = list(self.venue.open_orders())
        except Exception as e:                               # noqa: BLE001
            self.counters["errors"] += 1
            with self._mu:
                self._orders_err = str(e) or type(e).__name__
        else:
            self.counters["orders_reads"] += 1
            with self._mu:
                self._orders, self._orders_err = (t0, self._clock(), opens), None

    def take_position(self):
        """``((t0, t1, units) or None, error or None)`` — each once."""
        with self._mu:
            out = (self._pos, self._pos_err)
            self._pos = self._pos_err = None
        return out

    def take_orders(self):
        """``((t0, t1, [Order]) or None, error or None)`` — each once."""
        with self._mu:
            out = (self._orders, self._orders_err)
            self._orders = self._orders_err = None
        return out


class _StartupStopped(Exception):
    """A stop arrived while the bot was still starting."""


@dataclass(frozen=True)
class LegSpec:
    """An EXTRA market a strategy trades through the SAME gateway as its own
    (:meth:`SingleExchangeEngine.extra_legs`): ``symbol`` the CCXT symbol,
    ``market_kind`` a guard like MARKET_KIND, the caps in base units (a LIVE
    start needs both: 0 = never that side), ``base_inventory`` spot coin
    that is not this leg's position."""
    symbol: str
    market_kind: str = "auto"
    max_long: Optional[float] = None
    max_short: Optional[float] = None
    base_inventory: float = 0.0
    unit_label: str = ""


class _Leg:
    """One extra market: its venue lease on the strategy's gateway, ticker and
    fills stream, resting orders, position (read back from the venue like the
    main market's), risk-day book and report folder
    (``<strategy>/legs/<name>/report``: its fills apart, so each market's
    realized PnL stays its own). Limit orders only. The engine drives it:
    one gate for every market, one close-only, one order-op budget."""

    def __init__(self, eng: "SingleExchangeEngine", name: str, spec: LegSpec) -> None:
        self.eng, self.name, self.spec = eng, name, spec
        self.symbol = spec.symbol
        self.unit = spec.unit_label or UNIT_LABEL
        self.venue = None
        self.feed = None
        self.reporter: Optional[_reporting.Reporter] = None
        self.live: dict[str, Live] = {}
        self.intended: list[Quote] = []
        self.clamp_notes: list[str] = []
        self.pos_units = 0.0
        self._pos_read_t = 0.0
        self._orders_read_t = 0.0
        self.book = DayBook(day=_day())
        self.ioc = IocTracker()

    @property
    def dir(self) -> Path:
        return STRATEGY_DIR / "legs" / self.name

    # ── market data ──────────────────────────────────────────────────────────
    def ticker(self):
        return self.feed.get_ticker() if self.feed is not None else None

    def mid(self) -> Optional[float]:
        t = self.ticker()
        if t is None or not t.bid or not t.ask:
            return None
        return (float(t.bid) + float(t.ask)) / 2.0

    def min_order_size(self) -> float:
        return max(float(getattr(self.venue, "amount_min", 0.0) or 0.0), 1e-9)

    # ── start ────────────────────────────────────────────────────────────────
    def connect(self) -> None:
        from atjte.engines.arb.venue import Venue
        self.venue = Venue(EXCHANGE_ID, self.symbol, client_path=VENUE_CLIENT,
                           client_options={**VENUE_CLIENT_OPTIONS,
                                           **({"account": ACCOUNT} if ACCOUNT and
                                              "account" not in VENUE_CLIENT_OPTIONS else {}),
                                           "client_name": f"{PROJECT_DIR.name}_"
                                                          f"{STRATEGY_DIR.name}_{self.name}",
                                           "symbol": self.symbol, "log": _log},
                           base_inventory=float(self.spec.base_inventory or 0.0))
        try:
            self.venue.client.stop_wait = self.eng._stop_reason
        except AttributeError:
            pass
        self.venue.connect()
        kind = str(self.spec.market_kind or "auto").lower()
        if kind in ("spot", "swap") and self.venue.kind != kind:
            raise RuntimeError(f"leg {self.name}: market_kind is {kind!r} but {self.symbol} "
                               f"on {EXCHANGE_ID} is a {self.venue.kind!r} market")
        if getattr(self.venue.client, "market_orders", False):
            raise RuntimeError(f"leg {self.name}: {self.symbol} takes market orders only — "
                               f"an extra leg rests limit orders")
        _log(f"leg {self.name}: {self.venue.market_line()}")
        self.reporter = _reporting.Reporter(
            self.dir, {"strategy": self.eng.STRATEGY_KEY, "strategy_dir": STRATEGY_DIR.name,
                       "project": PROJECT_DIR.name, "engine": "single", "leg": self.name,
                       "exchange": EXCHANGE_ID, "symbol_venue": self.symbol,
                       "symbol_mt5": None, "magic": None},
            snapshot_interval_s=REPORT_SNAPSHOT_S, log=_log)
        self.read_position(force=True)
        self.reporter.seed_once(self.pos_units, getattr(self.venue, "entry_px", None),
                                None, None)

    def start_feed(self) -> None:
        self.feed = self.venue.client.make_feed(
            on_fill=lambda tr: self.eng._on_fill_push((self.name, tr)),
            on_ticker=self.eng._wake.set)
        self.feed.start()

    def gate(self) -> Optional[str]:
        f = self.feed
        if f is None or f.get_ticker() is None:
            return "no ticker yet"
        if not f.public_ok:
            return f"public stream down — {f.public_reason}"
        if f.ticker_age_s > VENUE_TICKER_STALE_S:
            return f"ticker unchanged for >{VENUE_TICKER_STALE_S:g}s (VENUE_TICKER_STALE_S)"
        if getattr(f, "private_enabled", True) and not f.private_ok:
            if LIVE_TRADING:
                return f"fills stream down — {f.private_reason}"
            # DRY RUN sends nothing and is filled by nothing: it quotes on
            self.eng.log_once("dry_fills", f"fills stream down — {f.private_reason} (DRY RUN quotes "
                                f"on: nothing is sent, so nothing can fill)")
        if LIVE_TRADING and not self.venue.order_transport_ready:
            return (f"order path ({self.venue.order_ops}) down — "
                    f"{self.venue.order_transport_reason or 'no reason given'}")
        return None

    # ── reads ────────────────────────────────────────────────────────────────
    def read_position(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._pos_read_t < POSITION_READ_S:
            return
        self._pos_read_t = now
        try:
            self.venue.read_position()
        except Exception as e:                               # noqa: BLE001
            self.eng.log_once(f"pos_read:{self.name}", f"leg {self.name}: position read "
                                                       f"failed: {e}")
            return
        self.eng._last_msgs.pop(f"pos_read:{self.name}", None)
        pos = float(self.venue.position_units or 0.0)
        if abs(pos - self.pos_units) > 1e-9 and not force:
            _log(f"leg {self.name}: position read {pos:g} {self.unit} (booked "
                 f"{self.pos_units:g}) — the venue's figure kept")
        self.pos_units = pos

    def read_orders(self, now: float) -> None:
        if not LIVE_TRADING or now - self._orders_read_t < POSITION_READ_S:
            return
        self._orders_read_t = now
        try:
            opens = {str(o.order_id) for o in self.venue.open_orders()}
        except Exception as e:                               # noqa: BLE001
            self.eng.log_once(f"orders_read:{self.name}", f"leg {self.name}: open-orders "
                                                          f"read failed: {e}")
            return
        for key, lv in list(self.live.items()):
            if lv.order_id not in opens and now - lv.placed_ts > GONE_AFTER_S:
                self.live.pop(key, None)
        self.cancel_strays()

    def cancel_strays(self, at_start: bool = False) -> None:
        try:
            opens = self.venue.open_orders()
        except Exception as e:                               # noqa: BLE001
            _log(f"WARNING: leg {self.name}: could not list open orders: {e}")
            return
        ours = {lv.order_id for lv in self.live.values()}
        for o in opens:
            if str(o.order_id) in ours:
                continue
            _log(f"cancelling {'stray' if not at_start else 'leftover'} {self.symbol} order "
                 f"{o.order_id} ({o.side.value} {o.remaining}@{o.price})")
            try:
                self.venue.cancel(o.order_id)
            except Exception as e:                           # noqa: BLE001
                _log(f"WARNING: cancel {o.order_id} failed: {e}")

    # ── orders ───────────────────────────────────────────────────────────────
    def plan(self, wanted: list[Quote], close_only: bool,
             caps: Optional[tuple] = None) -> None:
        """What should rest (rounded, clamped): :attr:`intended`."""
        rounded = []
        for q in wanted:
            try:
                price = float(self.venue.price_to_precision(q.price))
                size = float(self.venue.amount_to_precision(q.size))
            except Exception:                                # noqa: BLE001
                price, size = q.price, q.size
            rounded.append(_replace(q, price=price, size=size))
        max_long, max_short = caps if caps is not None else (self.spec.max_long,
                                                              self.spec.max_short)
        self.caps = (max_long, max_short)
        self.intended, self.clamp_notes = clamp(
            rounded, self.pos_units, max_long=max_long,
            max_short=max_short, close_only=close_only,
            min_size=self.min_order_size())

    def execute(self, polled: bool = False) -> bool:
        """Turn what rests into :attr:`intended` (LIVE). False = the op budget
        ran out this turn. *polled* (a pass the clock started, no event):
        cancels only — nothing is placed or amended."""
        iocs = [q for q in self.intended if q.ioc]
        if iocs and not polled and not self.ioc.busy(self.pos_units, time.time(),
                                      lambda: self.read_position(force=True)):
            if not self.eng._op_ok():
                return False
            self.ioc.send(self.eng, self.venue, iocs[0], self.pos_units, self.name)
        place, amend, cancel = diff([q for q in self.intended if not q.ioc], self.live,
                                    price_tol=REQUOTE_MIN_MOVE,
                                    price_tol_bps=REQUOTE_MIN_MOVE_BPS)
        for lv in cancel:
            if not self.eng._op_ok():
                return False
            self.cancel(lv, "not wanted")
        if polled:
            return True
        for lv, q in amend:
            if not self.eng._op_ok():
                return False
            self.amend(lv, q)
        for q in place:
            if (self.eng.gone_held(f"{self.name}:{q.key}")
                    or self.eng.funds_held(f"{self.name}:{q.side}")):
                continue
            if not self.eng._op_ok():
                return False
            self.place(q)
        return True

    def place(self, q: Quote) -> None:
        eng = self.eng
        t0 = time.perf_counter()
        try:
            o = self.venue.place_limit(q.side, q.size, q.price, post_only=q.post_only,
                                       reduce_only=(q.purpose == "exit"))
        except Exception as e:                               # noqa: BLE001
            eng.counters["rejected"] += 1
            eng.log_once(f"place:{self.name}:{q.key}", f"leg {self.name}: place {q.key} "
                                                       f"{q.side} {q.size:g}@{q.price:g} "
                                                       f"refused: {e}")
            eng._event("place", leg=self.name, key=q.key, side=q.side, price=q.price,
                       amount=q.size, result="failed", msg=str(e)[:300])
            if short_of_funds(e):
                eng.funds_short(f"{self.name}:{q.side}", f"leg {self.name}: place {q.key}: {e}")
                return
            eng.order_error(f"leg {self.name}: place {q.key}: {e}")
            return
        eng.order_ok()
        eng.counters["placed"] += 1
        eng._last_msgs.pop(f"place:{self.name}:{q.key}", None)
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, str(o.order_id), q.purpose,
                                placed_ts=time.time())
        eng._event("place", leg=self.name, key=q.key, side=q.side, price=q.price,
                   amount=q.size, order_id=str(o.order_id), result="ok",
                   ms=round((time.perf_counter() - t0) * 1000, 1))

    def cancel(self, lv: Live, why: str) -> bool:
        eng = self.eng
        gone = False
        try:
            self.venue.cancel(lv.order_id)
            ok = True
        except Exception as e:                               # noqa: BLE001
            ok = gone = order_gone(e)
            if gone:
                eng.hold_gone(f"{self.name}:{lv.key}")
                eng.log_once(f"cancel:{self.name}:{lv.key}", f"leg {self.name}: cancel "
                                                             f"{lv.key} ({lv.order_id}): "
                                                             f"already gone — dropped")
            else:
                eng.counters["errors"] += 1
                eng.log_once(f"cancel:{self.name}:{lv.key}", f"leg {self.name}: cancel "
                                                             f"{lv.key} ({lv.order_id}) "
                                                             f"failed: {e}")
        if ok:
            eng.counters["cancelled"] += 0 if gone else 1
            self.live.pop(lv.key, None)
        eng._event("cancel", leg=self.name, key=lv.key, side=lv.side, price=lv.price,
                   order_id=lv.order_id,
                   result="gone" if gone else ("ok" if ok else "failed"), reason=why)
        return ok

    def amend(self, lv: Live, q: Quote) -> None:
        eng = self.eng
        if not self.venue.can_amend:
            if self.cancel(lv, "re-price (no amend on this path)"):
                self.place(q)
            return
        try:
            res = self.venue.edit_limit(lv.order_id, q.side, q.price, q.size)
        except Exception as e:                               # noqa: BLE001
            if order_gone(e):
                self.live.pop(lv.key, None)
                eng.hold_gone(f"{self.name}:{lv.key}")
                eng.log_once(f"amend:{self.name}:{lv.key}", f"leg {self.name}: amend "
                                                            f"{lv.key}: the order is gone "
                                                            f"— dropped")
                eng._event("amend", leg=self.name, key=q.key, side=q.side, price=q.price,
                           amount=q.size, order_id=lv.order_id, result="gone",
                           msg=str(e)[:300])
                return
            if short_of_funds(e):
                self.cancel(lv, "amend refused for the balance")
                eng.funds_short(f"{self.name}:{q.side}", f"leg {self.name}: amend {lv.key}: {e}")
                return
            eng.counters["errors"] += 1
            eng.log_once(f"amend:{self.name}:{lv.key}", f"leg {self.name}: amend {lv.key} "
                                                        f"failed ({e}) — cancel + place")
            if self.cancel(lv, "amend failed") and not eng.gone_held(f"{self.name}:{lv.key}"):
                self.place(q)
            return
        new_id = str((res or {}).get("id") or lv.order_id)
        eng.counters["amended"] += 1
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, new_id, q.purpose,
                                placed_ts=time.time())
        eng._event("amend", leg=self.name, key=q.key, side=q.side, price=q.price,
                   amount=q.size, order_id=new_id, result="ok")

    def pull_all(self, why: str) -> None:
        if not LIVE_TRADING:
            return
        for lv in list(self.live.values()):
            self.cancel(lv, why)

    # ── fills ────────────────────────────────────────────────────────────────
    def book_fill(self, tr) -> None:
        eng = self.eng
        if tr.symbol and tr.symbol != self.symbol:
            return
        ts = tr.timestamp.timestamp() if tr.timestamp else time.time()
        if ts < eng.start_ts - FILL_REPLAY_GRACE_S:
            return
        tid = f"{self.name}:{tr.trade_id}"
        if tid in eng._seen_fills:
            return
        eng._seen_fills.add(tid)
        side = "buy" if tr.side == OrderSide.BUY else "sell"
        units = float(self.venue.to_units(float(tr.amount)))
        price = float(tr.price)
        lv = next((x for x in self.live.values() if x.order_id == str(tr.order_id)), None)
        key, purpose = (lv.key, lv.purpose) if lv else ("", "")
        fee = eng._fee_quote(tr, price, self.venue)
        if self.reporter is not None:
            self.reporter.record_fill(_reporting.fill_record(
                EXCHANGE_ID, trade_id=str(tr.trade_id), ts=ts, side=side, amount=units,
                price=price, symbol=self.symbol, fee_usd=fee, order_id=tr.order_id,
                source="ws", key=key, purpose=purpose,
                taker_or_maker=getattr(tr, "taker_or_maker", "") or ""))
        eng.counters["fills"] += 1
        self.pos_units += units if side == "buy" else -units
        self.book.fill(side, units, price, fee or 0.0)
        eng._save_book()
        eng._halt_on_fee(_raw_fee(tr), getattr(tr, "taker_or_maker", "") or "", tid, side,
                         units, price, self.symbol, ccy=str(tr.fee_currency or ""))
        if lv is not None:
            lv.size -= units
            lv.filled += units
            if lv.size <= 1e-9:
                self.live.pop(lv.key, None)
        _log(f"FILL {self.name} {side} {units:g} {self.unit} @ {price:g} "
             f"({key or 'order ' + str(tr.order_id)}) — position {self.pos_units:g}")
        try:
            eng.on_leg_fill(self.name, side, units, price, key)
        except Exception as e:                               # noqa: BLE001
            _log(f"ERROR in on_leg_fill(): {e}")

    # ── monitoring ───────────────────────────────────────────────────────────
    def state(self) -> dict:
        t = self.ticker()
        return {"symbol": self.symbol, "bid": t.bid if t else None, "ask": t.ask if t else None,
                "pos_units": round(self.pos_units, 8), "unit_label": self.unit,
                "max_long": getattr(self, "caps", (self.spec.max_long, None))[0],
                "max_short": getattr(self, "caps", (None, self.spec.max_short))[1],
                "pnl": self.book.pnl(self.pos_units, self.mid()),
                "volume": self.book.notional,
                "feed": self.feed.status() if self.feed is not None else None,
                "orders": [{"key": lv.key, "side": lv.side, "price": lv.price,
                            "size": lv.size, "id": lv.order_id, "purpose": lv.purpose}
                           for lv in self.live.values()],
                "intended": [{"key": q.key, "side": q.side, "price": q.price, "size": q.size,
                              "purpose": q.purpose} for q in self.intended],
                "clamped": self.clamp_notes}

    def venue_block(self) -> dict:
        t = self.ticker()
        mid = self.mid()
        v = self.venue
        return {"id": EXCHANGE_ID, "symbol": self.symbol, "market_kind": v.kind,
                "unit_label": self.unit, "base": v.base, "quote": v.quote,
                "contract_size": getattr(v, "contract_size", None), "ts": time.time(),
                "top": ({"bid": t.bid, "ask": t.ask, "mid": mid, "ts": time.time()}
                        if t else None),
                "position": {"size": self.pos_units, "entry_price": getattr(v, "entry_px", None),
                             "unrealized_pnl": getattr(v, "upnl", None),
                             "liquidation_price": getattr(v, "liq_px", None),
                             "ts": self._pos_read_t},
                "margin": None, "balances": None, "funding": None,
                "open_orders": [{"id": lv.order_id, "side": lv.side, "price": lv.price,
                                 "amount": lv.size, "remaining": lv.size,
                                 "reduce_only": lv.purpose == "exit", "key": lv.key,
                                 "purpose": lv.purpose, "level": None}
                                for lv in self.live.values()]}

    def report(self, now: float) -> None:
        if self.reporter is None or self.venue is None:
            return
        self.reporter.mark(now, self.mid(), None, venue_live=self.eng.gate_reason is None)
        if self.reporter.due(now):
            self.reporter.snapshot(self.venue_block(), self.eng._no_hedge_block(),
                                   live_trading=LIVE_TRADING, now=now)

    def teardown(self) -> None:
        if LIVE_TRADING and self.venue is not None and self.venue.client is not None:
            for lv in list(self.live.values()):
                self.cancel(lv, "shutdown")
            self.cancel_strays()
        if self.reporter is not None and self.venue is not None:
            try:
                self.reporter.close(self.venue_block(), self.eng._no_hedge_block(),
                                    live_trading=LIVE_TRADING)
            except Exception:                                # noqa: BLE001
                pass
        for fn in (lambda: self.feed.stop() if self.feed else None,
                   lambda: self.venue.disconnect() if self.venue is not None else None):
            try:
                fn()
            except Exception:                                # noqa: BLE001
                pass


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

    def extra_legs(self) -> dict[str, LegSpec]:
        """The EXTRA markets this strategy trades through the same gateway,
        by name (``{"perp": LegSpec("BTC/USD:USD-310404", max_long=0,
        max_short=0.5)}``); its quotes name one with ``leg=``. Called once at
        start. Default: none — the strategy's own market only."""
        return {}

    def on_leg_fill(self, leg: str, side: str, units: float, price: float, key: str) -> None:
        """Called after each fill of an extra leg is booked (optional)."""

    def orders_in_flight(self) -> bool:
        """An IOC order of any market still awaiting its fill (LIVE): a
        strategy sending them in steps waits for this to clear."""
        if not LIVE_TRADING:
            return False
        now = time.time()
        if self.ioc.busy(self.pos_units, now, lambda: self._read_position(force=True)):
            return True
        return any(lg.ioc.busy(lg.pos_units, now, lambda lg=lg: lg.read_position(force=True))
                   for lg in (getattr(self, "legs", None) or {}).values())

    def position_caps(self, leg: Optional[str] = None) -> tuple[Optional[float], Optional[float]]:
        """``(max_long, max_short)`` in base units for the strategy's market
        (*leg* None) or an extra leg, asked every turn. Default: the settings
        (MAX_POSITION_UNITS / MAX_SHORT_UNITS) and the leg's LegSpec. A
        strategy may compute them (a cap in quote currency over the price,
        say); with ``REQUIRE_POSITION_CAP = False`` a LIVE start then trusts
        it, and a side it leaves None pulls that market's orders."""
        if leg:
            sp = self.legs[leg].spec
            return sp.max_long, sp.max_short
        return MAX_POSITION_UNITS, MAX_SHORT_UNITS

    def _caps(self, leg: Optional[str] = None) -> Optional[tuple[Optional[float], Optional[float]]]:
        """:meth:`position_caps`, checked: None when a LIVE market lacks one
        the settings do not require (its orders are pulled this turn)."""
        try:
            caps = self.position_caps(leg)
        except Exception as e:                               # noqa: BLE001
            self.log_once(f"caps:{leg}", f"ERROR in position_caps({leg or ''}): {e} — "
                                         f"{leg or 'the market'}'s orders pulled")
            return None
        if LIVE_TRADING and not REQUIRE_POSITION_CAP and None in caps:
            self.log_once(f"caps:{leg}", f"position_caps({leg or ''}) gave {caps}: no cap — "
                                         f"{leg or 'the market'}'s orders pulled")
            return None
        self._last_msgs.pop(f"caps:{leg}", None)
        return caps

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
        if BALANCED:                # the target re-valued at the bot's own mid
            self.venue.balance_mid = self.mid
            self.venue.balance_step = max(INVENTORY_TARGET_STEP, 0.0)
            self.venue.balance_day = _day      # held for the risk day, re-taken at its roll
        self.feed = None
        self.reporter: Optional[_reporting.Reporter] = None
        self.fill_q: "queue.Queue" = queue.Queue()
        self._seen_fills: set[str] = set()
        self._wake = _TimedEvent()
        #: when this pass's wake was set (None: a timed poll, or no run loop)
        self._wake_t: Optional[float] = None
        #: the position and open orders, read off the loop (started in run())
        self.reads: Optional[AccountReads] = None
        self._venue_read_lock = threading.Lock()
        #: when a fill was last booked: a position read sent before it is stale
        self._last_fill_t = 0.0
        #: order id -> when this bot last placed / amended / cancelled it: an
        #: open-orders read sent before that is no news about it
        self._touched: dict[str, float] = {}
        #: key -> until when it is not placed again (an order found gone)
        self._gone_until: dict[str, float] = {}
        #: side (or "leg:side") -> until when no new order of it goes: the
        #: venue refused one for funds (FUNDS_HOLD_S)
        self._funds_until: dict[str, float] = {}
        self._funds_read_t = 0.0
        #: RATE_LIMIT_PAUSE_S: no quoting until then (the venue's rate limit)
        self._rate_pause_until = 0.0
        self._stream_pause_until = 0.0
        #: the venue's order-rate counter (RATE_COUNTER_MAX; 0 = not tracked)
        self.rate_counter = RateCounter(RATE_COUNTER_MAX, RATE_COUNTER_DECAY_PER_S,
                                        RATE_COUNTER_RESERVE)
        #: order id -> when it was placed or last amended (a cancel's penalty)
        self._born: dict[str, float] = {}
        #: AMEND_NONBLOCKING: key -> the amend on its way (one per order)
        self._amending: dict[str, dict] = {}
        self._amend_pool = None
        self._amend_replies: "queue.SimpleQueue" = queue.SimpleQueue()
        #: this pass was started by POLL_INTERVAL_S, not an event: it only cancels
        self.polled = False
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
        self.ioc = IocTracker()
        self._held: dict[str, float] = {}
        self._settle_until = 0.0
        self.counters = {"placed": 0, "amended": 0, "cancelled": 0, "fills": 0,
                         "rejected": 0, "errors": 0}
        #: the extra markets (extra_legs), built at start
        self.legs: dict[str, _Leg] = {}
        #: DAILY_VOLUME_ACTION 'stop' fired: why (no trading until a restart)
        self.volume_stop: Optional[str] = None
        #: the strategy disabled trading (disable_trading): why, until a restart
        self.trading_disabled: Optional[str] = None
        #: the risk day's volume before this run when the last run was stopped
        #: by it (a restart re-arms the limit for the rest of the day)
        self.volume_base = 0.0

    def _legs(self) -> list["_Leg"]:
        return list((getattr(self, "legs", None) or {}).values())

    # ── helpers a strategy uses ──────────────────────────────────────────────
    def log_once(self, key: str, msg: str) -> None:
        if self._last_msgs.get(key) != msg:
            self._last_msgs[key] = msg
            _log(msg)

    def recall(self, key: str, default: Any = None) -> Any:
        """A value :meth:`remember` kept (across restarts), else *default*."""
        try:
            doc = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        return doc.get(key, default) if isinstance(doc, dict) else default

    def remember(self, key: str, value: Any) -> None:
        """Keep a JSON value for this strategy across restarts
        (``strategy_memory.json`` in its folder)."""
        try:
            doc = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
            doc = doc if isinstance(doc, dict) else {}
        except (OSError, ValueError):
            doc = {}
        doc[key] = value
        try:
            _atomic_write(MEMORY_FILE, doc)
        except OSError as e:
            self.log_once("memory_io", f"cannot write {MEMORY_FILE.name}: {e}")

    def now(self) -> float:
        """The time (epoch seconds). Use it in place of ``time.time()``: the
        backtester (:mod:`atjte.backtester`) replays it bar by bar."""
        return time.time()

    def ticker(self):
        return self.feed.get_ticker() if self.feed is not None else None

    def mid(self, leg: Optional[str] = None) -> Optional[float]:
        if leg:
            return self.legs[leg].mid()
        t = self.ticker()
        if t is None or not t.bid or not t.ask:
            return None
        return (float(t.bid) + float(t.ask)) / 2.0

    def min_order_size(self, leg: Optional[str] = None) -> float:
        if leg:
            return self.legs[leg].min_order_size()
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
    def _on_sigterm(self, *_a) -> None:
        """SIGTERM (a machine shutting down, systemd stopping the unit): the
        clean stop — the loop ends and teardown cancels the orders. Without
        it Python dies at once and the orders stay resting on the venue."""
        if not self._shutdown:
            _log("stopping: SIGTERM")
        self._shutdown = True
        self._wake.set()

    def _catch_sigterm(self) -> None:
        import signal
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            signal.signal(signal.SIGTERM, self._on_sigterm)
        except (ValueError, OSError, AttributeError):
            pass

    def run(self) -> int:
        self._catch_sigterm()
        try:
            self.startup()
        except _StartupStopped:
            return 0
        rc = 0
        try:
            self._start_reads()
            while not self._shutdown:
                self._loop_once()
                self.polled = not self._wake.wait(POLL_INTERVAL_S)
                self._wake_t = None if self.polled else (getattr(self._wake, "set_t", 0.0) or None)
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

    def _start_reads(self) -> None:
        """The position / open-orders reads, off the loop (see AccountReads)."""
        self.reads = AccountReads(self.venue, POSITION_READ_S, orders=lambda: LIVE_TRADING,
                                  lock=self._venue_read_lock)
        self.reads.start()

    @staticmethod
    def _with_venue(timing: dict, res, t_send: float) -> dict:
        """*timing* plus the venue's own times: ``venue_ms`` inside it, and
        ``to_venue_ms`` from the send to its engine taking the order (one
        way; two clocks, NTP-synced — an estimate)."""
        vt = venue_times(res)
        if vt:
            timing["venue_ms"] = vt["venue_ms"]
            timing["to_venue_ms"] = round((vt["venue_in"] - t_send) * 1000, 1)
        return timing

    def _timing(self, t_send: float, t0: float) -> dict:
        """An order op's timing for orders.jsonl: ``ms`` its round trip,
        ``wake_ms`` from the event that woke this pass (a price, a fill) to
        the send, ``src_age_ms`` the strategy's price age at the send (its
        ``price_age_s()``, when it has one)."""
        out = {"ms": round((time.perf_counter() - t0) * 1000, 1)}
        if self._wake_t:
            out["wake_ms"] = round((t_send - self._wake_t) * 1000, 1)
        fn = getattr(self, "price_age_s", None)
        if callable(fn):
            try:
                age = fn()
            except Exception:                                # noqa: BLE001
                age = None
            if age is not None:
                out["src_age_ms"] = round(float(age) * 1000, 1)
        return out

    def hold_gone(self, key: str) -> None:
        self._gone_until[key] = time.time() + GONE_HOLD_S

    def gone_held(self, key: str) -> bool:
        return self._gone_until.get(key, 0.0) > time.time()

    def funds_short(self, side: str, what: str) -> None:
        """The venue refused a *side* order for the balance: no error (it does
        not count towards MAX_ORDER_ERRORS_IN_A_ROW). The side gets no new
        order for FUNDS_HOLD_S and the balances are read again now, so the
        strategy sizes the next one to what is really free."""
        now = time.time()
        self.counters["funds_short"] = self.counters.get("funds_short", 0) + 1
        self._funds_until[side] = now + FUNDS_HOLD_S
        self.log_once(f"funds:{side}", f"{side}: refused for the balance — no new {side} "
                                       f"for {FUNDS_HOLD_S:g} s, balances read again "
                                       f"({str(what)[:200]})")
        if now - self._funds_read_t >= FUNDS_HOLD_S:
            self._funds_read_t = now
            self._read_position(force=True)

    def funds_held(self, side: str) -> bool:
        return self._funds_until.get(side, 0.0) > time.time()

    def _touch(self, *ids) -> None:
        now = time.time()
        for i in ids:
            if i:
                self._touched[str(i)] = now
        if len(self._touched) > 500:
            cut = now - 300.0
            self._touched = {k: v for k, v in self._touched.items() if v >= cut}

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
        for name, lg in (getattr(self, "legs", None) or {}).items():
            sp = lg.spec
            _log(f"leg {name}: {sp.symbol} on {EXCHANGE_ID} (same gateway), long "
                 f"{cap(sp.max_long)}, short {cap(sp.max_short)}")
        for line in self.banner_lines() or ():
            _log(str(line))

    def _assert_limits(self) -> None:
        if not LIVE_TRADING:
            return
        needs = [("MAX_POSITION_UNITS", MAX_POSITION_UNITS)] if REQUIRE_POSITION_CAP else []
        if REQUIRE_DAILY_LOSS_LIMIT:
            # the trailing drawdown (MAX_DAILY_DRAWDOWN_USD) is a daily loss limit too
            needs.append(("MAX_DAILY_LOSS_USD or MAX_DAILY_DRAWDOWN_USD",
                          MAX_DAILY_LOSS_USD if MAX_DAILY_LOSS_USD is not None
                          else (MAX_DAILY_DRAWDOWN_USD or None)))
        missing = [n for n, v in needs if v is None]
        for name, lg in (getattr(self, "legs", None) or {}).items():
            if not REQUIRE_POSITION_CAP:
                break                             # position_caps() sets them (checked per turn)
            for side, v in (("max_long", lg.spec.max_long), ("max_short", lg.spec.max_short)):
                if v is None:
                    missing.append(f"leg {name}'s {side}")
        if missing:
            raise RuntimeError(f"a LIVE single-exchange bot needs {' and '.join(missing)} "
                               f"set — refusing to start without them")

    def _stop_reason(self) -> Optional[str]:
        if getattr(self, "error_stop", None):
            return self.error_stop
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

    def _build_legs(self) -> None:
        specs = dict(self.extra_legs() or {})
        for name, spec in specs.items():
            if not isinstance(spec, LegSpec):
                raise RuntimeError(f"extra_legs(): {name!r} is not a LegSpec")
            if not name or not str(name).isidentifier():
                raise RuntimeError(f"extra_legs(): leg name {name!r}: letters, digits, _")
            if spec.symbol == SYMBOL_VENUE or any(l.symbol == spec.symbol for l in self._legs()):
                raise RuntimeError(f"extra_legs(): {spec.symbol} is traded twice")
            self.legs[name] = _Leg(self, name, spec)

    def startup(self) -> None:
        self._build_legs()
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
        for lg in self._legs():
            try:
                lg.connect()
            except GatewayWaitStopped as e:
                _log(f"{e} while waiting for the gateway (leg {lg.name}) — shutting down")
                raise _StartupStopped() from None
            if LIVE_TRADING:
                lg.cancel_strays(at_start=True)
        self._load_leg_books()
        self._rearm_volume()
        self.feed = self.venue.client.make_feed(on_fill=self._on_fill_push,
                                                on_ticker=self._wake.set)
        self.feed.start()
        for lg in self._legs():
            lg.start_feed()
        t0 = time.time()
        while (self.feed.get_ticker() is None or any(lg.ticker() is None for lg in self._legs())) \
                and time.time() - t0 < 10.0:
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
        self._drain_amends()
        self._roll_day(now)
        self._read_position()
        self._read_orders(now)
        self._read_funding(now)
        self._catch_up(now)
        for lg in self._legs():
            lg.read_position()
            lg.read_orders(now)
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
        left = self._rate_pause_until - time.time()
        if left > 0:
            return (f"rate limited by the venue — orders pulled, quoting again in "
                    f"{left:.0f}s (RATE_LIMIT_PAUSE_S)")
        left = self.__dict__.get("_stream_pause_until", 0.0) - time.time()
        if left > 0:
            return (f"the gateway's stream is down — orders held, trying again in "
                    f"{left:.0f}s (STREAM_DOWN_PAUSE_S)")
        if getattr(self, "volume_stop", None):
            return f"TRADING DISABLED until restart — {self.volume_stop}"
        if getattr(self, "trading_disabled", None):
            return f"TRADING DISABLED until restart — {self.trading_disabled}"
        f = self.feed
        if f.get_ticker() is None:
            return "no ticker yet" + (f" ({f.ticker_error})" if getattr(f, "ticker_error", "") else "")
        if not f.public_ok:
            return f"public stream down — {f.public_reason}"
        if f.ticker_age_s > VENUE_TICKER_STALE_S:
            return f"ticker unchanged for >{VENUE_TICKER_STALE_S:g}s (VENUE_TICKER_STALE_S)"
        if getattr(f, "private_enabled", True) and not f.private_ok:
            if LIVE_TRADING:
                return f"fills stream down — {f.private_reason}"
            # DRY RUN sends nothing and is filled by nothing: it quotes on
            self.log_once("dry_fills", f"fills stream down — {f.private_reason} (DRY RUN quotes "
                                f"on: nothing is sent, so nothing can fill)")
        if LIVE_TRADING and not self.venue.order_transport_ready:
            return (f"order path ({self.venue.order_ops}) down — "
                    f"{self.venue.order_transport_reason or 'no reason given'}")
        for lg in self._legs():                 # one market down = every market pulled
            why = lg.gate()
            if why:
                return f"leg {lg.name}: {why}"
        return None

    def _day_totals(self) -> tuple[Optional[float], float]:
        """The risk day's PnL and traded notional over every market."""
        return day_totals([(self.book, self._book_pos(), self.mid())]
                          + [(lg.book, lg.pos_units, lg.mid()) for lg in self._legs()])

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
        legs = getattr(self, "legs", None) or {}
        bad += [f"{q.key}: no leg {q.leg!r} (extra_legs: {sorted(legs) or 'none'})"
                for q in wanted if isinstance(q, Quote) and q.leg and q.leg not in legs]
        if bad:
            self.last_error = "; ".join(bad)
            self.log_once("quotes_bad", f"ERROR: quotes() returned bad orders — pulled: "
                                        f"{self.last_error}")
            self._pull_all("bad orders")
            self.intended = []
            return
        gw_halt = _gateway_risk_halt()
        if gw_halt:
            # the gateway's own risk limit refused an order: nothing will pass
            # until its next day or a reset on the panel — stop here too
            self.disable_trading(f"the gateway's risk limit — {gw_halt[:300]}")
            return
        pnl, volume = self._day_totals()
        volume -= getattr(self, "volume_base", 0.0)
        if self._check_drawdown(pnl, time.time()):
            return
        if DAILY_VOLUME_ACTION == "stop":
            hit = limit_reasons(self.book, None, max_loss=None,
                                max_volume=MAX_DAILY_VOLUME_USD, volume=volume)
            if hit:
                self._stop_on_volume(hit[0])
                return
        self.limit_reasons = limit_reasons(
            self.book, pnl, max_loss=MAX_DAILY_LOSS_USD,
            max_volume=None if DAILY_VOLUME_ACTION == "stop" else MAX_DAILY_VOLUME_USD,
            volume=volume)
        confirming = False
        if self.limit_reasons and not self.book.halted:
            self.limit_reasons, confirming = self._confirm_loss(time.time())
        elif not self.limit_reasons:
            self._loss_seen_t = None
        if self.limit_reasons and not self.book.halted:
            self.book.halted = "; ".join(self.limit_reasons)
            _log(f"daily limit: {self.book.halted} — close-only until the next risk day")
            _alert("warning", "daily limit, close-only",
                   f"{self.book.halted} — close-only until the next risk day", "daily_limit")
            self._save_book()
        close_only = CLOSE_ONLY or bool(self.book.halted) or confirming
        for name, lg in legs.items():
            caps = self._caps(name)
            if caps is None:
                lg.intended = []
                lg.pull_all("no position cap")
                continue
            lg.plan([q for q in wanted if q.leg == name], close_only, caps)
        wanted = [q for q in wanted if not q.leg]
        caps = self._caps()
        if caps is None:
            wanted = []                           # every order of the market pulled
        rounded = []
        for q in wanted:
            try:
                price = self.venue.price_to_precision(q.price)
                size = self.venue.amount_to_precision(q.size)
            except Exception:                                # noqa: BLE001
                price, size = q.price, q.size
            rounded.append(_replace(q, price=float(price), size=float(size)))
        final, notes = clamp(rounded, self.pos_units, max_long=caps and caps[0],
                             max_short=caps and caps[1], close_only=close_only,
                             min_size=self.min_order_size())
        self.clamp_notes = notes
        self.intended = final
        if not LIVE_TRADING:
            return
        polled = self.polled
        for lg in legs.values():
            if not lg.execute(polled):
                return
        if self.market_mode:
            if not polled:
                self._fire(final, now)
            return
        iocs = [q for q in final if q.ioc]
        if iocs and not polled and not self.ioc.busy(self.pos_units, now,
                                      lambda: self._read_position(force=True)):
            if not self._op_ok():
                return
            self.ioc.send(self, self.venue, iocs[0], self.pos_units)
        place, amend, cancel = diff([q for q in final if not q.ioc], self.live,
                                    price_tol=REQUOTE_MIN_MOVE,
                                    price_tol_bps=REQUOTE_MIN_MOVE_BPS)
        # cancels first (they free room under the caps), then the rest
        for lv in cancel:
            if not self._op_ok():
                return
            self._cancel(lv, "not wanted")
        if polled:                                # no event: nothing placed or amended
            return
        for lv, q in amend:
            if q.key in self._amending:           # its reply first: then the latest price
                continue
            if not self._op_ok():
                return
            self._amend(lv, q)
        for q in place:
            if self.gone_held(q.key) or self.funds_held(q.side):
                continue
            if not self._op_ok():
                return
            self._place(q)

    def _op_ok(self) -> bool:
        """The order-op budget (ORDER_OPS_PER_S over a 1 s window)."""
        now = time.time()
        if now < max(self._rate_pause_until, self.__dict__.get("_stream_pause_until", 0.0)):
            return False
        rc = self.rate_counter
        if not rc.room(1.0):
            rc.waits += 1
            self.log_once("rate_counter", f"holding amends and new orders: the venue's rate "
                                          f"counter is at {rc.value():.0f}/{rc.max:g} — room "
                                          f"again in {rc.wait_s(1.0):.1f}s (RATE_COUNTER_MAX)")
            return False
        self._last_msgs.pop("rate_counter", None)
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
        if time.time() < max(self._rate_pause_until,           # rate limited or the
                             self.__dict__.get("_stream_pause_until", 0.0)):  # stream down
            return
        self.rate_counter.add(1.0)
        t0, t_send = time.perf_counter(), time.time()
        try:
            o = self.venue.place_limit(q.side, q.size, q.price, post_only=q.post_only,
                                       reduce_only=(q.purpose == "exit"))
        except Exception as e:                               # noqa: BLE001
            self.counters["rejected"] += 1
            self.log_once(f"place:{q.key}", f"place {q.key} {q.side} {q.size:g}@{q.price:g} "
                                            f"refused: {e}")
            self._event("place", key=q.key, side=q.side, price=q.price, amount=q.size,
                        result="failed", msg=str(e)[:300])
            if short_of_funds(e):
                self.funds_short(q.side, f"place {q.key}: {e}")
                return
            self.order_error(f"place {q.key}: {e}")
            return
        self.order_ok()
        self.counters["placed"] += 1
        self._born[str(o.order_id)] = time.monotonic()
        self._last_msgs.pop(f"place:{q.key}", None)
        timing = self._with_venue(self._timing(t_send, t0), getattr(o, "raw", None), t_send)
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, str(o.order_id), q.purpose,
                                placed_ts=time.time())
        self._touch(o.order_id)
        self._event("place", key=q.key, side=q.side, price=q.price, amount=q.size,
                    order_id=str(o.order_id), result="ok", **timing)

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
        if self.trading_disabled or self.volume_stop:
            return
        touch = (ask if q.side == "buy" else bid) or q.price
        blocked = self.volume_blocks(q, q.size * touch)         # before it is sent
        if blocked:
            self.log_once(f"market_volume:{q.key}", f"market {q.key} {q.side} {q.size:g} NOT "
                                                    f"SENT: {blocked}")
            self._event("market", key=q.key, side=q.side, price=touch, amount=q.size,
                        result="blocked", msg=blocked[:300])
            return
        self._last_msgs.pop(f"market_volume:{q.key}", None)
        t0 = time.perf_counter()
        try:
            self.rate_counter.add(1.0)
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
            self.order_refused(f"market {q.key} {q.side}: {err}")
            return
        self._last_msgs.pop(f"market:{q.key}", None)
        self.order_taken()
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
        self._touch(lv.order_id)
        gone = False
        born = self._born.pop(lv.order_id, None)
        self.rate_counter.add(self.rate_counter.cancel_points(
            None if born is None else time.monotonic() - born))
        try:
            self.venue.cancel(lv.order_id)
            ok = True
        except Exception as e:                               # noqa: BLE001
            ok = gone = order_gone(e)
            if gone:                     # filled or cancelled already: nothing to cancel
                self.hold_gone(lv.key)
                self.log_once(f"cancel:{lv.key}", f"cancel {lv.key} ({lv.order_id}): the "
                                                  f"order is already gone on the venue "
                                                  f"(filled or cancelled) — dropped")
            else:
                self.counters["errors"] += 1
                self.log_once(f"cancel:{lv.key}", f"cancel {lv.key} ({lv.order_id}) failed: {e}")
        if ok:
            self.counters["cancelled"] += 0 if gone else 1
            self.live.pop(lv.key, None)
        self._event("cancel", key=lv.key, side=lv.side, price=lv.price, order_id=lv.order_id,
                    result="gone" if gone else ("ok" if ok else "failed"), reason=why)
        return ok

    def _amend(self, lv: Live, q: Quote) -> None:
        if time.time() < max(self._rate_pause_until, self.__dict__.get("_stream_pause_until", 0.0)):
            return
        if not self.venue.can_amend:
            if self._cancel(lv, "re-price (no amend on this path)"):
                self._place(q)
            return
        if AMEND_NONBLOCKING:
            self._amend_async(lv, q)
            return
        self.rate_counter.add(1.0)
        t0, t_send = time.perf_counter(), time.time()
        try:
            res = self.venue.edit_limit(lv.order_id, q.side, q.price, q.size)
        except Exception as e:                               # noqa: BLE001
            self._touch(lv.order_id)
            if order_gone(e):            # filled or cancelled: drop it, no error
                self.live.pop(lv.key, None)
                self.hold_gone(lv.key)
                self.log_once(f"amend:{lv.key}", f"amend {lv.key}: the order is gone on the "
                                                 f"venue (filled or cancelled) — dropped; a "
                                                 f"new one after {GONE_HOLD_S:g} s")
                self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                            order_id=lv.order_id, result="gone", msg=str(e)[:300])
                return
            if short_of_funds(e):        # the side is full: cancel, re-read, wait
                self._cancel(lv, "amend refused for the balance")
                self.funds_short(q.side, f"amend {lv.key}: {e}")
                return
            self.counters["errors"] += 1
            self.log_once(f"amend:{lv.key}", f"amend {lv.key} failed ({e}) — cancel + place")
            self.order_error(f"amend {lv.key}: {e}")
            if self._cancel(lv, "amend failed") and not self.gone_held(q.key):
                self._place(q)
            return
        timing = self._with_venue(self._timing(t_send, t0), res, t_send)
        new_id = str((res or {}).get("id") or lv.order_id)
        self._reborn(lv.order_id, new_id)
        self._touch(lv.order_id, new_id)
        self.order_ok()
        self.counters["amended"] += 1
        self.live[q.key] = Live(q.key, q.side, q.price, q.size, new_id, q.purpose,
                                placed_ts=time.time())
        self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                    order_id=new_id, result="ok", **timing)

    # ── AMEND_NONBLOCKING ────────────────────────────────────────────────────
    def _amend_async(self, lv: Live, q: Quote) -> None:
        """Send the amend on a worker thread and return at once; the reply
        is applied by :meth:`_drain_amends` on the loop thread. Until then
        the order keeps its confirmed price, and no second amend of it goes."""
        if self._amend_pool is None:
            import concurrent.futures
            self._amend_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="amend")
            _log("amends: NON-BLOCKING (AMEND_NONBLOCKING) — one per order in flight, "
                 "each applied when the venue answers")
        t0, t_send = time.perf_counter(), time.time()
        pre = self._timing(t_send, t0)
        pre.pop("ms", None)
        p = {"key": q.key, "order_id": lv.order_id, "q": q, "t0": t0, "t_send": t_send,
             "pre": pre}
        self._amending[q.key] = p
        self._touch(lv.order_id)
        self.rate_counter.add(1.0)
        replies, venue, wake = self._amend_replies, self.venue, self._wake

        def work() -> None:
            try:
                res, err = venue.edit_limit(p["order_id"], q.side, q.price, q.size), None
            except Exception as e:                           # noqa: BLE001
                res, err = None, e
            p["ms"] = round((time.perf_counter() - p["t0"]) * 1000, 1)
            replies.put((p, res, err))
            wake.set()
        self._amend_pool.submit(work)

    def _drain_amends(self) -> None:
        """Apply every amend reply that has come back (loop thread only)."""
        while True:
            try:
                p, res, err = self._amend_replies.get_nowait()
            except queue.Empty:
                return
            try:
                self._amend_done(p, res, err)
            except Exception as e:                           # noqa: BLE001
                self.counters["errors"] += 1
                _log(f"amend {p.get('key')}: reply not applied ({type(e).__name__}: {e})")

    def _amend_done(self, p: dict, res, err: Optional[BaseException]) -> None:
        q = p["q"]
        if self._amending.get(q.key) is p:
            self._amending.pop(q.key, None)
        lv = self.live.get(q.key)
        same = lv is not None and lv.order_id == p["order_id"]
        timing = self._with_venue({**p["pre"], "ms": p.get("ms")}, res, p["t_send"])
        if err is not None:
            if order_gone(err):          # filled or cancelled meanwhile: drop it, no error
                if same:
                    self.live.pop(q.key, None)
                    self.hold_gone(q.key)
                self.log_once(f"amend:{q.key}", f"amend {q.key}: the order is gone on the "
                                                f"venue (filled or cancelled) — dropped; a "
                                                f"new one after {GONE_HOLD_S:g} s")
                self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                            order_id=p["order_id"], result="gone", msg=str(err)[:300], **timing)
                return
            self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                        order_id=p["order_id"], result="failed", msg=str(err)[:300], **timing)
            if short_of_funds(err):      # the side is full: cancel, re-read, wait
                if same:
                    self._cancel(lv, "amend refused for the balance")
                self.funds_short(q.side, f"amend {q.key}: {err}")
                return
            self.counters["errors"] += 1
            self.log_once(f"amend:{q.key}", f"amend {q.key} failed ({err}) — cancel; the "
                                            f"next pass places it anew")
            self.order_error(f"amend {q.key}: {err}")
            if same:
                self._cancel(lv, "amend failed")
            return
        new_id = str((res or {}).get("id") or p["order_id"])
        self._reborn(p["order_id"], new_id)
        self._touch(p["order_id"], new_id)
        self.order_ok()
        self.counters["amended"] += 1
        if same:
            self.live[q.key] = Live(q.key, q.side, q.price, q.size, new_id, q.purpose,
                                    placed_ts=time.time())
        self._event("amend", key=q.key, side=q.side, price=q.price, amount=q.size,
                    order_id=new_id, result="ok" if same else "late", **timing)

    def _finish_amends(self, timeout: float = 5.0) -> None:
        """Wait for the amends on their way and apply their replies (before
        the exit's cancels: they cancel the orders as they now stand)."""
        if self._amend_pool is None:
            return
        self._amend_pool.shutdown(wait=True, cancel_futures=False)
        self._drain_amends()

    def _pull_all(self, why: str) -> None:
        for lg in self._legs():
            lg.intended = []
            lg.pull_all(why)
        if not LIVE_TRADING:
            return
        for lv in list(self.live.values()):
            self._cancel(lv, why)

    def _cancel_strays(self, at_start: bool = False, opens: Optional[list] = None,
                       read_t0: Optional[float] = None) -> None:
        """Cancel every open order on the symbol this bot does not track
        (at start: all of them — the bot starts from a clean book). *opens*:
        an open-orders read already made, sent at *read_t0* — an order this
        bot placed, amended or cancelled since is no stray."""
        if opens is None:
            try:
                opens = self.venue.open_orders()
            except Exception as e:                           # noqa: BLE001
                _log(f"WARNING: could not list open orders: {e}")
                return
        ours = {lv.order_id for lv in self.live.values()}
        for o in opens:
            if str(o.order_id) in ours:
                continue
            if read_t0 is not None and self._touched.get(str(o.order_id), 0.0) >= read_t0:
                continue
            _log(f"cancelling {'stray' if not at_start else 'leftover'} {SYMBOL_VENUE} order "
                 f"{o.order_id} ({o.side.value} {o.remaining}@{o.price})")
            try:
                self.venue.cancel(o.order_id)
            except Exception as e:                           # noqa: BLE001
                _log(f"WARNING: cancel {o.order_id} failed: {e}")

    # ── reads ────────────────────────────────────────────────────────────────
    def _read_position(self, force: bool = False) -> None:
        if not force and self.reads is not None:
            self._take_position()
            return
        now = time.time()
        if not force and (now - self._pos_read_t < POSITION_READ_S
                          or now < self._settle_until):
            return
        self._pos_read_t = now
        try:
            with self._venue_read_lock:
                self.venue.read_position()
                pos = float(self.venue.position_units or 0.0)
        except Exception as e:                               # noqa: BLE001
            self.log_once("pos_read", f"position read failed: {e}")
            return
        self._last_msgs.pop("pos_read", None)
        if force or self._confirmed(pos):
            self._keep_position(pos, force)

    def _confirmed(self, pos: float) -> bool:
        """A read that differs from the booked position is taken only once
        a later read differs by the same amount: the first may be ahead of
        a fill still on its way, which would then be counted twice
        (2026-12-16, SP500: a read of 0 taken, the exit's sell fill booked
        on it, -0.005 booked while flat; ten reduce-only refusals stopped
        the bot). A missed fill is still taken, a read later."""
        diff = pos - self.pos_units
        if abs(diff) <= 1e-9:
            self._pos_unconfirmed = None
            return True
        seen = self.__dict__.get("_pos_unconfirmed")
        if seen is not None and abs(seen - diff) <= 1e-9:
            self._pos_unconfirmed = None
            return True
        self._pos_unconfirmed = diff
        return False

    def _catch_up(self, now: float) -> None:
        """Once a run, LIVE, CATCH_UP_AFTER_S after the start: the venue's
        fills from just before the last one on file to this run's start,
        each one not on file recorded (2026-12-17: an SP500 exit filled a
        second before a restart was never booked, the record then 0.01 off
        the account). The record only: the day book took the move at the mid."""
        if not LIVE_TRADING or self.reporter is None or self.__dict__.get("_caught_up") \
                or now - self.start_ts < CATCH_UP_AFTER_S:
            return
        self._caught_up = True
        x = getattr(self.venue, "exchange", None)
        if x is None or not callable(getattr(x, "fetch_my_trades", None)):
            return
        threading.Thread(target=self._fetch_missed, args=(x,), name="catch-up",
                         daemon=True).start()

    def _fetch_missed(self, x) -> None:
        try:
            rep = _reporting.Report(STRATEGY_DIR)
            fills = [f for f in rep.fills() if f.get("symbol") in (None, "", SYMBOL_VENUE)]
            if not fills:
                return                   # nothing on file: no record to complete
            since = float(fills[-1]["ts"]) - CATCH_UP_BACK_S
            rows = x.fetch_my_trades(SYMBOL_VENUE, since=int(since * 1000)) or []
            n = 0
            for r in rows:
                ms, tid = r.get("timestamp"), r.get("id")
                side = str(r.get("side") or "").lower()
                if ms is None or tid is None or side not in ("buy", "sell") \
                        or float(ms) / 1000.0 >= self.start_ts:
                    continue             # this run's own fills come by the feed
                price = float(r["price"])
                fee = (r.get("fee") or {}).get("cost")
                ccy = str((r.get("fee") or {}).get("currency") or "").upper()
                if fee is not None and ccy == str(self.venue.base).upper():
                    fee = float(fee) * price
                rec = _reporting.fill_record(
                    EXCHANGE_ID, trade_id=str(tid), ts=float(ms) / 1000.0, side=side,
                    amount=float(self.venue.to_units(float(r["amount"]))), price=price,
                    symbol=SYMBOL_VENUE, fee_usd=None if fee is None else float(fee),
                    order_id=r.get("order"), source="catch-up",
                    taker_or_maker=str(r.get("takerOrMaker") or ""))
                if self.reporter.record_fill(rec):
                    n += 1
                    _log(f"catch-up: {side} {rec['amount']:g} @ {price:g} "
                         f"({time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(rec['ts']))} UTC) "
                         f"was not on file - recorded")
            self._last_msgs.pop("catch-up", None)
        except Exception as e:                               # noqa: BLE001
            self.log_once("catch-up", f"missed-fill check failed: {type(e).__name__}: "
                                      f"{str(e)[:160]}")

    def _read_funding(self, now: float) -> None:
        """Every FUNDING_READ_S, LIVE: the venue's funding payments of this
        market since the last one on file (or the first fill), on a thread
        (a gateway read must not hold the quoting loop). A venue without the
        history is asked once, then left alone."""
        if not LIVE_TRADING or self.reporter is None or self.__dict__.get("_funding_off") \
                or self.__dict__.get("_funding_busy") \
                or now - self.__dict__.get("_funding_t", 0.0) < FUNDING_READ_S:
            return
        x = getattr(self.venue, "exchange", None)
        if x is None or not callable(getattr(x, "fetch_funding_history", None)):
            self._funding_off = True
            _log("funding: the venue client gives no funding history - not recorded")
            return
        self._funding_t, self._funding_busy = now, True
        threading.Thread(target=self._fetch_funding, args=(x, now), name="funding",
                         daemon=True).start()

    def _fetch_funding(self, x, now: float) -> None:
        try:
            rep = _reporting.Report(STRATEGY_DIR)
            last = [float(r.get("ts") or 0) for r in rep.funding()]
            if last:
                since = max(last) - FUNDING_OVERLAP_S
            else:
                fills = rep.fills()
                since = float(fills[0]["ts"]) if fills else now - 86400.0
            rows = x.fetch_funding_history(SYMBOL_VENUE, since=int(since * 1000)) or []
            n = 0
            for r in rows:
                ms = r.get("timestamp")
                usd = r.get("amount")
                if ms is None or usd is None:
                    continue
                # the market and the time, not the venue's id: Hyperliquid
                # gives every payment the same zero hash (2026-12-17: one
                # booked, the rest dropped as already seen)
                rid = f"funding:{SYMBOL_VENUE}:{int(ms)}"
                n += self.reporter.record_funding(_reporting.funding_record(
                    EXCHANGE_ID, ts=float(ms) / 1000.0, usd=float(usd), symbol=SYMBOL_VENUE,
                    id=rid))
            self._last_msgs.pop("funding", None)
            if n:
                _log(f"funding: {n} payment(s) booked")
        except Exception as e:                               # noqa: BLE001
            msg = str(e)
            if "NotSupported" in type(e).__name__ or "not supported" in msg.lower():
                self._funding_off = True
            self.log_once("funding", f"funding history not read: {type(e).__name__}: "
                                     f"{msg[:160]}")
        finally:
            self._funding_busy = False

    def _take_position(self) -> None:
        """The reads thread's latest position — dropped when it was sent
        before a fill booked since, a forced read, or a market order's
        settle window: the venue's figure may not include them yet."""
        snap, err = self.reads.take_position()
        if err:
            self.log_once("pos_read", f"position read failed: {err}")
        if snap is None:
            return
        t0, _t1, pos = snap
        if t0 <= self._last_fill_t or t0 <= self._pos_read_t or t0 < self._settle_until:
            return
        self._pos_read_t = t0
        self._last_msgs.pop("pos_read", None)
        if self._confirmed(pos):
            self._keep_position(pos, False)

    def _keep_position(self, pos: float, force: bool) -> None:
        diff = pos - self.pos_units
        if abs(diff) > 1e-9 and not force:
            _log(f"position read {pos:g} {UNIT_LABEL} (booked {self.pos_units:g}) — the "
                 f"venue's figure kept")
        if abs(diff) > 1e-9 and getattr(self, "book", None) is not None:
            self._unseen_pos = getattr(self, "_unseen_pos", 0.0) + diff
        self.pos_units = pos

    def _book_unseen(self, mid: Optional[float]) -> None:
        """A position change no fill was booked for (fills missed while the
        bot was down, or a read ahead of its fill): booked as a trade at the
        mid, so the day's PnL is not moved by it — without this the change
        counted its whole notional as profit or loss. Applied once a mid is
        known; dropped while the day book has no start yet (its start takes
        the position as it is)."""
        pend = getattr(self, "_unseen_pos", 0.0)
        if not pend or self.book.mid0 is None:
            if pend and self.book.mid0 is None:
                self._unseen_pos = 0.0
            return
        if mid is None:
            return
        self.book.cash -= pend * mid
        self._unseen_pos = 0.0
        if abs(pend) * mid >= 1.0:
            _log(f"day book: {pend:+g} {UNIT_LABEL} of position no fill was booked for, "
                 f"booked at the mid {mid:g} (no PnL)")
        self._save_book()

    def _read_orders(self, now: float) -> None:
        """Drop tracked orders the venue no longer lists (filled or
        cancelled — their fills come on the stream) and cancel strays."""
        if not LIVE_TRADING:
            return
        if self.reads is not None:
            snap, err = self.reads.take_orders()
            if err:
                self.log_once("orders_read", f"open-orders read failed: {err}")
            if snap is None:
                return
            t0, _t1, orders = snap
        else:
            if now - self._orders_read_t < POSITION_READ_S:
                return
            t0 = now
            try:
                orders = list(self.venue.open_orders())
            except Exception as e:                           # noqa: BLE001
                self.log_once("orders_read", f"open-orders read failed: {e}")
                self._orders_read_t = now
                return
        self._orders_read_t = t0
        self._last_msgs.pop("orders_read", None)
        opens = {str(o.order_id) for o in orders}
        for key, lv in list(self.live.items()):
            # an order placed or amended after the read was sent is no news
            if (lv.order_id not in opens and lv.placed_ts < t0
                    and now - lv.placed_ts > GONE_AFTER_S):
                self.live.pop(key, None)
        self._cancel_strays(opens=orders, read_t0=t0)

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
                if isinstance(tr, tuple):               # an extra leg's: (name, fill)
                    self.legs[tr[0]].book_fill(tr[1])
                else:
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
                   taker_or_maker=getattr(tr, "taker_or_maker", "") or "", source="ws", lv=lv,
                   raw_fee=_raw_fee(tr), fee_ccy=str(tr.fee_currency or ""))

    def fill_fair(self) -> Optional[float]:
        """The strategy's fair value now, stamped on a fill booked live (the
        panel's markers); None: the strategy has none."""
        return None

    def _book(self, *, side: str, units: float, price: float, fee: Optional[float],
              trade_id: str, order_id, ts: float, key: str, purpose: str,
              taker_or_maker: str, source: str, lv: Optional[Live] = None,
              raw_fee=_UNSET, fee_ccy: str = "") -> None:
        """One of this bot's fills: on file, in the position and the risk day."""
        rec = _reporting.fill_record(EXCHANGE_ID, trade_id=trade_id, ts=ts, side=side,
                                     amount=units, price=price, symbol=SYMBOL_VENUE,
                                     fee_usd=fee, order_id=order_id, source=source, key=key,
                                     purpose=purpose, taker_or_maker=taker_or_maker)
        tid = str(trade_id)
        if tid in self._seen_fills:
            return                       # a re-delivery of a fill already booked
        self._seen_fills.add(tid)
        self._last_fill_t = time.time()
        # the strategy's fair value at the fill, booked live: the chart puts
        # the fill against it (2026-12-17: a minute-old one from the history
        # put JP225's fills 5 bps off where they traded)
        if abs(self._last_fill_t - ts) <= FILL_FAIR_MAX_S:
            try:
                fair = self.fill_fair()
            except Exception:                                # noqa: BLE001
                fair = None
            if fair:
                rec["fair"] = float(fair)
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
        self._halt_on_fee(fee if raw_fee is _UNSET else raw_fee, taker_or_maker, tid, side,
                          units, price, SYMBOL_VENUE, ccy=fee_ccy)
        try:
            self.on_fill(side, units, price, key)
        except Exception as e:                               # noqa: BLE001
            _log(f"ERROR in on_fill(): {e}")

    def _fee_quote(self, tr, price: float, venue=None) -> Optional[float]:
        """The fill's fee in the quote currency where it can be told."""
        venue = venue or self.venue
        if tr.fee is None:
            return None
        ccy = str(tr.fee_currency or "").upper()
        if not ccy or ccy == str(venue.quote).upper() or ccy in _reporting.STABLE_USD:
            return float(tr.fee)
        if ccy == str(venue.base).upper():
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
            # what changed while the bot was down (fills it never saw):
            # booked at the mid once one is known (_book_unseen)
            try:
                saved = float(json.loads(BOOK_FILE.read_text(encoding="utf-8"))
                              .get("position_units"))
            except (OSError, ValueError, TypeError):
                saved = None
            self._unseen_pos = 0.0 if saved is None else self.pos_units - saved
            if abs(self._unseen_pos) > 1e-9:
                _log(f"day book: the position moved {self._unseen_pos:+g} {UNIT_LABEL} while "
                     f"the bot was down — booked at the mid, no PnL")
        else:
            self.book = DayBook(day=_day(), pos0=self._book_pos(), mid0=None)
            self._unseen_pos = 0.0

    def _halt_on_fee(self, fee: Optional[float], taker_or_maker: str, tid: str, side: str,
                     units: float, price: float, symbol: str, ccy: str = "") -> None:
        """HALT_ON_FEE: a fill that paid a commission stops all trading.
        ``fee``: the fill's own fee, in whatever coin it was charged (> 0:
        paid; 0 or less: none, or a rebate). A fill whose fee is not known
        counts as paid when it was a taker (a market order's own fill)."""
        if not HALT_ON_FEE:
            return
        if fee is not None:
            if fee <= 1e-12:
                return
            what = f"paid a commission of {fee:.6g}{(' ' + ccy) if ccy else ''}"
        elif str(taker_or_maker).lower() == "taker":
            what = "was a taker fill (fee not reported: counted as paid)"
        else:
            return
        self.disable_trading(f"fill {tid} ({side} {units:g} {symbol} @ {price:g}) {what} "
                             f"(HALT_ON_FEE)")

    def _check_drawdown(self, pnl: Optional[float], now: float) -> bool:
        """MAX_DAILY_DRAWDOWN_USD: today's PnL this far below the day's high
        halts trading (disable_trading; the book keeps it, so a restart the
        same day halts again). The high counts only a PnL HELD for
        LOSS_CONFIRM_S (the lowest of that window), and the breach must hold
        as long (the highest of it): one bad position read neither raises the
        high nor trips the limit. True = halted."""
        if not MAX_DAILY_DRAWDOWN_USD:
            return False
        b = self.book
        if b.halted and str(b.halted).startswith("daily drawdown"):
            self.disable_trading(b.halted)
            return True
        if pnl is None:
            return False
        if b.capital is None:
            value, mid = getattr(self.venue, "balance_value", None), self.mid()
            if value and mid:                     # base units -> quote ccy
                b.capital = float(value) * float(mid)
                self._save_book()
        limit = drawdown_limit(MAX_DAILY_DRAWDOWN_USD, b.capital)
        if limit is None:
            self.log_once("dd_off", f"MAX_DAILY_DRAWDOWN_USD {MAX_DAILY_DRAWDOWN_USD}: "
                                    f"the day's capital is not known yet - not checked")
            return False
        self._last_msgs.pop("dd_off", None)
        w = self.__dict__.setdefault("_dd_win", deque())
        w.append((now, pnl))
        while w and w[0][0] < now - LOSS_CONFIRM_S:
            w.popleft()
        if b.peak is None:
            b.peak = 0.0                          # the day's start
        if now - w[0][0] < LOSS_CONFIRM_S * 0.8:
            return False                          # not a whole window yet
        held_low, held_high = min(p for _, p in w), max(p for _, p in w)
        if held_low > b.peak:
            b.peak = held_low
            if now - getattr(self, "_dd_saved", 0.0) >= 30.0:
                self._dd_saved = now
                self._save_book()
        dd = b.peak - held_high
        if dd < limit:
            return False
        b.halted = (f"daily drawdown {dd:,.2f} from the day's high {b.peak:,.2f} reached "
                    f"MAX_DAILY_DRAWDOWN_USD {MAX_DAILY_DRAWDOWN_USD} ({limit:,.2f})")
        self._save_book()
        self.disable_trading(b.halted)
        return True

    def disable_trading(self, why: str) -> None:
        """The strategy stops itself: every order of every market pulled and
        nothing sent until the bot is restarted (the panel shows why)."""
        if self.trading_disabled:
            return
        self.trading_disabled = why
        _log(f"TRADING DISABLED by the strategy: {why} — every order pulled, none sent "
             f"until the bot is restarted")
        _alert("critical", "TRADING DISABLED",
               f"{why} — every order pulled, none sent until the bot is restarted. "
               f"The position is left as it is.", "disabled")
        self._pull_all("disabled by the strategy")
        self.intended = []
        for lg in self._legs():
            lg.intended = []

    def _confirm_loss(self, now: float) -> tuple[list[str], bool]:
        """``(reasons to halt on now, confirming)``: a daily-LOSS reason is
        held back until the venue's position read agrees and the breach has
        lasted LOSS_CONFIRM_S (other reasons pass at once)."""
        loss = [r for r in self.limit_reasons if r.startswith("daily loss")]
        if not loss:
            self._loss_seen_t = None
            return self.limit_reasons, False
        if getattr(self, "_loss_seen_t", None) is None:
            self._loss_seen_t = now
            self._read_position(force=True)          # the venue's figure, not the booked one
            pnl, volume = self._day_totals()
            volume -= getattr(self, "volume_base", 0.0)
            self.limit_reasons = limit_reasons(
                self.book, pnl, max_loss=MAX_DAILY_LOSS_USD,
                max_volume=None if DAILY_VOLUME_ACTION == "stop" else MAX_DAILY_VOLUME_USD,
                volume=volume)
            if not any(r.startswith("daily loss") for r in self.limit_reasons):
                _log(f"daily loss check: {loss[0]} on the booked position, not on the "
                     f"venue's — not a loss (no halt)")
                self._loss_seen_t = None
                return self.limit_reasons, False
        others = [r for r in self.limit_reasons if not r.startswith("daily loss")]
        if now - self._loss_seen_t < LOSS_CONFIRM_S:
            self.log_once("loss_confirm", f"daily loss check: {loss[0]} — confirming for "
                                          f"{LOSS_CONFIRM_S:g}s (close-only meanwhile)")
            return others, True
        self._last_msgs.pop("loss_confirm", None)
        return self.limit_reasons, False

    def order_refused(self, what: str) -> None:
        """An immediate order the venue refused: MAX_REFUSED_IN_A_ROW of them
        in a row (any market) disable trading until a restart."""
        self.refused_in_a_row = getattr(self, "refused_in_a_row", 0) + 1
        self.order_error(what)
        _log(f"order refused ({self.refused_in_a_row} of {MAX_REFUSED_IN_A_ROW} in a row): "
             f"{str(what)[:400]}")
        if self.refused_in_a_row >= MAX_REFUSED_IN_A_ROW:
            self.disable_trading(f"{self.refused_in_a_row} orders refused in a row by the "
                                 f"venue — last: {str(what)[:300]}")

    def order_taken(self) -> None:
        self.refused_in_a_row = 0
        self.order_ok()

    def order_error(self, what: str) -> None:
        """An order operation that failed: MAX_ORDER_ERRORS_IN_A_ROW of them in
        a row (any kind, any market) stop the bot. A refusal for the venue's
        RATE LIMIT is no error: it pauses the bot (RATE_LIMIT_PAUSE_S)."""
        if RATE_LIMIT_PAUSE_S > 0 and rate_limited(what):
            self.rate_limit_hit(what)
            return
        if stream_down(what):
            self.stream_down_hit(what)
            return
        if not MAX_ORDER_ERRORS_IN_A_ROW:
            return
        self.errors_in_a_row = getattr(self, "errors_in_a_row", 0) + 1
        if self.errors_in_a_row >= MAX_ORDER_ERRORS_IN_A_ROW and not getattr(self, "error_stop", None):
            self.error_stop = (f"{self.errors_in_a_row} order errors in a row "
                               f"(MAX_ORDER_ERRORS_IN_A_ROW) — last: {str(what)[:300]}")
            _log(f"STOPPING: {self.error_stop}")
            _alert("critical", "STOPPING", self.error_stop, "error_stop")

    def order_ok(self) -> None:
        self.errors_in_a_row = 0

    def _reborn(self, old_id: str, new_id: str) -> None:
        """An amended order's age, for a later cancel's penalty: counted from
        the amend (the venue's own rule is not published: the younger age
        costs more points, so the counter errs on the safe side)."""
        self._born.pop(old_id, None)
        self._born[new_id] = time.monotonic()

    def stream_down_hit(self, what) -> None:
        """The gateway's stream of the market is down: no error, and nothing
        new is sent for STREAM_DOWN_PAUSE_S (the gate holds the quotes)."""
        now = time.time()
        first = now >= self.__dict__.get("_stream_pause_until", 0.0)
        self._stream_pause_until = now + STREAM_DOWN_PAUSE_S
        self.counters["stream_down"] = self.counters.get("stream_down", 0) + 1
        if first:
            _log(f"the gateway's stream is down ({str(what)[:200]}) — no new orders for "
                 f"{STREAM_DOWN_PAUSE_S:g}s, not counted as an order error")
            self._event("stream_down", result="paused", msg=str(what)[:300],
                        pause_s=STREAM_DOWN_PAUSE_S)

    def rate_limit_hit(self, what) -> None:
        """The venue's rate limit: pull every order now (the gate keeps them
        pulled) and quote again after RATE_LIMIT_PAUSE_S."""
        self.rate_counter.full()
        now = time.time()
        first = now >= self._rate_pause_until
        self._rate_pause_until = max(self._rate_pause_until, now + RATE_LIMIT_PAUSE_S)
        self.rate_limits = getattr(self, "rate_limits", 0) + 1
        if not first:
            return
        _log(f"RATE LIMITED by the venue ({str(what)[:200]}) — every order pulled, quoting "
             f"again in {RATE_LIMIT_PAUSE_S:g}s (RATE_LIMIT_PAUSE_S)")
        self._event("rate_limit", result="paused", msg=str(what)[:300],
                    pause_s=RATE_LIMIT_PAUSE_S)
        try:
            self._pull_all("rate limited by the venue")
        except Exception as e:                               # noqa: BLE001
            _log(f"WARNING: pulling the orders after the rate limit failed: {e} "
                 f"(the gate tries again on the next pass)")

    def pending_volume(self) -> float:
        """The notional of every immediate order sent and not yet confirmed
        (an IOC awaiting its fill, any market): counted as volume already."""
        trackers = [getattr(self, "ioc", None)] + [lg.ioc for lg in self._legs()]
        return sum(float(tr.flight.get("notional") or 0.0) for tr in trackers
                   if tr is not None and tr.flight)

    def volume_room(self) -> Optional[float]:
        """What the daily volume limit still allows today (quote currency:
        every market's fills plus the immediate orders still awaiting theirs;
        None: no limit)."""
        if MAX_DAILY_VOLUME_USD is None:
            return None
        _, volume = self._day_totals()
        volume -= getattr(self, "volume_base", 0.0)
        return max(0.0, float(MAX_DAILY_VOLUME_USD) - volume - self.pending_volume())

    def volume_blocks(self, q: Quote, notional: float) -> Optional[str]:
        """Why an IMMEDIATE order (IOC, market) may not be sent: it would take
        the day's volume — fills, plus the orders still awaiting theirs, plus
        this one at its price — past MAX_DAILY_VOLUME_USD. Counted BEFORE
        it is sent, so the limit is never crossed. Under
        DAILY_VOLUME_ACTION 'close_only' an exit still goes; None: allowed."""
        room = self.volume_room()
        if room is None or (DAILY_VOLUME_ACTION == "close_only" and q.purpose == "exit"):
            return None
        if notional > room + 1e-9:
            return (f"{notional:,.2f} would cross the daily volume limit "
                    f"({MAX_DAILY_VOLUME_USD:,.2f}: {room:,.2f} left after the fills and "
                    f"the orders awaiting theirs)")
        return None

    def _stop_on_volume(self, why: str) -> None:
        """DAILY_VOLUME_ACTION 'stop': every order pulled, nothing traded until
        the bot is restarted (on file, so a restart can re-arm the limit)."""
        self.volume_stop = why
        _log(f"daily volume limit: {why} — TRADING DISABLED: every order pulled, none sent "
             f"until the bot is restarted")
        self._pull_all("daily volume limit (stop)")
        self.intended = []
        self.book.halted = f"{why} (stopped until restart)"
        self._save_book()

    def _rearm_volume(self) -> None:
        """A run stopped by the volume limit today: this run's limit counts the
        volume from here (the restart is the re-arm)."""
        try:
            d = json.loads(BOOK_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if ((d.get("day_book") or {}).get("day") != _day()) or self.book.day != _day():
            return                               # another risk day: nothing carried over
        if d.get("volume_stop"):
            _pnl, volume = self._day_totals()
            self.volume_base = volume
            self.book.halted = None
            _log(f"the last run stopped on the daily volume limit: re-armed, the limit counts "
                 f"from today's {volume:,.0f}")
            self._save_book()
        elif d.get("volume_base"):
            self.volume_base = float(d["volume_base"])      # re-armed earlier today

    def _load_leg_books(self) -> None:
        try:
            d = json.loads(BOOK_FILE.read_text(encoding="utf-8")).get("legs") or {}
        except (OSError, ValueError):
            d = {}
        for lg in self._legs():
            b = (d.get(lg.name) or {}).get("day_book") or {}
            lg.book = (DayBook.from_dict(b) if b.get("day") == _day()
                       else DayBook(day=_day(), pos0=lg.pos_units, mid0=None))

    def _save_book(self) -> None:
        try:
            _atomic_write(BOOK_FILE, {"engine": "single", "ts_utc": _utcnow(),
                                      "position_units": self.pos_units,
                                      "day_book": self.book.to_dict(),
                                      "volume_stop": getattr(self, "volume_stop", None),
                                      "volume_base": getattr(self, "volume_base", 0.0),
                                      "legs": {lg.name: {"symbol": lg.symbol,
                                                         "position_units": lg.pos_units,
                                                         "day_book": lg.book.to_dict()}
                                               for lg in self._legs()}})
        except OSError as e:
            self.log_once("book_io", f"cannot write {BOOK_FILE.name}: {e}")

    def _book_pos(self) -> float:
        """What the day book values: the position (BALANCED: against the
        day's held 50 / 50 target, so the idle inventory's own move is not
        the bot's PnL, as in the live arb engine)."""
        return self.pos_units

    def _roll_day(self, now: float) -> None:
        mid = self.mid()
        if self.book.day != _day(now):
            pnl, volume = self._day_totals()
            if BALANCED:
                # the new day's 50 / 50 target first: the book starts from
                # the position against it
                try:
                    self._read_position(force=True)
                except Exception as e:                       # noqa: BLE001
                    _log(f"risk day roll: position not re-read ({e})")
            _log(f"risk day {self.book.day} closed: PnL {pnl if pnl is None else round(pnl, 2)}, "
                 f"volume {volume:,.0f}" + (" — limits reset" if self.book.halted else ""))
            self.book = DayBook(day=_day(now), pos0=self._book_pos(), mid0=mid)
            self._unseen_pos = 0.0                   # the new day starts from it
            self.volume_base = 0.0
            for lg in self._legs():
                lg.book = DayBook(day=_day(now), pos0=lg.pos_units, mid0=lg.mid())
            self._save_book()
            return
        changed = False
        # BALANCED: the position means nothing until the day's 50 / 50 target
        # is taken (it needs a mid: at start the first read counts the whole
        # holding), so the day starts from the first position against it
        ready = not BALANCED or getattr(self.venue, "_balance_taken", None) is not None
        if self.book.mid0 is None and mid is not None and ready:
            self.book.mid0, self.book.pos0 = mid, self._book_pos()
            self._unseen_pos = 0.0
            changed = True
        if ready:
            self._book_unseen(mid)
        for lg in self._legs():
            m = lg.mid()
            if lg.book.mid0 is None and m is not None:
                lg.book.mid0, lg.book.pos0 = m, lg.pos_units
                changed = True
        if changed:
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
        tot_pnl, tot_volume = self._day_totals()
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
            "rate_counter": ({"value": round(self.rate_counter.value(), 1),
                              "max": self.rate_counter.max, "waits": self.rate_counter.waits}
                             if self.rate_counter.on else None),
            "close_only_reasons": close_reasons,
            "risk": {"day": self.book.day, "pnl": tot_pnl,
                     "volume": tot_volume,
                     "fees": self.book.fees + sum(lg.book.fees for lg in self._legs()),
                     "fills": self.book.fills + sum(lg.book.fills for lg in self._legs()),
                     "halted": self.book.halted,
                     "max_daily_loss": MAX_DAILY_LOSS_USD,
                     "max_daily_volume": MAX_DAILY_VOLUME_USD,
                     # what the volume cap counts (since a re-arm, if any)
                     "cap_volume": tot_volume - getattr(self, "volume_base", 0.0),
                     # MAX_DAILY_DRAWDOWN_USD: the day's held high, the capital a
                     # '1%' is a share of, the limit in the quote ccy
                     "max_daily_drawdown": MAX_DAILY_DRAWDOWN_USD,
                     "drawdown_peak": self.book.peak,
                     "drawdown_capital": self.book.capital,
                     "drawdown_limit": (drawdown_limit(MAX_DAILY_DRAWDOWN_USD, self.book.capital)
                                        if MAX_DAILY_DRAWDOWN_USD else None),
                     "quote_ccy": SYMBOL_VENUE.split("/")[1].split(":")[0]
                                  if "/" in SYMBOL_VENUE else "",
                     "daily_volume_action": DAILY_VOLUME_ACTION,
                     "volume_stop": self.volume_stop,
                     "trading_disabled": self.trading_disabled,
                     "max_long": MAX_POSITION_UNITS, "max_short": MAX_SHORT_UNITS},
            "orders": [{"key": lv.key, "side": lv.side, "price": lv.price, "size": lv.size,
                        "id": lv.order_id, "purpose": lv.purpose} for lv in self.live.values()],
            "intended": [{"key": q.key, "side": q.side, "price": q.price, "size": q.size,
                          "purpose": q.purpose} for q in self.intended],
            "clamped": self.clamp_notes, "counters": dict(self.counters),
            "last_error": self.last_error, "custom": extra,
            "legs": {lg.name: lg.state() for lg in self._legs()},
        }
        try:
            _atomic_write(STATE_FILE, state)
        except OSError as e:
            self.log_once("state_io", f"cannot write {STATE_FILE.name}: {e}")
        self._history(now, state)

    def _history(self, now: float, state: dict) -> None:
        """One row of figures (numbers only) every HISTORY_S: the strategy's
        own (state()) by name, then the bot's by dotted path."""
        if now - getattr(self, "_history_t", 0.0) < HISTORY_S:
            return
        self._history_t = now
        row: dict = {}
        for k, v in (state.get("custom") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v:
                row[k] = v
        risk = state.get("risk") or {}
        for k, v in (("pos_units", state.get("pos_units")), ("risk.pnl", risk.get("pnl")),
                     ("risk.volume", risk.get("volume"))):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                row.setdefault(k, v)
        for name, lg in (state.get("legs") or {}).items():
            v = lg.get("pos_units")
            if isinstance(v, (int, float)):
                row.setdefault(f"legs.{name}.pos_units", v)
        if not row:
            return
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": round(now, 1), "v": row}) + "\n")
            if f.stat().st_size > HISTORY_MAX_BYTES:            # keep the newer half
                lines = f.read_text(encoding="utf-8").splitlines(keepends=True)
                tmp = f.with_suffix(".tmp")
                tmp.write_text("".join(lines[len(lines) // 2:]), encoding="utf-8")
                os.replace(tmp, f)
        except OSError as e:
            self.log_once("history_io", f"cannot write {HISTORY_NAME}: {e}")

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
        for lg in self._legs():
            lg.report(now)

    # ── teardown ─────────────────────────────────────────────────────────────
    def teardown(self) -> None:
        self._shutdown = True
        if self.reads is not None:
            self.reads.stop()
        try:
            self._finish_amends()
        except Exception as e:                               # noqa: BLE001
            _log(f"WARNING: amends in flight at exit: {e}")
        if LIVE_TRADING and self.venue.client is not None:
            for lv in list(self.live.values()):
                self._cancel(lv, "shutdown")
            self._cancel_strays()
        for lg in self._legs():
            try:
                lg.teardown()
            except Exception as e:                           # noqa: BLE001
                _log(f"WARNING: leg {lg.name} teardown: {e}")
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
__all__ = ["IocTracker", "SingleExchangeEngine", "Quote", "LegSpec", "LIVE_TRADING", "SYMBOL_VENUE", "EXCHANGE_ID",
           "UNIT_LABEL"]
