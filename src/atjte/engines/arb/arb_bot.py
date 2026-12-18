"""Crypto <-> MT5 market-making ENGINE — the code shared by every strategy
under ``strategies/``, on a SPOT or a PERPETUAL crypto market.

``CrossExchangeEngine`` owns everything EXCEPT the quoting decision: venue connections,
the CCXT Pro websocket feed, fill accounting, immediate MT5 hedging, the
reconcile state machine, margin / funding gates, the session gate,
amend-chasing of resting quotes, risk limits, trading blackouts, state
persistence and teardown. A strategy is a subclass living in its own folder
(``strategies/<name>/<name>.py``) that implements
:meth:`CrossExchangeEngine._target_orders` (the desired order set) plus two small hooks,
next to its own ``strategy_settings.py``:

- ``strategies/fixed_bot`` — one buy and one sell at fixed spread levels
- ``strategies/fixed_entry_exit`` — a fixed entry and a fixed exit level per
  direction, one direction held at a time
- ``strategies/bollinger_bot`` — Bollinger-band quoting of the spread
- ``strategies/grid_bot`` — static two-sided inventory grid of the spread
- ``strategies/grid_futures_bot`` — the grid with its center on a dated
  future's fair basis (carry x days to expiry), re-set once a day

Import contract: the strategy entry point puts ITS folder first on
``sys.path`` and then imports this module, which reads ``strategy_settings``
from there — one engine, N strategies, each with its own settings and its
own state files (``bot_state.json``, ``position_state.json``,
``stop.signal``, ``logs/``) in its folder (``STRATEGY_DIR`` below). Never
import this module without a strategy dir on the path; dashboards only read
the state files.

Settings: a strategy's file holds ONLY ``LIVE_TRADING`` and its own tunables.
Every engine setting (symbols, quote mechanics, hedging, reconcile, gates —
the names in ``base_settings.py``) defaults from there and may be
overridden by redefining it in the strategy's file; the overridden names are
logged in the startup banner (``ENGINE_OVERRIDES``).

Spot or perpetual — the engine ASKS, it does not assume. Everything that
differs between the two lives in ``atjte.engines.arb.venue`` (which has the full
table); the engine reads ``self.venue`` and gates the perp-only features on
``self.is_perp``:

- **The position** is ``Venue.position_units``: on a perpetual the venue's
  own SIGNED contract position (short outright, no base inventory); on spot
  the base balance MINUS ``BASE_INVENTORY_UNITS`` — coin the account holds
  and hedges elsewhere, which is what lets a spot bot sell as well as buy.
  Either way MT5 hedges the whole of it: target MT5 net = −position.
- **How big an entry may be** is ``Venue.entry_capacity``: on a perpetual,
  available margin ÷ (price × the contract's initial-margin rate ×
  ``PLACE_MARGIN_SAFETY``), re-read ≤ 2 s before every placement, with a low
  figure closing the book to entries (``MIN_VENUE_AVAILABLE_MARGIN_USD``);
  on spot, the free quote balance for a buy and the free base balance for a
  sell — spot cannot sell what it does not hold.
- **Exits are reduce-only where the venue has the flag** (perpetuals,
  ``REDUCE_ONLY_EXITS``): the venue itself then guarantees an exit can never
  flip the position. On spot the parameter is dropped rather than rejected,
  and the size clamp is the guard.
- **Funding** is a perpetual concept: the rate is published in the heartbeat,
  each settled period moves from unrealized into the day's realized PnL, and
  ``FUNDING_RATE_MAX_ABS`` can gate the side that would pay. Inert on spot.
- **Amends** use the venue's ``editOrder`` where it has one — 1 API call, the
  order id (and with it the fill accounting) survives. A ``filled`` edit
  status is RETURNED by some venues rather than raised and is handled as
  "order gone"; a venue without ``editOrder`` re-prices by cancel/replace.
- **Liveness** is venue-aware and never claims more than the venue gives:
  an explicit heartbeat channel where one exists, the websocket client's
  connection state where none does. See ``venue_feed``.

Shared mechanics (every strategy, either market kind):

- spread = crypto mid − k × MT5 mid, in USD per BASE UNIT, where k is
  ``HEDGE_RATIO`` (1 unless the legs quote different units — a GLD share vs
  XAUUSD); the MT5 symbol is the reference price. Orders are post-only
  maker limits (unless ``ALLOW_TAKER_ENTRY`` / ``ALLOW_TAKER_EXIT`` lets
  that purpose's orders sit at their level unclamped and take) priced at ``k × MT5_bid + level`` (buys) / ``k × MT5_ask +
  level`` (sells) — the price each side's hedge would execute at — so an
  order can only ever fill at spread ≈ level net of the MT5 symbol's own
  spread. The hedge is k MT5 units per venue unit: the engine keeps the
  MT5 book in VENUE units (one lot = contract_size / k of them), so every
  size, threshold and tolerance is in venue units whatever k is. Any open order on the symbol
  the bot is not tracking is cancelled — at startup, by the 30 s safety
  poll, and again at shutdown. **At most one buy and one sell order rest on
  the venue** (``grid_model.one_per_side``).
- Real-time via CCXT Pro websockets (``venue_feed``): the ticker feed prices
  the quotes, and every own fill is hedged on MT5 **immediately** (opposite
  market order on the MT5 symbol, magic-tagged). The main
  loop is event-driven (``_loop_once``): a ws fill or a BBO push wakes
  it at once, the MT5 tick is polled every ``MT5_TICK_POLL_S`` (10 ms — the
  terminal has no push API), and each event runs the fast pass that
  re-prices and amends every resting quote — bursts coalesced to one pass
  per ``QUOTE_THROTTLE_S`` (50 ms), a pass at least every
  ``QUOTE_REFRESH_INTERVAL_S`` (0.1 s) in a quiet market — so hedge latency
  is the venue round-trip and quote lag is bounded by the throttle plus
  round-trips, venue calls paced by a token bucket.
- The websocket is a hard requirement. With the BBO stale, the public
  connection silent or the private fill stream not confirmed up the bot
  SLEEPS: every resting quote is cancelled and nothing is priced off REST
  snapshots. Only the exposure work keeps running while asleep (REST order
  poll, reconcile, margin gates), and quoting resumes by itself
  (:meth:`CrossExchangeEngine._ws_gate`).
- Hedging and reconcile act on REAL exposure — the venue's perp position vs
  the MT5 net book, both re-read from the venues — never on the bot's
  internal fill ledger, which can drift without changing what is at risk.
  A reconcile check runs at startup and every ``RECONCILE_INTERVAL_S``
  (15 min); a discrepancy is re-checked after ``RECONCILE_RECHECK_DELAY_S``
  (15 s) and only hedged if it persists.
- One bot per contract: all strategies share the position and the MT5
  hedge book (same ``MT5_MAGIC``), so a live start is refused while ANY
  strategy folder's heartbeat is fresh (:meth:`CrossExchangeEngine._assert_single_bot`).

Risk controls (``atjte.engines.common.risk``, all off by default, every strategy
inherits them):

- **Daily limits** — ``MAX_DAILY_LOSS_USD``,
  ``MAX_DAILY_VENUE_VOLUME_USD``, ``MAX_DAILY_MT5_VOLUME_USD`` — REQUIRED for
  a LIVE start (the loss and a volume cap on each exchange:
  :meth:`CrossExchangeEngine._assert_daily_limits`). The day's
  PnL is **marked to market** (2026-10-19): the closing fills of both legs
  through one average-cost ledger each, in USD/unit, plus each funding period
  that settles, less the venue's fees and the MT5 commission + swap of the
  bot's deals, PLUS the open position's move since the day began
  (:func:`~atjte.engines.arb.risk.open_change`) — an open drawdown trips it,
  and a position carried across midnight counts only today's move. The volumes are traded notional per venue. A breach latches
  CLOSE-ONLY — exits keep quoting, no new entry — for the rest of the day
  (midnight in the ACP timezone, ``atjte.clock``); the day's book is
  persisted with the position state, so a restart resumes the same day
  rather than starting the count again.
- **Trading blackouts** (``atjte.engines.common.blackout``) — quoting is suspended
  around the moments where the perp and the CFD stop moving together:
  ``SESSION_REOPEN_BLACKOUT_MIN`` (2 min after the MT5 quote starts ticking
  again — every open, halt and the Sunday reopen, no schedule needed),
  ``DAILY_BREAKS`` (recurring wall-clock times in ``BLACKOUT_TZ``: the
  rollover, a session open) and ``MACRO_EVENTS`` (absolute moments: CPI,
  NFP, FOMC), each with its own ``before``/``after`` window
  (``BLACKOUT_BEFORE_MIN`` / ``BLACKOUT_AFTER_MIN``, 2/2). Inside a window
  NO quote rests — deliberately not "close-only", which would leave an exit
  hanging through the release — while hedging, reconcile and the margin
  gates keep running and the position stays hedged. The margin de-risk exit
  below out-ranks a blackout. A mis-typed schedule or an unknown timezone
  raises at import, not at the release.
- **Margin de-risk** — ``DERISK_VENUE_AVAILABLE_MARGIN_USD``,
  ``DERISK_VENUE_LIQ_DISTANCE_PCT``, ``DERISK_MT5_MARGIN_LEVEL``,
  ``DERISK_MT5_FREE_MARGIN``. Any of these breached while a position is open
  takes the strategy off the book entirely and rests ONE reduce-only
  post-only order of the strategy's order size (the next once it fills)
  AT THE TOUCH (join the best ask to
  sell a long, the best bid to cover a short), re-priced to the touch every
  pass, until the position is flat — the MT5 hedge unwinds with it
  through the normal per-fill hedging. The latch is **sticky until the
  process restarts** (``sample_project``'s ``_risk_latched``: the signals
  all recover once flat, so an automatic release would re-open into the same
  risk), and is deliberately never armed by a figure that could not be read
  (see :func:`atjte.engines.common.risk.derisk_reasons`).

Safety: ``LIVE_TRADING = False`` runs the full loop and writes every
intended quote/hedge to ``bot_state.json`` without sending any order.
Every platform connection goes through a GATEWAY (``atjte.gateways``): the
crypto leg through ``VENUE_CLIENT`` (a connector in ``atjte.clients.gateway``;
empty = the venue's default one), the MT5 hedge through ``MT5_CLIENT`` (the
MT5 gateway's). This process holds no venue key and opens no venue or
terminal connection; the only credential it reads is the loopback token,
by name. Never print it — this project is livestreamed.
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# ── binding ─────────────────────────────────────────────────────────────────
# The strategy is bound by IMPORT ORDER: whoever imports this module —
# ``atjte.runtime.run_strategy`` for ``python -m atjte bot <strategy_dir>``,
# or a test fixture — has put the strategy folder FIRST on sys.path, so
# ``strategy_settings`` below resolves to that strategy's file. The project's
# project_settings.py is then loaded BY PATH from that folder's grandparent.
# ONE strategy per process.
import importlib.util                                                   # noqa: E402

try:
    import strategy_settings as _settings                           # noqa: E402
except ImportError as _e:   # imported without a strategy dir on sys.path
    raise ImportError(
        "atjte.engines.arb.arb_bot must be imported with the strategy folder — "
        "the one holding strategy_settings.py — first on sys.path: run a strategy "
        "with `python -m atjte bot <strategy_dir>` (atjte.runtime.bind_strategy)") from _e

# The strategy's own folder: its settings live here and so do all its state
# files. Sibling strategies are the other folders under STRATEGIES_ROOT; the
# PROJECT is the folder above that, and its project_settings.py is the layer
# between the engine defaults and the strategy file.
STRATEGY_DIR = Path(_settings.__file__).resolve().parent
STRATEGIES_ROOT = STRATEGY_DIR.parent
PROJECT_DIR = STRATEGIES_ROOT.parent
PROJECT_SETTINGS_FILE = PROJECT_DIR / "project_settings.py"


def _load_project_settings(path: Path):
    """The project's settings module, loaded BY PATH — never through
    sys.path, so no other folder's file of that name can shadow it."""
    if not path.is_file():
        raise RuntimeError(
            f"{STRATEGIES_ROOT.name}/{STRATEGY_DIR.name} is not inside a project: "
            f"no {path.name} in {PROJECT_DIR}. A strategy runs from its copy in "
            f"<project>/strategies/<name>/ (the control panel's '+ New strategy' "
            f"makes one), never from the strategy_types library")
    spec = importlib.util.spec_from_file_location("project_settings", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_project = _load_project_settings(PROJECT_SETTINGS_FILE)

# The two Kraken engines this one replaced spelled their settings for
# Kraken and in ounces (SYMBOL_KRAKEN, GRID_UNIT_OZ, MIN_KF_AVAILABLE_MARGIN_USD
# …); their project and strategy files still do. Every legacy name a file
# defines gains its canonical twin here, BEFORE anything reads a setting —
# the engine and the strategy types then know canonical names only — and a
# Kraken project's unstated identity (the exchange, the market kind, the
# unit) is filled from its ENGINE literal and symbol.
from ... import venues as _venues                                       # noqa: E402
from ..common import aliases as _aliases                                # noqa: E402
LEGACY_NAMES_USED = sorted(set(_aliases.canonicalise(_project))
                           | set(_aliases.canonicalise(_settings)))
IDENTITY_FILLED = _aliases.identity_defaults(_project)

from atjte.clients.base import (OrderSide, OrderStatus, OrderType,  # noqa: E402
                                PositionSide, Trade)
from atjte.instance_lock import InstanceLock as _InstanceLock  # noqa: E402
from atjte import reporting as _reporting                              # noqa: E402
from atjte import clock as _clock                                      # noqa: E402
from atjte import events as _events                                    # noqa: E402
from atjte import workspace as _ws                                     # noqa: E402

from ..common.grid_model import DesiredOrder, one_per_side, round_to_step  # noqa: E402
from ... import units as _units                                        # noqa: E402
from . import base_settings as _base                                   # noqa: E402
from .risk import (                                                    # noqa: E402
    DayBook, Ledger, combined_unrealized, daily_limit_reasons, daily_limits_missing,
    drawdown_reason,
    derisk_reasons, funding_settled, liq_distance_pct, open_change,
)
from ..common import blackout as _blackout                             # noqa: E402
from ..common import ratio as _ratio                                   # noqa: E402
from .tick_log import FILE_NAME as _TICK_FILE, TickLog as _TickLog       # noqa: E402
from ..common import fx as _fx                                         # noqa: E402
from ..common.spread_filter import SpikeFilter                          # noqa: E402
from .venue import KIND_SPOT, KIND_SWAP, Venue                         # noqa: E402

# ── settings ─────────────────────────────────────────────────────────────────
# Three layers, the later winning: the engine defaults in base_settings.py
# (shared by every project), the project's project_settings.py (its identity
# — the exchange, the symbol on it, the MT5 symbol, the hedge magic, which
# have NO engine default — plus any engine default it redefines for all its
# strategies), and the strategy file (LIVE_TRADING + its own tunables, read
# by the strategy subclass itself, plus any name it redefines for itself
# alone). The redefined names are listed in the startup banner.
IDENTITY_SETTING_NAMES = ("EXCHANGE_ID", "SYMBOL_VENUE", "SYMBOL_MT5", "MT5_MAGIC")
# Names the PROJECT is expected to state for itself, so stating one is not
# an "override" worth reporting. Unlike the identity names these do have an
# engine default (every project would otherwise have to repeat it), which
# is why they are a separate list rather than identity.
PROJECT_CHOICE_NAMES = ("ORDER_TRANSPORT", "HEDGE_RATIO", "HEDGE_RATIO_OVERRIDE",
                        "HEDGE_RATIO_FIT_SYMBOL", "FX_CONVERSION_SYMBOL", "VENUE_CLIENT", "VENUE_CLIENT_OPTIONS",
                        "MT5_CLIENT", "MT5_CLIENT_OPTIONS")
ENGINE_SETTING_NAMES = sorted({n for n in dir(_base) if n.isupper()}
                              | set(IDENTITY_SETTING_NAMES))
# an override is a name the project file defines with a value that DIFFERS
# from the engine default: a template line restating the default (ACCOUNT =
# '') is not one
PROJECT_OVERRIDES = sorted(n for n in ENGINE_SETTING_NAMES
                           if n not in IDENTITY_SETTING_NAMES
                           and n not in PROJECT_CHOICE_NAMES
                           and n not in IDENTITY_FILLED
                           and hasattr(_project, n)
                           and getattr(_project, n) != getattr(_base, n, object()))
ENGINE_OVERRIDES = sorted(n for n in ENGINE_SETTING_NAMES if hasattr(_settings, n))

_MISSING = object()


def _cfg(name: str):
    """The strategy's value if it defines the name, else the project's, else
    the engine default. An identity setting has no engine default: it must
    be in project_settings.py (or, exceptionally, the strategy file)."""
    for src in (_settings, _project):
        v = getattr(src, name, _MISSING)
        if v is not _MISSING:
            return v
    v = getattr(_base, name, _MISSING)
    if v is _MISSING:
        raise RuntimeError(f"{PROJECT_SETTINGS_FILE} must define {name} — the "
                           f"exchange, the symbol, the MT5 symbol and the hedge "
                           f"magic are project identity and have no engine default")
    return v


# ── units written into the values (atjte.units, 2026-10-19) ─────────────────
#: the price-gap settings: price points (a plain number) or '12bps' — basis
#: points of the quoting price, converted at the first price and re-anchored
#: daily (BPS_ORIG / apply_bps)
BPS_NAMES = ("GRID_STEP", "GRID_CENTER", "GRID_TAKE_PROFIT", "GRID_FIRST_OFFSET",
             "BUY_SPREAD", "SELL_SPREAD",
             "LONG_ENTRY_SPREAD", "SHORT_ENTRY_SPREAD", "LONG_EXIT_SPREAD",
             "SHORT_EXIT_SPREAD", "BASIS_RELEASE", "BUY_MAX_SPREAD", "SELL_MIN_SPREAD",
             "ORACLE_BASIS_MAX", "OPTIMIZE_LIMIT_OFFSET", "REQUOTE_MIN_MOVE")
#: the limits: an amount (a plain number) or '2%' of the base LIMIT_BASE names,
#: taken once per risk day (CrossExchangeEngine._day_base)
LIMIT_BASE = {"MAX_DAILY_LOSS_USD": "capital", "MAX_DAILY_DRAWDOWN_USD": "capital",
              "MAX_DAILY_VOLUME_USD": "capital",
              "MAX_DAILY_VENUE_VOLUME_USD": "capital", "MAX_DAILY_MT5_VOLUME_USD": "capital",
              "MIN_VENUE_AVAILABLE_MARGIN_USD": "venue",
              "DERISK_VENUE_AVAILABLE_MARGIN_USD": "venue",
              "DERISK_VENUE_EXCESS_LIQUIDITY_USD": "venue",
              "MIN_MT5_FREE_MARGIN_OPEN": "mt5", "DERISK_MT5_FREE_MARGIN": "mt5"}
#: each unit-bearing setting's unit as it resolved ("abs" / "bps" / "pct")
UNITS: dict = {}
#: the names a LEGACY strategy-wide unit (SPREAD_UNIT 'bps' / RISK_UNIT 'pct')
#: put in bps / % because they are written as plain numbers
UNITS_LEGACY: list = []


def _normalize_units() -> None:
    """Read every unit-bearing setting's unit out of its value and leave the
    NUMBER in its place, in every settings module that defines it — so the
    strategy types, which import these names as constants, read numbers as
    they always did. A unit a setting does not take stops the bot here. A
    plain number in a file whose old strategy-wide SPREAD_UNIT / RISK_UNIT is
    'bps' / 'pct' keeps meaning what it meant (UNITS_LEGACY: the banner says
    to write the unit into the value)."""
    legacy_bps = str(_cfg("SPREAD_UNIT") or "abs").strip().lower() == "bps"
    legacy_pct = str(_cfg("RISK_UNIT") or "abs").strip().lower() in ("pct", "%", "percent")
    tables = ((BPS_NAMES, _units.SPREAD, legacy_bps, _units.BPS),
              (tuple(LIMIT_BASE), _units.LIMIT, legacy_pct, _units.PCT))
    for names, allowed, legacy, old in tables:
        for name in names:
            final = None
            for mod in (_base, _project, _settings):          # the later one wins
                raw = getattr(mod, name, _MISSING)
                if raw is _MISSING:
                    continue
                try:
                    v, unit, explicit = _units.parse(raw, allowed, name)
                except _units.UnitError as e:
                    raise RuntimeError(f"{getattr(mod, '__file__', mod)}: {e}") from None
                if explicit:
                    setattr(mod, name, v)
                final = (v, unit, explicit)
            if final is None:
                continue
            v, unit, explicit = final
            if not explicit and legacy and v is not None:
                unit = old
                UNITS_LEGACY.append(name)
            UNITS[name] = unit


_normalize_units()

if not hasattr(_settings, "LIVE_TRADING"):
    raise RuntimeError(f"strategies/{STRATEGY_DIR.name}/strategy_settings.py must "
                       f"define LIVE_TRADING (the master dry-run switch)")
LIVE_TRADING = bool(_settings.LIVE_TRADING)
EXCHANGE_ID = str(_cfg("EXCHANGE_ID")).lower()
SYMBOL_VENUE = _cfg("SYMBOL_VENUE")
MARKET_KIND = str(_cfg("MARKET_KIND") or "auto").lower()
DEFAULT_TYPE = _cfg("DEFAULT_TYPE") or ""
UNIT_LABEL = _cfg("UNIT_LABEL") or "units"
# what the strategy's size settings count (base_settings): 'contracts' are
# multiplied by the market's contract size in _venue_ready
SIZE_UNIT = str(_cfg("SIZE_UNIT") or "units").lower()
if SIZE_UNIT not in ("units", "contracts"):
    raise RuntimeError(f"SIZE_UNIT must be 'units' or 'contracts' — got {SIZE_UNIT!r}")
# k in spread = venue − k × MT5, and the hedge size per venue unit (base_settings).
# The instrument PAIR's, like the symbols: every strategy of the project
# shares the one MT5 hedge book, so a strategy of its own k would re-size the
# hedge its siblings left — the project file is the only place it may be set.
for _n in ("HEDGE_RATIO", "HEDGE_RATIO_OVERRIDE", "FX_CONVERSION_SYMBOL",
           "HEDGE_RATIO_FIT_SYMBOL", "HEDGE_RATIO_FIT_DAYS", "HEDGE_RATIO_FIT_TIMEFRAME",
           "HEDGE_RATIO_FIT_UTC", "HEDGE_RATIO_FIT_MAX_CHANGE", "HEDGE_RATIO_FIT_MIN_BARS"):
    if hasattr(_settings, _n):
        raise RuntimeError(f"strategies/{STRATEGY_DIR.name}/strategy_settings.py defines "
                           f"{_n} — it belongs in {PROJECT_SETTINGS_FILE.name} "
                           f"(one ratio per project: its strategies share the hedge book)")
HEDGE_RATIO = _cfg("HEDGE_RATIO")
if (isinstance(HEDGE_RATIO, bool) or not isinstance(HEDGE_RATIO, (int, float))
        or not HEDGE_RATIO > 0 or HEDGE_RATIO != HEDGE_RATIO or HEDGE_RATIO == float("inf")):
    raise RuntimeError(f"HEDGE_RATIO must be a number > 0 (MT5 units per venue unit) "
                       f"— got {HEDGE_RATIO!r}")
HEDGE_RATIO = float(HEDGE_RATIO)
# ... and the guard that k matches the prices (atjte.engines.common.ratio)
HEDGE_RATIO_TOLERANCE = _cfg("HEDGE_RATIO_TOLERANCE")
FX_CONVERSION_SYMBOL = (str(_cfg("FX_CONVERSION_SYMBOL") or "").strip() or None)
FX_POLL_S = 60.0          # how often the H1 open is looked at (it moves hourly)
if HEDGE_RATIO_TOLERANCE is not None and (
        isinstance(HEDGE_RATIO_TOLERANCE, bool)
        or not isinstance(HEDGE_RATIO_TOLERANCE, (int, float))
        or not 0 < HEDGE_RATIO_TOLERANCE < float("inf")):
    raise RuntimeError(f"HEDGE_RATIO_TOLERANCE must be None (off) or a fraction > 0 "
                       f"(0.10 = ±10%) — got {HEDGE_RATIO_TOLERANCE!r}")
# the operator's acknowledgement of a mismatched k: it covers THIS k only
HEDGE_RATIO_OVERRIDE = _cfg("HEDGE_RATIO_OVERRIDE")
RATIO_OVERRIDDEN = (isinstance(HEDGE_RATIO_OVERRIDE, (int, float))
                    and not isinstance(HEDGE_RATIO_OVERRIDE, bool)
                    and abs(float(HEDGE_RATIO_OVERRIDE) - HEDGE_RATIO) <= 1e-12 * HEDGE_RATIO)
# k FITTED from the prices (base_settings: HEDGE_RATIO_FIT_SYMBOL); None = off
HEDGE_RATIO_FIT_SYMBOL = (str(_cfg("HEDGE_RATIO_FIT_SYMBOL") or "").strip() or None)
HEDGE_RATIO_FIT_DAYS = float(_cfg("HEDGE_RATIO_FIT_DAYS") or 30)
HEDGE_RATIO_FIT_TIMEFRAME = str(_cfg("HEDGE_RATIO_FIT_TIMEFRAME") or "H1").upper()
HEDGE_RATIO_FIT_UTC = str(_cfg("HEDGE_RATIO_FIT_UTC") or "21:15")
HEDGE_RATIO_FIT_MAX_CHANGE = _cfg("HEDGE_RATIO_FIT_MAX_CHANGE")
HEDGE_RATIO_FIT_MIN_BARS = int(_cfg("HEDGE_RATIO_FIT_MIN_BARS") or 50)
HEDGE_RATIO_FIT_MIN = 21 * 60 + 15      # minute of the UTC day, set below
# outside the trading sessions: close-only (exits rest) instead of quiet —
# True = at any time, a "HH:MM-HH:MM, ..." string = only then, Monday to
# Friday (BLACKOUT_TZ): the hours the HEDGE can still trade
_seo = _cfg("SESSION_EXITS_OUTSIDE")
SESSION_EXITS_OUTSIDE = bool(_seo)
SESSION_EXITS_RANGES = None          # None = whenever outside the sessions
if HEDGE_RATIO_FIT_SYMBOL:
    _m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", HEDGE_RATIO_FIT_UTC)
    if not _m:
        raise RuntimeError(f"HEDGE_RATIO_FIT_UTC must be 'HH:MM' (UTC) — got "
                           f"{HEDGE_RATIO_FIT_UTC!r}")
    HEDGE_RATIO_FIT_MIN = int(_m[1]) * 60 + int(_m[2])
    if not HEDGE_RATIO_FIT_DAYS > 0:
        raise RuntimeError("HEDGE_RATIO_FIT_DAYS must be more than 0")
    del _m
BASE_INVENTORY_UNITS = float(_cfg("BASE_INVENTORY_UNITS") or 0.0)
POSITION_BASE_UNITS = float(_cfg("POSITION_BASE_UNITS") or 0.0)
BASE_INVENTORY_PCT = _cfg("BASE_INVENTORY_PCT")
if BASE_INVENTORY_PCT is not None and (isinstance(BASE_INVENTORY_PCT, bool)
                                       or not isinstance(BASE_INVENTORY_PCT, (int, float))
                                       or not 0 <= BASE_INVENTORY_PCT <= 100):
    raise RuntimeError(f"BASE_INVENTORY_PCT must be None or a % from 0 to 100 - got "
                       f"{BASE_INVENTORY_PCT!r}")
VENUE_LEVERAGE = _cfg("VENUE_LEVERAGE")
MIN_QUOTE_FREE_OPEN = float(_cfg("MIN_QUOTE_FREE_OPEN") or 0.0)
_lease = _cfg("PANEL_LEASE_S")
PANEL_LEASE_S = None if _lease is None else float(_lease)
del _lease
SYMBOL_MT5 = _cfg("SYMBOL_MT5")
TICK_INTERVAL_S = _cfg("TICK_INTERVAL_S")
QUOTE_REFRESH_INTERVAL_S = _cfg("QUOTE_REFRESH_INTERVAL_S")
QUOTE_THROTTLE_S = _cfg("QUOTE_THROTTLE_S")
MT5_TICK_POLL_S = _cfg("MT5_TICK_POLL_S")
REQUOTE_MIN_MOVE = _cfg("REQUOTE_MIN_MOVE")
AMEND_NONBLOCKING = bool(_cfg("AMEND_NONBLOCKING"))
AMEND_MAX_INFLIGHT = max(int(_cfg("AMEND_MAX_INFLIGHT") or 1), 1)
ORDER_OPS_BURST = _cfg("ORDER_OPS_BURST")
ORDER_OPS_PER_S = _cfg("ORDER_OPS_PER_S")
ORDERS_SAFETY_POLL_S = _cfg("ORDERS_SAFETY_POLL_S")
SETTLE_GRACE_S = _cfg("SETTLE_GRACE_S")
VENUE_TICKER_STALE_S = _cfg("VENUE_TICKER_STALE_S")
# EVERY platform connection goes through a GATEWAY (atjte.gateways): the
# crypto leg through VENUE_CLIENT, a gateway connector (atjte.clients.gateway;
# empty = the venue's default one — atjte.venues.gateway_connector), and the
# MT5 hedge through MT5_CLIENT (the MT5 gateway's). This process holds no
# venue key and opens no venue or terminal connection of its own: the gateway
# owns the keys, the sockets, the order transport and the per-bot dead man's
# switch. ORDER_TRANSPORT = 'fix' (or the older FIX_ORDER_ENTRY) picks the
# Kraken FIX gateway's connector for a Kraken venue; the other values are the
# gateway's business (its gateway.json says how it sends orders).
ORDER_TRANSPORT = str(_cfg("ORDER_TRANSPORT") or "").strip().lower()
# the older boolean, read where a project still states it (no engine default)
_WANTS_FIX = ORDER_TRANSPORT == "fix" or any(
    bool(getattr(src, "FIX_ORDER_ENTRY", False)) for src in (_settings, _project))
VENUE_CLIENT = (_aliases.connector_path(str(_cfg("VENUE_CLIENT") or "").strip())
                or _venues.gateway_connector(EXCHANGE_ID, fix=_WANTS_FIX))
VENUE_CLIENT_OPTIONS = dict(_cfg("VENUE_CLIENT_OPTIONS") or {})
#: ORDER_OPS_PER_S = None: by venue (base_settings); the gateway's own budget
#: (IBKR 40 msgs/s, a FIX gateway's ops_per_s) still applies on top
ORDER_OPS_FAST_PER_S, ORDER_OPS_DEFAULT_PER_S = 20.0, 10.0
if ORDER_OPS_PER_S is None:
    ORDER_OPS_PER_S = (ORDER_OPS_FAST_PER_S
                       if EXCHANGE_ID == "ibkr" or "FixClient" in VENUE_CLIENT
                       else ORDER_OPS_DEFAULT_PER_S)
ORDER_OPS_PER_S = float(ORDER_OPS_PER_S)
# the named account (a gateway account), blank = the gateway's "main"
ACCOUNT = str(_cfg("ACCOUNT") or "")
if ACCOUNT and "account" not in VENUE_CLIENT_OPTIONS:
    VENUE_CLIENT_OPTIONS["account"] = ACCOUNT
MT5_CLIENT = (_aliases.connector_path(str(_cfg("MT5_CLIENT") or "").strip())
              or _venues.MT5_GATEWAY_CONNECTOR)
MT5_CLIENT_OPTIONS = dict(_cfg("MT5_CLIENT_OPTIONS") or {})
REDUCE_ONLY_EXITS = bool(_cfg("REDUCE_ONLY_EXITS"))
# maker (post-only, the default) or taker-allowed, per purpose (base_settings)
ALLOW_TAKER_ENTRY = bool(_cfg("ALLOW_TAKER_ENTRY"))
ALLOW_TAKER_EXIT = bool(_cfg("ALLOW_TAKER_EXIT"))
MT5_MAGIC = _cfg("MT5_MAGIC")
#: other magics whose SYMBOL_MT5 positions count as this bot's hedge book
MT5_ADOPT_MAGICS = tuple(int(m) for m in (_cfg("MT5_ADOPT_MAGICS") or ()))
if MT5_MAGIC is not None and int(MT5_MAGIC) in MT5_ADOPT_MAGICS:
    raise RuntimeError(f"MT5_ADOPT_MAGICS lists this bot's own MT5_MAGIC ({MT5_MAGIC})")
MT5_REFUSED_HOLD_S = float(_cfg("MT5_REFUSED_HOLD_S") or 0.0)
MT5_DEVIATION_POINTS = _cfg("MT5_DEVIATION_POINTS")
#: None = an EMPTY MT5 comment; "" = the automatic one (hedge_comment)
MT5_COMMENT = None if _cfg("MT5_COMMENT") is None else str(_cfg("MT5_COMMENT")).strip()
MT5_QUOTE_COMMENT = (None if _cfg("MT5_QUOTE_COMMENT") is None
                     else str(_cfg("MT5_QUOTE_COMMENT")).strip())
#: other magics whose SYMBOL_VENUE tickets count as an MT5 QUOTE leg's position
MT5_QUOTE_ADOPT_MAGICS = tuple(int(m) for m in (_cfg("MT5_QUOTE_ADOPT_MAGICS") or ()))
from ..common.hedge_orders import MT5_COMMENT_MAX as _HO_COMMENT_MAX  # noqa: E402
from ..common.hedge_orders import mt5_comment as _mt5_comment  # noqa: E402

#: the longest MT5 order comment sent (hedge_orders.MT5_COMMENT_MAX: MT5
#: documents 31, a terminal refused 31 on 2026-11-04)
MT5_COMMENT_MAX = _HO_COMMENT_MAX
#: the strategy key as the DEFAULT comment writes it: short, so "hedge
#: <market> <key>" fits MT5_COMMENT_MAX ("hedge XYZ-SP500 fixed_entry_exit"
#: was 32 characters)
COMMENT_KEYS = {"fixed_entry_exit": "fee", "grid_futures": "gridf",
                "grid_futures_spot": "gridfs", "bollinger": "boll",
                "bollinger_ladder": "boll",
                "bollinger_fair_basis": "bollf", "bollinger_smooth": "bsm"}
HEDGE_THRESHOLD_UNITS = _cfg("HEDGE_THRESHOLD_UNITS")
from ..common.hedge_orders import hedge_lots as _hedge_lots  # noqa: E402
from ..common.grid_model import _lvl as _grid_lvl  # noqa: E402
from ..common.hedge_orders import valid_round_fraction as _valid_round_fraction  # noqa: E402

#: the share of an MT5 lot step a hedge's leftover must reach to be sent as a
#: whole step (1.0 = round down, as before; 0.75 = up from three quarters).
#: Above 0.5 only: hedge_orders.valid_round_fraction
HEDGE_ROUND_FRACTION = _valid_round_fraction(_cfg("HEDGE_ROUND_FRACTION"))
# 'event' (a dedicated thread hedges each fill from its size the moment the
# socket delivers it; the parity hedge becomes the safety net) | 'parity'
# (the loop re-reads both legs on every fill, then hedges). See hedger.py.
HEDGE_MODE = str(_cfg("HEDGE_MODE") or "parity").strip().lower()
if HEDGE_MODE not in ("event", "parity"):
    raise RuntimeError(f"HEDGE_MODE = {HEDGE_MODE!r} is not 'event' or 'parity'")
# 'limit' (resting quotes) | 'market' (a market PAIR on both legs at once)
EXECUTION_MODE = str(_cfg("EXECUTION_MODE") or "limit").strip().lower()
if EXECUTION_MODE not in ("limit", "market", "ioc"):
    raise RuntimeError(f"EXECUTION_MODE = {EXECUTION_MODE!r} is not 'limit', 'market' or "
                       f"'ioc'")
#: 'ioc' (2026-11-30): an armed level fires an IOC LIMIT at the level's own
#: price for what the level still needs — it takes every depth of the book at
#: that price or better and cancels the rest — and each fill is hedged at
#: market by the event hedger as it arrives. A firing mode like 'market'
#: (nothing rests; a dry run paper-trades), so MARKET_PAIR covers both
IOC_MODE = EXECUTION_MODE == "ioc"
MARKET_PAIR = EXECUTION_MODE in ("market", "ioc")
#: an IOC order is over once the venue answers; its record is settled (the
#: final filled read, the fills booked, the key freed) this long after
IOC_SETTLE_S = 0.5
#: a market-mode DRY RUN is a PAPER run (:meth:`CrossExchangeEngine._paper_fire`): it sends
#: nothing, so it attaches READ-ONLY to both gateways and keeps the account's
#: own book out of everything it reads and reports - its position and hedge
#: are the paper book's. So it runs BESIDE a live sibling on the same account,
#: symbol and magic (a read-only lease is exempt from the gateways' one-trader
#: rules), and its report never takes that sibling's deals or position
PAPER = MARKET_PAIR and not LIVE_TRADING


def _is_paper() -> bool:
    """:data:`PAPER`, read at the call (tests flip MARKET_PAIR / LIVE_TRADING)."""
    return MARKET_PAIR and not LIVE_TRADING
#: the smallest order the bot sends, base units (base_settings; None = the venue's)
MIN_ORDER_UNITS = _cfg("MIN_ORDER_UNITS")
if MIN_ORDER_UNITS is not None and (isinstance(MIN_ORDER_UNITS, bool)
                                    or not isinstance(MIN_ORDER_UNITS, (int, float))
                                    or MIN_ORDER_UNITS <= 0):
    raise RuntimeError(f"MIN_ORDER_UNITS must be None or a size > 0 - got {MIN_ORDER_UNITS!r}")
#: False = pure market making: the MT5 leg prices, never trades (base_settings)
HEDGE_ENABLED = _cfg("HEDGE_ENABLED")
if not isinstance(HEDGE_ENABLED, bool):
    raise RuntimeError(f"HEDGE_ENABLED must be True or False - got {HEDGE_ENABLED!r}")
if not HEDGE_ENABLED and MARKET_PAIR:
    raise RuntimeError(f"HEDGE_ENABLED = False with EXECUTION_MODE = {EXECUTION_MODE!r}: a "
                       f"market pair IS the hedge - use EXECUTION_MODE = 'limit'")
if MARKET_PAIR and HEDGE_MODE != "event":
    raise RuntimeError("EXECUTION_MODE = 'market' sends the hedge alongside the venue "
                       "order through the event hedger — set HEDGE_MODE = 'event'")
# the prices the basis trigger's samples are made of (base_settings)
BASIS_MODES = ("limit-market", "market-market", "mid-mid")
BASIS_MODE = str(_cfg("BASIS_MODE") or "limit-market").strip().lower()
if BASIS_MODE not in BASIS_MODES:
    raise RuntimeError(f"BASIS_MODE must be one of {', '.join(BASIS_MODES)} — got "
                       f"{BASIS_MODE!r}")
#: after a market pair, the venue's position read can still miss the new
#: ticket; the tracked position stands this long before a read may replace it
PAIR_POSITION_SETTLE_S = 3.0
#: a reserved market order's volume stays counted at least this long when
#: its answer was not a full fill (a reject, a timeout): released only once a
#: broker deal read taken after it could show the deal (_vol_expire)
VOL_RES_SETTLE_S = 60.0
#: a leg's day volume past this multiple of its daily cap HALTS the bot -
#: exits and hedges are never refused by the cap, so this is the bound on
#: what close-only itself can still trade (_vol_hard_stop)
VOL_HARD_STOP_MULT = 2.0
#: today's loss past this multiple of MAX_DAILY_LOSS_USD PAUSES the bot -
#: nothing sent, exits included - until it recovers (_loss_hard_stop)
LOSS_HARD_STOP_MULT = 2.0
#: the broker's deals may run ahead of the bot's own count by this many
#: orders before the gap is an ERROR (and close-only): a deal the bot never
#: booked, e.g. a reject that filled anyway
VOL_MISMATCH_ORDERS = 1.5
#: the venue position is read at least this often, whatever else happens
#: (_refresh_balances): the bot's own figure is never long unsynced
POSITION_SYNC_S = 10.0
#: a LIQUIDATION THRESHOLD reading arms the forced exit only when a balance
#: read at least this much later still breaches it (_derisk_confirmed)
DERISK_CONFIRM_S = 5.0
#: the position-fault guard (:meth:`CrossExchangeEngine._venue_read_contradicts`): a venue
#: position read that disagrees with this bot's own fills since the last read
#: is held back; still disagreeing after this long, it is a FAULT — entries
#: stop, parity hedges freeze, the heartbeat says so — until a read agrees.
#: A read the venue just had not caught up on clears well inside it.
POSITION_FAULT_GRACE_S = 10.0
#: how long after a read was ACCEPTED one of our own fills may still have
#: been inside it. The venue books a fill before its socket tells us: a read
#: served in between already holds it, and _book adding it to the anchor on
#: top moved that anchor TWICE (2026-11-06: XYZ-SP500 read -38 with the
#: anchor at -36.8 after a single 1.2 fill, from a start where both agreed —
#: a 1.2 phantom drift, a frozen hedge and a false UNHEDGED alarm; the same
#: race hit four strategies on four days). Inside this window the anchor is
#: left alone and the next read re-establishes it.
POSITION_READ_SETTLE_S = 2.0
#: a fault clears when a read AGREES - which never happens when the fills
#: are the wrong side of it, and the bot then sits frozen until someone
#: restarts it (2026-11-06: SP500 froze for 48 min on an inferred fill that
#: over-counted by 0.289 units, while the venue read -18.711 unchanged
#: throughout and the real exposure was 0.089, inside one min lot). So a
#: fault whose read has not MOVED for this long is taken the other way: the
#: venue is right, pos_units is resynced to it, entries and parity resume -
#: what a restart does. A read that moves (the EXANTE gateway dropping every
#: position, 2026-11-02) restarts the clock and is never adopted. None keeps
#: the freeze until a read agrees or the bot is restarted.
POSITION_FAULT_ADOPT_S = 180.0
#: a condition that is STILL blocking is said again this often
#: (:meth:`CrossExchangeEngine._log_restate`). Saying it once and then nothing reads as
#: an idle bot; a line per pass floods the log. 0 = say it once.
GATE_RESTATE_S = 300.0
#: the same order key is not fired twice within this long
PAIR_REFIRE_S = 2.0
#: a level whose quote leg the venue REFUSED is not fired again for this
#: long (every refused pair still sends - and then unwinds - its hedge)
PAIR_REFUSED_HOLD_S = 300.0
#: this many refused quote legs in a row stop all ENTRY pairs until a
#: restart (exits still fire)
PAIR_REFUSED_LATCH = 3
PAPER_FILE = STRATEGY_DIR / "paper_state.json"
EOD_CLOSE_AT = _cfg("EOD_CLOSE_AT")
EOD_ROUND_TIMEOUT_S = float(_cfg("EOD_ROUND_TIMEOUT_S") or 10.0)
EOD_RESUME_MAX_H = float(_cfg("EOD_RESUME_MAX_H") or 3.0)
EOD_ROUND_DELAY_S = float(_cfg("EOD_ROUND_DELAY_S") if _cfg("EOD_ROUND_DELAY_S") is not None
                          else 5.0)
EOD_ROLLOVER_AT = _cfg("EOD_ROLLOVER_AT")
#: the last MT5 session reopen, on disk: a bot restarted after the daily
#: break must know it is over (2026-10-15 00:24: a restart re-ran the close
#: on five shorts opened after the 00:01 reopen)
EOD_FILE = STRATEGY_DIR / "eod_state.json"
#: the end-of-day close order's stable key
EOD_KEY = "eod-close"
#: a refused EOD round is retried after this long (not the 5 min of a level)
EOD_REFUSED_HOLD_S = 30.0


def _parse_eod(v) -> Optional[tuple[int, int, Any]]:
    """``EOD_CLOSE_AT`` -> (hour, minute, tz); None when off. 'HH:MM' is UTC,
    'HH:MM Area/City' that zone's clock (daylight saving followed)."""
    if v in (None, ""):
        return None
    from zoneinfo import ZoneInfo
    hhmm, _, zone = str(v).strip().partition(" ")
    try:
        h, m = (int(x) for x in hhmm.split(":"))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
        tz = timezone.utc if zone.strip() in ("", "UTC") else ZoneInfo(zone.strip())
    except Exception as e:
        raise RuntimeError(f"EOD_CLOSE_AT must be 'HH:MM' (UTC) or 'HH:MM Area/City' — got "
                           f"{v!r}") from e
    return h, m, tz


_EOD = _parse_eod(EOD_CLOSE_AT)
_ROLL = _parse_eod(EOD_ROLLOVER_AT) if EOD_ROLLOVER_AT not in (None, "") else None
if _EOD is not None and not MARKET_PAIR:
    raise RuntimeError("EOD_CLOSE_AT closes in market pairs: it needs EXECUTION_MODE = 'market'")


def _eod_rollover(start: float) -> float:
    """The first rollover at or after the close ``start`` (epoch): the
    EOD_ROLLOVER_AT clock time that evening (or the next day when earlier
    on the clock), else the close + 30 min."""
    if _ROLL is None:
        return start + 1800.0
    from datetime import timedelta
    h, m, tz = _ROLL
    local = datetime.fromtimestamp(start, tz)
    t = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if t.timestamp() < start:
        t += timedelta(days=1)
    return t.timestamp()


def _eod_start(now: float) -> Optional[float]:
    """The most recent EOD close time at or before ``now`` (epoch), or None."""
    if _EOD is None:
        return None
    from datetime import timedelta
    h, m, tz = _EOD
    local = datetime.fromtimestamp(now, tz)
    t = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if t > local:
        t -= timedelta(days=1)
    return t.timestamp()
RECONCILE_INTERVAL_S = _cfg("RECONCILE_INTERVAL_S")
RECONCILE_RECHECK_DELAY_S = _cfg("RECONCILE_RECHECK_DELAY_S")
RECONCILE_TOLERANCE_UNITS = _cfg("RECONCILE_TOLERANCE_UNITS")
#: reconciler fixes in a row that HALT the bot (base_settings; 0 = off)
MAX_RECONCILE_FIXES = int(_cfg("MAX_RECONCILE_FIXES") or 0)
#: this many fills' hedges rejected by the broker within the window raise an
#: alarm in the heartbeat (the panel's alerts); the bot keeps trading
HEDGE_REJECT_ALARM = 3
HEDGE_REJECT_WINDOW_S = 3600.0
#: out of parity this long (s) raises the unhedged ALARM (base_settings; 0 = off)
MAX_UNHEDGED_S = float(_cfg("MAX_UNHEDGED_S") or 0.0)
#: how long after an MT5 order_send the terminal is given to list the new
#: ticket before the net is cached and the book compacted as read (not a
#: strategy setting: it is the terminal's IPC, the same on every project)
MT5_SETTLE_WAIT_S = 0.3
MT5_SETTLE_POLL_S = 0.02
MT5_STALE_S = _cfg("MT5_STALE_S")
MT5_QUOTE_MAX_AGE_S = _cfg("MT5_QUOTE_MAX_AGE_S")
if MT5_QUOTE_MAX_AGE_S is not None and (isinstance(MT5_QUOTE_MAX_AGE_S, bool)
                                        or not isinstance(MT5_QUOTE_MAX_AGE_S, (int, float))
                                        or MT5_QUOTE_MAX_AGE_S <= 0):
    raise RuntimeError(f"MT5_QUOTE_MAX_AGE_S must be None or seconds > 0 - got "
                       f"{MT5_QUOTE_MAX_AGE_S!r}")
MT5_HEALTH_INTERVAL_S = float(_cfg("MT5_HEALTH_INTERVAL_S") or 5.0)
MT5_HEALTH_RETRY_S = float(_cfg("MT5_HEALTH_RETRY_S") or 1.0)
MT5_RECONNECT_S = 10.0          # a lost terminal channel is re-opened this often
#: the pre-place check (_place, atjte.engines.common.hedge_capacity): an order
#: goes out on an MT5 health verdict at most this old, and the lots the
#: account's OTHER magics hold on SYMBOL_MT5 are re-read this often (an entry
#: waits while that read is older than 3x this)
PREPLACE_HEALTH_MAX_AGE_S = 1.0
MT5_VOLUME_READ_S = 5.0
BASIS_TRIGGER = _cfg("BASIS_TRIGGER")
BASIS_WINDOW_S = _cfg("BASIS_WINDOW_S")
BASIS_RELEASE = _cfg("BASIS_RELEASE")
BASIS_RELEASE_STEP_RATIO = _cfg("BASIS_RELEASE_STEP_RATIO")
MAX_QUOTE_AGE_S = _cfg("MAX_QUOTE_AGE_S")
if MAX_QUOTE_AGE_S is not None and (isinstance(MAX_QUOTE_AGE_S, bool)
                                    or not isinstance(MAX_QUOTE_AGE_S, (int, float))
                                    or MAX_QUOTE_AGE_S <= 0):
    raise RuntimeError(f"MAX_QUOTE_AGE_S must be None or seconds > 0 - got {MAX_QUOTE_AGE_S!r}")
if BASIS_RELEASE_STEP_RATIO is not None and (
        isinstance(BASIS_RELEASE_STEP_RATIO, bool)
        or not isinstance(BASIS_RELEASE_STEP_RATIO, (int, float))
        or BASIS_RELEASE_STEP_RATIO < 0):
    raise RuntimeError(f"BASIS_RELEASE_STEP_RATIO must be None or a number >= 0 (a "
                       f"fraction of GRID_STEP) - got {BASIS_RELEASE_STEP_RATIO!r}")
BASIS_TRIGGER_MODE = str(_cfg("BASIS_TRIGGER_MODE") or "avg").strip().lower()
BASIS_TRIGGER_LIVE = bool(_cfg("BASIS_TRIGGER_LIVE"))
if BASIS_TRIGGER_MODE not in ("avg", "min/max", "mid+live"):
    raise RuntimeError(f"BASIS_TRIGGER_MODE must be 'avg', 'min/max' or 'mid+live' - got "
                       f"{BASIS_TRIGGER_MODE!r}")
BASIS_MID_WINDOW_S = _cfg("BASIS_MID_WINDOW_S")
if (isinstance(BASIS_MID_WINDOW_S, bool) or not isinstance(BASIS_MID_WINDOW_S, (int, float))
        or BASIS_MID_WINDOW_S <= 0):
    raise RuntimeError(f"BASIS_MID_WINDOW_S must be seconds > 0 - got {BASIS_MID_WINDOW_S!r}")
#: the mid-mid window restarts after a sampling gap longer than this (a
#: sleep, a reopen): its average must not span the market before the gap
BASIS_MID_GAP_S = 10.0
OPTIMIZE_LIMIT_OFFSET = _cfg("OPTIMIZE_LIMIT_OFFSET")
OPTIMIZE_LIMIT_TAKER = bool(_cfg("OPTIMIZE_LIMIT_TAKER"))
MIN_TOB_SPREAD = _cfg("MIN_TOB_SPREAD")
QUOTE_AT_TOB_ONLY = bool(_cfg("QUOTE_AT_TOB_ONLY"))
MIN_ORDER_INTERVAL_S = _cfg("MIN_ORDER_INTERVAL_S")
if MIN_ORDER_INTERVAL_S is not None and (isinstance(MIN_ORDER_INTERVAL_S, bool)
                                         or not isinstance(MIN_ORDER_INTERVAL_S, (int, float))
                                         or MIN_ORDER_INTERVAL_S < 0):
    raise RuntimeError(f"MIN_ORDER_INTERVAL_S must be None or seconds >= 0 - got "
                       f"{MIN_ORDER_INTERVAL_S!r}")
PRICE_REFERENCE = str(_cfg("PRICE_REFERENCE") or "mt5").strip().lower()
REF_SYMBOL = str(_cfg("REF_SYMBOL") or "").strip()
REF_OFFSET_WINDOW_S = float(_cfg("REF_OFFSET_WINDOW_S") or 300.0)
REF_OFFSET_MIN_S = float(_cfg("REF_OFFSET_MIN_S") or 60.0)
REF_STALE_S = float(_cfg("REF_STALE_S") or 30.0)
#: PRICE_REFERENCE 'databento' (2026-12-01): the Databento gateway's port and
#: whether its quote is inverted (CME's 6E, USD per EUR, for a EUR-per-USD
#: pair such as OKX's USDC/EUR)
REF_GATEWAY_PORT = int(_cfg("REF_GATEWAY_PORT") or 5670)
REF_INVERSE = bool(_cfg("REF_INVERSE") or False)
if PRICE_REFERENCE not in ("mt5", "ibkr", "databento"):
    raise RuntimeError(f"PRICE_REFERENCE must be 'mt5', 'ibkr' or 'databento' - got "
                       f"{PRICE_REFERENCE!r}")
if MIN_TOB_SPREAD is not None and (isinstance(MIN_TOB_SPREAD, bool)
                                   or not isinstance(MIN_TOB_SPREAD, (int, float))
                                   or MIN_TOB_SPREAD < 0):
    raise RuntimeError(f"MIN_TOB_SPREAD must be None or a price distance >= 0 — got "
                       f"{MIN_TOB_SPREAD!r}")
BALANCE_REFRESH_S = _cfg("BALANCE_REFRESH_S")
REPORT_SNAPSHOT_S = float(_cfg("REPORT_SNAPSHOT_S"))
REPORT_DEALS_S = float(_cfg("REPORT_DEALS_S"))
#: how far back the report's 1 m bars are filled from the gateways' history
#: at startup — the control panel's chart window
REPORT_HISTORY_S = 24 * 3600.0
#: candles per venue request, and the requests one history read may make
#: beyond the window's own full pages (an EMPTY page — a closed market, a
#: weekend — is skipped, not the end, so a window takes a few more): a 24 h
#: window up to 2 + 8, a 7-day one (bollinger_smooth's BACKFILL_MIN) 14 + 8
HISTORY_PAGE = 720
HISTORY_PAGES = 8
#: a leg whose history came back EMPTY is asked again this long after, up
#: to HISTORY_RETRIES times: an MT5 terminal answers copy_rates_range with
#: nothing while it is still downloading the symbol's M1 history
HISTORY_RETRY_S = 120.0
HISTORY_RETRIES = 3
#: how long the history read (on a thread of its own) waits for each gateway
#: reply: a Databento-priced leg's candles took 18–25 s on 2026-11-09, past
#: the 10 s an order waits
HISTORY_READ_TIMEOUT_S = 120.0
#: the history read runs on its own thread so the housekeeping pass never
#: blocks on it (False: inline, for the tests)
HISTORY_IN_THREAD = True


class _HistoryRead:
    """One read of the report's history (:meth:`CrossExchangeEngine.history_closes`),
    every gateway request in it allowed :data:`HISTORY_READ_TIMEOUT_S`;
    ``done`` set when it has a ``result`` or an ``error``."""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[BaseException] = None

    def run(self) -> None:
        from atjte.gateways.fix.client import request_timeout
        try:
            with request_timeout(HISTORY_READ_TIMEOUT_S):
                self.result = self.fn()
        except Exception as e:                              # noqa: BLE001
            self.error = e
        finally:
            self.done.set()

    def start(self, threaded: bool = True) -> None:
        if threaded:
            threading.Thread(target=self.run, name="report-history", daemon=True).start()
        else:
            self.run()
#: the broker server's usual UTC offset, when no advancing tick can tell it
DEFAULT_SRV_OFFSET_S = 3 * 3600.0
#: how far a live tick's stamp may sit from a half-hour offset and still set it
SRV_OFFSET_TOL_S = 120.0
#: how often a venue's funding PAYMENT history is read (a venue that pays
#: funding as cash with no accrual on the position: Hyperliquid, hourly), the
#: overlap each read re-covers, and how far back the first read of a run goes
FUNDING_POLL_S = 300.0
FUNDING_OVERLAP_S = 3 * 3600.0
FUNDING_FIRST_LOOKBACK_S = 36 * 3600.0
MIN_MARGIN_LEVEL_MT5 = _cfg("MIN_MARGIN_LEVEL_MT5")
MIN_MT5_FREE_MARGIN_OPEN = _cfg("MIN_MT5_FREE_MARGIN_OPEN")
MIN_VENUE_AVAILABLE_MARGIN_USD = _cfg("MIN_VENUE_AVAILABLE_MARGIN_USD")
PLACE_MARGIN_SAFETY = float(_cfg("PLACE_MARGIN_SAFETY"))
SPOT_FUNDS_SAFETY = float(_cfg("SPOT_FUNDS_SAFETY"))
MARGIN_REJECT_PAUSE_S = float(_cfg("MARGIN_REJECT_PAUSE_S") or 0.0)
#: how long a fill's report record waits for a fee that follows the fill
#: (IBKR's commission report, CrossExchangeEngine._defer_until_fee) before it is written
#: without one
FEE_WAIT_S = 10.0
CLOSE_ONLY = _cfg("CLOSE_ONLY")
CLOSE_ONLY_ON_VENUE_FEE = bool(_cfg("CLOSE_ONLY_ON_VENUE_FEE") or False)
RISK_DAY_UTC = bool(_cfg("RISK_DAY_UTC"))


# LEGACY strategy-wide unit: "bps" makes every price-gap setting written as a
# plain number basis points (UNITS_LEGACY); a value carries its own unit now
SPREAD_UNIT = str(_cfg("SPREAD_UNIT") or "abs").strip().lower()
BPS_REANCHOR_WAIT_S = float(_cfg("BPS_REANCHOR_WAIT_H") or 6.0) * 3600.0
BPS_REANCHOR_DRIFT_PCT = _cfg("BPS_REANCHOR_DRIFT_PCT")


def _bps_value(name):
    try:
        return _cfg(name)
    except RuntimeError:
        return None


#: the bps values as written (before any conversion), for every re-anchor
BPS_ORIG = {n: _bps_value(n) for n in BPS_NAMES if UNITS.get(n) == _units.BPS}
#: any price-gap setting in bps: quotes wait for the first anchor
BPS_ON = bool(BPS_ORIG)


def _bps_modules():
    """Every loaded module that reads the price-gap settings as constants:
    this engine, the strategy settings and the strategy types."""
    out = [sys.modules[__name__], _settings]
    for name, mod in list(sys.modules.items()):
        if mod is not None and name.startswith("atjte.strategy_types"):
            out.append(mod)
    out += [m for m in list(sys.modules.values())
            if m is not None and getattr(m, "__file__", None)
            and str(getattr(m, "__file__", "")).startswith(str(STRATEGY_DIR))
            and m not in out]
    return out


def bps_to_points(bps: float, ref: float) -> float:
    """``bps`` basis points of ``ref`` in price points (10 significant
    decimals: a tick-exact grid comes from the strategy's own rounding)."""
    return round(float(bps) * float(ref) / 10_000.0, 10)


def apply_bps(ref: float) -> dict:
    """Convert every BPS_ORIG setting to points at ``ref`` and set it where it
    is read (:func:`_bps_modules`); the grid's derived take-profit follows.
    Returns ``{name: points}``."""
    out = {}
    for name, v in BPS_ORIG.items():
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        out[name] = bps_to_points(v, ref)
    for mod in _bps_modules():
        for name, pts in out.items():
            if hasattr(mod, name):
                setattr(mod, name, pts)
        if hasattr(mod, "TAKE_PROFIT_EFFECTIVE") and hasattr(mod, "GRID_STEP"):
            tp = getattr(mod, "GRID_TAKE_PROFIT", None)
            mod.TAKE_PROFIT_EFFECTIVE = mod.GRID_STEP if tp is None else tp
    return out


def _risk_zone():
    """The risk day's timezone: the ACP timezone (the workspace's, set on the
    panel's Settings page — :mod:`atjte.clock`), read once at start; with none
    set, UTC under the legacy ``RISK_DAY_UTC``, else the machine's local day
    (``None``)."""
    try:
        name = _clock.zone_name(_ws.current(STRATEGY_DIR))
    except Exception:
        name = ""
    if name:
        return name, _clock.zone(_ws.current(STRATEGY_DIR))
    if RISK_DAY_UTC:
        return "UTC", timezone.utc
    return "", None


RISK_TZ_NAME, RISK_TZ = _risk_zone()
RISK_TZ_LABEL = RISK_TZ_NAME or "machine local"


def _day(ts=None) -> str:
    """``YYYY-MM-DD`` of the risk day *ts* (now by default) falls in."""
    return _clock.day_key(ts, tz=RISK_TZ)
MAX_DAILY_LOSS_USD = _cfg("MAX_DAILY_LOSS_USD")
MAX_DAILY_DRAWDOWN_USD = _cfg("MAX_DAILY_DRAWDOWN_USD")
MAX_DAILY_VOLUME_USD = _cfg("MAX_DAILY_VOLUME_USD")
MAX_DAILY_VENUE_VOLUME_USD = _cfg("MAX_DAILY_VENUE_VOLUME_USD")
MAX_DAILY_MT5_VOLUME_USD = _cfg("MAX_DAILY_MT5_VOLUME_USD")
# the one cap for both exchanges; a per-exchange cap, where set, overrides it
if MAX_DAILY_VENUE_VOLUME_USD is None:
    MAX_DAILY_VENUE_VOLUME_USD = MAX_DAILY_VOLUME_USD
    UNITS["MAX_DAILY_VENUE_VOLUME_USD"] = UNITS.get("MAX_DAILY_VOLUME_USD", "abs")
if MAX_DAILY_MT5_VOLUME_USD is None:
    MAX_DAILY_MT5_VOLUME_USD = MAX_DAILY_VOLUME_USD
    UNITS["MAX_DAILY_MT5_VOLUME_USD"] = UNITS.get("MAX_DAILY_VOLUME_USD", "abs")
DERISK_VENUE_AVAILABLE_MARGIN_USD = _cfg("DERISK_VENUE_AVAILABLE_MARGIN_USD")
DERISK_VENUE_LIQ_DISTANCE_PCT = _cfg("DERISK_VENUE_LIQ_DISTANCE_PCT")
DERISK_MT5_MARGIN_LEVEL = _cfg("DERISK_MT5_MARGIN_LEVEL")
DERISK_MT5_FREE_MARGIN = _cfg("DERISK_MT5_FREE_MARGIN")
# IBKR: the account's excess liquidity floor, now and at the look-ahead
DERISK_VENUE_EXCESS_LIQUIDITY_USD = _cfg("DERISK_VENUE_EXCESS_LIQUIDITY_USD")
# close one order, re-read the margin, stop once it recovers (close-only on)
DERISK_PARTIAL = bool(_cfg("DERISK_PARTIAL"))
# a dated future: close the position this many days before its first
# delivery day (else its expiry) and enter nothing from then on; None = off
CLOSE_BEFORE_DELIVERY_DAYS = _cfg("CLOSE_BEFORE_DELIVERY_DAYS")
# ... or from a fixed date on (UTC); parsed here so a typo stops the start
from ..common.delivery import parse_close_date as _parse_close_date  # noqa: E402
CLOSE_BEFORE_DELIVERY_DATE = _parse_close_date(_cfg("CLOSE_BEFORE_DELIVERY_DATE"))
# the liquidation-threshold exit: "maker-pegged" or "market-chunks"
# (base_settings); "chunks", its name before 2026-10-19, still reads as it
LIQUIDATION_EXIT_MODE = str(_cfg("LIQUIDATION_EXIT_MODE") or "maker-pegged").strip().lower()
if LIQUIDATION_EXIT_MODE == "chunks":
    LIQUIDATION_EXIT_MODE = "market-chunks"
if LIQUIDATION_EXIT_MODE not in ("maker-pegged", "market-chunks"):
    raise RuntimeError(f"LIQUIDATION_EXIT_MODE must be 'maker-pegged' or 'market-chunks' - "
                       f"got {LIQUIDATION_EXIT_MODE!r}")
EXIT_CHUNK_INTERVAL_S = float(_cfg("EXIT_CHUNK_INTERVAL_S") or 0.0)
EXIT_MAX_SLIPPAGE_BPS = float(_cfg("EXIT_MAX_SLIPPAGE_BPS") or 0.0)
EXIT_MAX_BOOK_SHARE = _cfg("EXIT_MAX_BOOK_SHARE")
# the liquidation distance: "entry" = % of the entry -> liquidation cushion
# left, "mark" = % of the mark (base_settings)
LIQ_DISTANCE_BASE = "mark" if str(_cfg("LIQ_DISTANCE_BASE") or "entry").strip().lower()     == "mark" else "entry"
# LEGACY strategy-wide unit: "pct" makes every limit written as a plain
# number a percentage (UNITS_LEGACY); a value carries its own unit now
RISK_UNIT = str(_cfg("RISK_UNIT") or "abs").strip().lower()
#: any limit in % (its base is taken once per risk day)
RISK_PCT = any(UNITS.get(n) == _units.PCT for n in LIMIT_BASE)


def limit_pct(name: str) -> bool:
    """Whether the limit ``name`` is written as a percentage."""
    return UNITS.get(name) == _units.PCT


def pct_limit(value, base, name: Optional[str] = None) -> Optional[float]:
    """A limit as the gates compare it: ``value`` as written when it is an
    amount, or ``value`` % of ``base`` when the setting ``name`` is written
    in % (``'2%'``). None / non-positive = off; a % limit whose base is
    unknown is off for now (a failed read already holds entries through
    the margin gate)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if not (limit_pct(name) if name else RISK_PCT):
        return v
    if base is None:
        return None
    return v / 100.0 * float(base)
SESSION_REOPEN_BLACKOUT_MIN = _cfg("SESSION_REOPEN_BLACKOUT_MIN")
BLACKOUT_TZ = _cfg("BLACKOUT_TZ")
BLACKOUT_BEFORE_MIN = _cfg("BLACKOUT_BEFORE_MIN")
BLACKOUT_AFTER_MIN = _cfg("BLACKOUT_AFTER_MIN")
DAILY_BREAKS = _cfg("DAILY_BREAKS")
MACRO_EVENTS = _cfg("MACRO_EVENTS")
HOLIDAYS = _cfg("HOLIDAYS")
# Parsed HERE, at import: a mis-typed schedule or an unknown timezone must
# stop the bot at startup, not turn into a window that never fires.
# No BLACKOUT_TZ of its own = the ACP timezone (read once, at start), and
# with none set the machine's local time (zone None: naive local datetimes,
# DST followed by the OS)
if not (isinstance(BLACKOUT_TZ, str) and BLACKOUT_TZ.strip()):
    try:
        BLACKOUT_TZ = _clock.zone_name(_ws.current(STRATEGY_DIR)) or None
    except Exception:
        BLACKOUT_TZ = None
BLACKOUT_ZONE = _blackout.parse_tz(BLACKOUT_TZ) if BLACKOUT_TZ else None
if not BLACKOUT_TZ:
    BLACKOUT_TZ = "machine local"
DAILY_SPECS = _blackout.parse_daily(DAILY_BREAKS, BLACKOUT_BEFORE_MIN,
                                    BLACKOUT_AFTER_MIN)
EVENT_SPECS = _blackout.parse_events(MACRO_EVENTS, BLACKOUT_BEFORE_MIN,
                                     BLACKOUT_AFTER_MIN, BLACKOUT_ZONE)
REOPEN_BLACKOUT_S = max(0.0, float(SESSION_REOPEN_BLACKOUT_MIN or 0.0)) * 60.0
# the trading sessions (Mon..Sun) and the market holidays, same zone
SESSIONS = _blackout.parse_sessions([_cfg(n) for n in _blackout.SESSION_NAMES])
if isinstance(_seo, str) and _seo.strip():
    SESSION_EXITS_RANGES = _blackout.parse_ranges(_seo, "SESSION_EXITS_OUTSIDE")
del _seo
HOLIDAY_SPECS = _blackout.parse_holidays(HOLIDAYS, BLACKOUT_ZONE)
# the shared events calendar, for this strategy's markets (read once, at start)
BREAK_MARKETS = (_events.split_markets(_cfg("BREAK_MARKETS"))
                 if _cfg("BREAK_MARKETS") else _events.default_markets(SYMBOL_MT5))
BREAK_ASSET_CLASS = (str(_cfg("BREAK_ASSET_CLASS")) if _cfg("BREAK_ASSET_CLASS")
                     else _events.default_asset_class(SYMBOL_MT5))
try:
    CALENDAR = _events.events_for(BREAK_MARKETS, _ws.current(STRATEGY_DIR),
                                  default_tz=_clock.zone_name(_ws.current(STRATEGY_DIR))
                                  or "UTC", asset_class=BREAK_ASSET_CLASS)
except Exception:
    CALENDAR = []
HOLIDAY_SPECS = sorted(HOLIDAY_SPECS + [_blackout.HolidaySpec(e.start, e.end, e.label)
                                        for e in CALENDAR], key=lambda h: h.start)
# the major market opens, when they are breaks (each in its exchange's clock)
_OPEN_MIN = _cfg("MARKET_OPEN_BREAK_MIN")
OPEN_SPECS = (_blackout.market_open_specs(_OPEN_MIN, _OPEN_MIN)
              if bool(_cfg("MARKET_OPEN_BREAKS")) else [])
MAX_CONSECUTIVE_ERRORS = _cfg("MAX_CONSECUTIVE_ERRORS")
ERROR_BACKOFF_S = _cfg("ERROR_BACKOFF_S")
POSITION_RECONCILE_INTERVAL_S = _cfg("POSITION_RECONCILE_INTERVAL_S")
POSITION_RECHECK_S = _cfg("POSITION_RECHECK_S")
POSITION_RECONCILE_TOLERANCE_UNITS = _cfg("POSITION_RECONCILE_TOLERANCE_UNITS")
BUY_MAX_SPREAD = _cfg("BUY_MAX_SPREAD")
SELL_MIN_SPREAD = _cfg("SELL_MIN_SPREAD")
FUNDING_RATE_MAX_ABS = _cfg("FUNDING_RATE_MAX_ABS")
ORACLE_BASIS_FILTER = _cfg("ORACLE_BASIS_FILTER")
ORACLE_BASIS_MAX = _cfg("ORACLE_BASIS_MAX")
LEVERAGE = _cfg("LEVERAGE")
MARGIN_MODE = str(_cfg("MARGIN_MODE") or "isolated").lower()
DYNAMIC_ALLOCATION = bool(_cfg("DYNAMIC_ALLOCATION"))
ALLOCATION_PCT = _cfg("ALLOCATION_PCT")
ACCOUNT_ALLOCATION_PCT = _cfg("ACCOUNT_ALLOCATION_PCT")


def _dyn_alloc_on() -> bool:
    """The dynamic caps are in force: switched on AND an allocation % set
    (the switch keeps a % on file without it applying)."""
    return bool(DYNAMIC_ALLOCATION) and ALLOCATION_PCT is not None


#: the fixed caps names, both spellings
FIXED_CAP_NAMES = ("MAX_POSITION_UNITS", "MAX_SHORT_UNITS", "MAX_POSITION_OZ", "MAX_SHORT_OZ")


def _type_name() -> str:
    try:
        from atjte.runtime import strategy_type_of
        return strategy_type_of(STRATEGY_DIR)
    except Exception:
        return STRATEGY_DIR.name


# With dynamic allocation in force the dynamic caps REPLACE the fixed ones
# (the panel greys the fixed ones out): they are cleared on the strategy's
# settings module HERE, before its type reads them — every type imports this
# engine first. Bollinger is the exception: its ladder is sized off the fixed
# caps (fractions of them), so there they stay, the dynamic cap on top.
# (an imported type, ``custom:<name>``, is never the library's Bollinger,
# whatever its name says)
FIXED_CAPS_KEPT = "bollinger" in _type_name() and not _type_name().startswith("custom:")
FIXED_CAPS_DROPPED = _dyn_alloc_on() and not FIXED_CAPS_KEPT
if FIXED_CAPS_DROPPED:
    for _cap in FIXED_CAP_NAMES:
        if hasattr(_settings, _cap):
            setattr(_settings, _cap, None)
ALLOCATION_REFRESH_S = float(_cfg("ALLOCATION_REFRESH_S") or 60.0)
DYN_CAP_RETRY_S = 1.0               # no dynamic cap yet: retry this often
#: how often the MT5 symbol's swap terms are re-read (brokers revise them)
SWAP_REFRESH_S = 900.0

POS_EPS = 1e-6                      # units below which an amount counts as zero
RISK_FLAT_KEY = "risk-flatten"      # the de-risk exit order's stable key (see
                                    # _flatten_orders): priced at the touch,
                                    # never through the level optimiser
PLACE_MARGIN_MAX_AGE_S = 10.0       # pre-place check: the slow tick refetches margin
                                    # older than this (never the place path itself)
DEFAULT_IM_RATE = 0.02              # fallback first-tier initial margin (venue-read at startup)
HEARTBEAT_FRESH_S = 15.0            # a bot_state.json younger than this (and not
                                    # alive=False) = a live bot; supervisors use
                                    # the same window
STATE_FILE = STRATEGY_DIR / "bot_state.json"          # heartbeat, rewritten every tick
POSITION_FILE = STRATEGY_DIR / "position_state.json"  # tracked position + orders
#: the price reference's offset samples (2026-12-01): a restart within
#: REF_OFFSET_WINDOW_S reloads them instead of measuring the offset again
REF_OFFSETS_FILE = STRATEGY_DIR / "ref_offsets.json"
#: 1-min equity snapshots (2026-12-01): report/<this>, one row a minute —
#: both accounts' value in USD and their total; kept EQUITY_KEEP_DAYS
EQUITY_1M_FILE = "equity_1m.jsonl"


def _equity_accounts_key(venue_opts: Optional[dict] = None,
                         mt5_opts: Optional[dict] = None) -> str:
    """Which accounts an equity row was read from (2026-12-01): the venue
    and MT5 gateway endpoints (host:port, plus the venue account). The
    panel restarts the equity window when this changes, so switching a
    hedge gateway to another account no longer reads as a loss."""
    v = VENUE_CLIENT_OPTIONS if venue_opts is None else venue_opts
    m = MT5_CLIENT_OPTIONS if mt5_opts is None else mt5_opts

    def ep(o: dict) -> str:
        host, port = o.get("gateway_host"), o.get("gateway_port")
        return f"{host}:{port}" if port is not None else "direct"
    acct = str(v.get("account") or "").strip()
    return f"venue={ep(v)}{'/' + acct if acct else ''};mt5={ep(m)}"
EQUITY_KEEP_DAYS = 30
#: the day's base inventory (BASE_INVENTORY_PCT), held for the risk day
INVENTORY_FILE = STRATEGY_DIR / "inventory_state.json"
#: how often the samples are written (s)
REF_OFFSETS_SAVE_S = 5.0
FILL_MARKS_FILE = STRATEGY_DIR / "fill_marks.csv"      # every perp fill + the MT5 tick at that moment
FILL_MARK_LATE_S = 1.0              # ... and the tick this long after it
# a fill booked with no venue trade behind it (REST cumulative, a cancel's
# final state) is reported only if the venue's own trade has not arrived on
# the ws stream within this long — the trade usually lands a moment later,
# and reporting both counted the part twice (PAXG_PERP, 2026-10-19)
INFERRED_FILL_WAIT_S = 30.0
# 1 s spread sampling (the ENGINE, so every strategy gets the series): the
# live spread is sampled once a second in the fast pass and persisted to the
# strategy folder's spread_1s.json (atomic rewrite every ~10 s; reloaded at
# startup). The dashboard draws the bot's exact spread series from it and
# the Bollinger strategy computes its bands from the same samples.
SAMPLE_INTERVAL_S = 1.0
#: a 1 s sample carries the bid / ask basis only when the last one is this
#: fresh (the basis is pushed on every pass with both books; a stale pair
#: is left out rather than drawn as now)
BASIS_SAMPLE_FRESH_S = 5.0
# how often the 1 s samples are written for the dashboard (base_settings;
# every second by default -- the chart is only as live as this file)
SAMPLES_PERSIST_S = float(_cfg("SAMPLES_PERSIST_S") or 1.0)
# the spread SAMPLE filter (base_settings): what the recorded series keep out
SPREAD_SAMPLE_LEG_FRESH_S = float(_cfg("SPREAD_SAMPLE_LEG_FRESH_S") or 0.0)
SPREAD_SAMPLE_REOPEN_S = float(_cfg("SPREAD_SAMPLE_REOPEN_S") or 0.0)
SPREAD_SPIKE_MAX = float(_cfg("SPREAD_SPIKE_MAX") or 0.0)
SPREAD_SPIKE_WINDOW = max(int(_cfg("SPREAD_SPIKE_WINDOW") or 60), 3)
SPREAD_SPIKE_CONFIRM_S = float(_cfg("SPREAD_SPIKE_CONFIRM_S") or 30.0)
SPREAD_FILTER_ON = bool(SPREAD_SAMPLE_LEG_FRESH_S or SPREAD_SAMPLE_REOPEN_S or SPREAD_SPIKE_MAX)
SAMPLES_FILE = STRATEGY_DIR / "spread_1s.json"
RATIO_FIT_FILE = STRATEGY_DIR / "ratio_fit.json"     # the last FITTED k (HEDGE_RATIO_FIT_SYMBOL)
# every MT5 tick this bot SAW (when the gateway's push reached it), for the
# panel's tick analysis of the fills: [receive time, bid, ask, server ms],
# the last MT5_TICKS_KEEP_S, written every MT5_TICKS_PERSIST_S
MT5_TICKS_FILE = STRATEGY_DIR / "mt5_ticks.json"
MT5_TICKS_KEEP_S = 70 * 60.0
MT5_TICKS_PERSIST_S = 5.0
# purpose / level = the filled order's entry|exit role and the spread level it
# was working (its last requote); vs_level = spread − level (blank when unknown)
FILL_MARKS_HEADER = ["ts_utc", "source", "trade_id", "order_id", "key", "side",
                     "amount_units", "venue_price", "mt5_symbol", "mt5_bid", "mt5_ask",
                     "mt5_quote_age_s", "hyp_side", "hyp_price", "spread", "live",
                     "purpose", "level", "vs_level",
                     "mt5_bid_late", "mt5_ask_late", "hyp_price_late", "spread_late",
                     "late_delay_s"]
# The legacy spellings, readable on this module too (the check report, the
# control panel and older tests read SYMBOL_KRAKEN / MAX_DAILY_KRAKEN_VOLUME_USD
# …): plain aliases of the canonical globals above. Read-only conveniences —
# the engine's code reads the canonical names, so patch THOSE in tests.
for _legacy, _canon in _aliases.LEGACY_TO_CANONICAL.items():
    if _canon in globals() and _legacy not in globals():
        globals()[_legacy] = globals()[_canon]
del _legacy, _canon

# graceful-stop convention (same as sample_project): when this file appears
# the bot breaks its loop and runs the normal teardown (orders cancelled).
# A supervisor writes it; a stale one is removed at startup.
STOP_FILE = Path(os.environ.get("ATJ_STOP_FILE") or (STRATEGY_DIR / "stop.signal"))


class _StartupStopped(Exception):
    """A stop (signal file or lapsed panel lease) while startup waited —
    the run ends cleanly, with the usual teardown."""

#: a LIVE close-only switch: while this file exists the bot opens nothing new
#: (exits, hedging and the reconciler go on); its first line is the reason.
#: Deleting it lifts the gate. The health monitor writes it instead of
#: stopping a bot — a stopped bot also stops repairing its own hedge.
CLOSE_ONLY_FILE = STRATEGY_DIR / "close_only.signal"
#: once a close-only lock knows its side, orders already on their way may
#: still fill for this long; the exposure it guards is taken as their peak
LOCK_SETTLE_S = 5.0
# the control panel's heartbeat — set ONLY when the panel started this bot
# (supervisor), so a bot started from a terminal never watches it
PANEL_HEARTBEAT_FILE = (Path(os.environ["ATJ_PANEL_HEARTBEAT"])
                        if os.environ.get("ATJ_PANEL_HEARTBEAT") else None)
PANEL_LEASE_POLL_S = 1.0


def _load_class(path: str, setting: str):
    """``package.module.ClassName`` -> the class; a clear error otherwise."""
    path = _aliases.connector_path(path)
    module, _, name = path.rpartition(".")
    if not module:
        raise RuntimeError(f"{setting} = {path!r} is not a dotted path "
                           f"(package.module.ClassName)")
    import importlib
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise RuntimeError(f"{setting} = {path!r} could not be imported ({e}). The "
                           f"gateway connectors are "
                           f"atjte.clients.gateway.<Name>") from e


def _mt5_gateway_class():
    """The MT5 connector class — refused unless it reaches the terminal
    through the MT5 gateway (every platform connection goes through one)."""
    cls = _load_class(MT5_CLIENT, "MT5_CLIENT")
    if not getattr(cls, "via_gateway", False):
        raise RuntimeError(
            f"MT5_CLIENT = {MT5_CLIENT!r} does not go through a gateway — every "
            f"platform connection does. Use {_venues.MT5_GATEWAY_CONNECTOR!r} "
            f"(atjte-gateway --new NAME --venue mt5)")
    return cls


def _position_magic(p) -> Optional[int]:
    raw = getattr(p, "raw", None)
    m = raw.get("magic") if isinstance(raw, dict) else None
    try:
        return None if m is None else int(m)
    except (TypeError, ValueError):
        return None


def _book_position(p) -> bool:
    """An MT5 position of this bot's hedge book: its own MT5_MAGIC, or one
    of MT5_ADOPT_MAGICS (an inherited book the operator handed it)."""
    m = _position_magic(p)
    return m is not None and (m == int(MT5_MAGIC or 0) or m in MT5_ADOPT_MAGICS)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def _log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # the console / captured log file is in the machine's ANSI codepage
        # (cp1252 here) and cannot hold every character a venue error
        # message or a settings label may carry. Logging must never be able
        # to kill the bot: degrade the character, keep the line.
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


def _reload_mt5_ticks() -> list:
    """The ticks a previous run kept (MT5_TICKS_FILE) still inside
    MT5_TICKS_KEEP_S, so a restart does not blank the last hour; [] when
    there is no readable file."""
    try:
        data = json.loads(MT5_TICKS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cutoff = time.time() - MT5_TICKS_KEEP_S
    out = []
    for row in data.get("ticks") or []:
        try:
            if float(row[0]) >= cutoff:
                out.append((float(row[0]), float(row[1]), float(row[2]),
                            row[3] if len(row) > 3 else None))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _median(values) -> float:
    vals = sorted(values)
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _atomic_write(path: Path, obj: dict, indent: Optional[int] = 2) -> None:
    """The state files, through the library's one atomic writer.

    It used to do its own ``os.replace`` with no retry, which on Windows
    fails outright while any other process has the destination open — and the
    control panel reads every one of these files on every refresh. The bot
    then counted that as a loop error and stopped after three
    (``PermissionError: [WinError 5] ... bot_state.tmp -> bot_state.json``).
    ``indent=None`` writes compact JSON for the large, frequent files.
    """
    _reporting.atomic_write_json(path, obj, indent=indent)


def _no_order_id(order_id) -> bool:
    """A venue answer that names no order: CCXT's Hyperliquid
    ``create_order_ws`` answers an empty order when the reply holds no
    status, and older connectors carried it on as the string ``"None"``.
    Nothing can cancel or read such an id; a cancel by it raised
    ``decimal.ConversionSyntax`` on every pass, for good (2026-10-22)."""
    return order_id is None or str(order_id).strip() in ("", "None")


def _still_resting(o) -> bool:
    """The venue still has this order on the book with size left on it.
    ``UNKNOWN`` counts as resting: an order whose state we cannot read must
    not be assumed gone — that assumption is what leaves it loose."""
    status = getattr(o, "status", None)
    if status in (OrderStatus.CANCELED, OrderStatus.REJECTED,
                  OrderStatus.EXPIRED, OrderStatus.FILLED):
        return False
    remaining = getattr(o, "remaining", None)
    if remaining is None:
        return True
    return float(remaining) > 0.0


def _price_nd(*prices) -> int:
    """Decimals that show prices and the spreads between them at the scale
    they trade at: 2 in the thousands (gold, JP225, BTC), 5 near 1 (EURUSD —
    where 2 logged every spread as +0.00). The panel's ``price_decimals`` is
    the same rule."""
    ref = 0.0
    for p in prices:
        try:
            ref = max(ref, abs(float(p)))
        except (TypeError, ValueError):
            continue
    if ref >= 1000:
        return 2
    if ref >= 100:
        return 3
    if ref >= 10:
        return 4
    return 5 if ref > 0 else 2


# the hedge gates vs the broker's min lot: a WARNING at start (pure, shared
# with the panel's Save check)
from ..common.hedge_gate import HEDGE_GATE_MAX_LOTS, hedge_gate_verdict  # noqa: E402,F401
from ..common.hedge_orders import (IB_PERMANENT_CODES, PERMANENT_RETCODES, HedgeTooLarge,  # noqa: E402
                                   confirmed_reject, permanent_retcode, send_split)
from ..common.hedge_capacity import Mt5Book, mt5_limit_breach, venue_amount_breach  # noqa: E402


def _classify_order_error(exc: Exception) -> str:
    """Classify a venue order-op failure: ``'gone'`` |
    ``'post_only'`` | ``'other'``.

    Text-based on purpose: ccxt raises the venue's edit/send *status* inside
    the message (``the venue: editOrder failed due to
    orderForEditNotFound``), and several statuses share one ccxt class.

    - ``gone``: the order id no longer exists (filled or already cancelled:
      ``orderForEditNotFound``, ``notFound``, ``filled``, ``OrderNotFound``)
      — no amend/cancel against it can ever succeed, so retrying it is the
      storm.
    - ``post_only``: an amend that would cross was rejected
      (``postWouldExecute``); the order still rests untouched at its old
      price — retry is correct.
    - ``other``: anything else (nonce, rate limit, margin, transient) —
      stay conservative and retry.

    Kraken FIX (captured, not guessed): a post-only that would cross comes
    back as a BusinessMessageReject whose text is
    ``EGeneral:Other:POST_WOULD_EXECUTE`` (derivatives, production,
    2026-09-22), reaching here through the gateway client with the venue's
    wording intact. Punctuation is dropped before the post-only match so
    ``POST_WOULD_EXECUTE`` and ``postWouldExecute`` are one phrase. The
    ``gone`` phrases stay strict: ``gone`` DROPS the record, and a dropped
    record that is still resting is how one stale quote becomes two."""
    msg = str(exc).lower()
    if (type(exc).__name__ == "OrderNotFound"
            or "orderforeditnotfound" in msg or "notfound" in msg
            or "order not found" in msg or "unknown order" in msg
            or "due to filled" in msg or "invalid order id" in msg
            # Hyperliquid, captured 2026-09-25 (amend / cancel of a gone oid)
            or "cannot modify canceled or filled order" in msg
            or "order was never placed, already canceled, or filled" in msg
            # OKX sCode 51503 on an amend / cancel, captured 2026-11-30 (ccxt
            # raises it as a bare ExchangeError: 362 amends of dead orders
            # were retried as 'other' in one gold session)
            or '"scode":"51503"' in msg.replace(" ", "")
            or "your order has already been filled or canceled" in msg):
        return "gone"
    flat = re.sub(r"[^a-z0-9]", "", msg)
    if ("postwouldexecute" in flat or "postonly" in flat
            or "immediatelyfillable" in flat):
        return "post_only"
    return "other"


@dataclass
class OrderRec:
    """One resting perp order the bot is tracking.

    Fill accounting feeds from two sources — websocket fills pushes
    (``ws_cum``, deduped by fill id) and REST cumulative ``filled``
    (``rest_cum``) — and books ``max`` of the two against ``booked``, so a
    fill is applied exactly once no matter which source reports it first."""
    key: str                 # grid_model key, e.g. "boll-entry"
    side: str                # 'buy' | 'sell'
    purpose: str             # 'entry' | 'exit'
    level_index: int
    level: float             # spread level (USD)
    order_id: str
    price: float
    amount: float
    booked: float = 0.0      # units already applied to pos_units
    ws_cum: float = 0.0
    rest_cum: float = 0.0
    ws_trade_ids: set = field(default_factory=set)
    placed_t: float = 0.0
    last_fill_t: float = 0.0
    taker: bool = False      # placed WITHOUT post-only (ALLOW_TAKER_*)
    ioc: bool = False        # an IOC (EXECUTION_MODE 'ioc'): settled IOC_SETTLE_S after
    grid_level: Optional[float] = None   # the strategy's own level while the
                                         # quote is priced off the basis avg
    prior_ids: set = field(default_factory=set)   # ids an AMEND replaced: a fill
                                         # on one of them is still this order's
    inferred: float = 0.0    # booked with no venue trade yet, not yet reported
    inferred_t: float = 0.0  # ... when the last of it was booked
    inferred_src: str = ""   # ... and by what (poll, a settle reason)
    #: a REST ``filled`` that no venue trade stood behind, checked against the
    #: account's trades (:meth:`CrossExchangeEngine._rest_filled_units`): the figure checked,
    #: what the trades confirmed of it, and when — so a resting order the
    #: venue resized is not re-checked on every poll
    trades_checked_f: float = -1.0
    trades_checked_units: float = 0.0
    trades_checked_t: float = 0.0
    #: AMEND_NONBLOCKING: the amends sent and not answered yet, oldest first
    #: (``{"seq", "price", "level", "grid_level", "order_id", ...}``); ``price``
    #: above stays the venue-CONFIRMED price until one is answered OK
    amends: list = field(default_factory=list)
    amend_seq: int = 0       # the last amend sent
    amend_ok_seq: int = 0    # the newest amend the venue confirmed

    @property
    def quoted_price(self) -> float:
        """Where the order is going: the newest amend in flight, else the
        confirmed price — what a re-price is judged against."""
        return self.amends[-1]["price"] if self.amends else self.price

    @property
    def remaining(self) -> float:
        return max(self.amount - self.booked, 0.0)

    @property
    def unfilled(self) -> float:
        """What a REPLACEMENT for this order must rest: the original size
        less everything the venue has reported filled, booked or not.

        :attr:`remaining` keys off ``booked`` alone, which is what the
        position has taken; this one also counts a fill that has ARRIVED and
        is not applied yet (``ws_cum`` / ``rest_cum`` run ahead of ``booked``
        between the push and :meth:`CrossExchangeEngine._book`). An amend lands in exactly
        that window, so sizing a replacement off ``remaining`` would re-rest
        the fill that is still in flight."""
        return max(self.amount - max(self.booked, self.ws_cum, self.rest_cum), 0.0)


def _basis_pair(v_bid: float, v_ask: float, r_bid: float,
                r_ask: float) -> tuple[float, float]:
    """``(buy basis, sell basis)`` under BASIS_MODE from the venue's top of
    book and the reference's (already k x the hedge price): what the
    trigger judges a buy and a sell against."""
    if BASIS_MODE == "market-market":
        return v_ask - r_bid, v_bid - r_ask
    if BASIS_MODE == "mid-mid":
        m = (v_bid + v_ask) / 2.0 - (r_bid + r_ask) / 2.0
        return m, m
    return v_bid - r_bid, v_ask - r_ask


class CrossExchangeEngine:
    # defaults for the halt state (set again in __init__)
    hedge_halt: Optional[str] = None
    reconcile_fix_streak = 0
    #: the last fill's hedge the broker REJECTED and nothing has made good yet
    #: ({"side", "lots", "error"}): the reconciler's repair of it is not a fix
    #: toward MAX_RECONCILE_FIXES. Replaced whole, never changed in place (the
    #: hedger's thread writes it, the loop reads it)
    _hedge_reject: Optional[dict] = None
    #: what the reconciler's last fix filled: (side, lots)
    _fix_sent: Optional[tuple] = None
    #: the rejected hedges of the last HEDGE_REJECT_WINDOW_S: ((epoch s, text), …)
    _hedge_rejects: tuple = ()
    unhedged_since: Optional[float] = None
    unhedged_drift: Optional[float] = None
    unhedged_alarm: Optional[str] = None
    _recheck_defer_until: Optional[float] = None

    # ``hedge_ok`` is set True again from a dozen places (a booked hedge, a
    # clean parity read); a latched HALT must outlast all of them, so the
    # attribute reads False while ``hedge_halt`` is set - and while the
    # reconciler could not read both legs from their gateways
    # (``parity_unread``), which only the reconciler's own read clears
    @property
    def hedge_ok(self) -> bool:
        return (bool(self.__dict__.get("_hedge_ok", True))
                and not self.__dict__.get("hedge_halt")
                and not self.__dict__.get("parity_unread"))

    @hedge_ok.setter
    def hedge_ok(self, value: bool) -> None:
        self.__dict__["_hedge_ok"] = bool(value)

    """The shared engine. A strategy subclasses this in its own folder under
    ``strategies/`` and supplies the quoting logic through the hooks below;
    everything else — feed, fills, hedging, reconcile, margin gates,
    persistence, teardown — is inherited unchanged."""

    # PRICE_REFERENCE 'ibkr' state, defaulted here too so a bot built without
    # __init__ (tests, tools) reads "no reference" rather than failing
    ref_client = None
    ref_feed = None
    ref_src_bid: Optional[float] = None
    ref_src_ask: Optional[float] = None
    ref_src_mid: Optional[float] = None
    ref_offset: Optional[float] = None
    _ref_sample_t = 0.0
    _ref_seen = 0
    #: when the last fill was booked (MIN_ORDER_INTERVAL_S); 0 = none yet
    _last_fill_t = 0.0
    #: when a venue position read was last ACCEPTED as the anchor
    _read_ok_t = 0.0
    #: the venue's latest position read, ACCEPTED OR HELD BACK, and when
    _venue_read_units: Optional[float] = None
    _venue_read_t = 0.0
    #: a fill landed so soon after an accepted read that the read may
    #: already have held it: the anchor is not to be trusted until the next
    #: read re-establishes it (:data:`POSITION_READ_SETTLE_S`)
    _anchor_uncertain = False
    #: EXECUTION_MODE 'market': when the last pair fired, per key and overall
    _last_fire_t = 0.0
    #: the end-of-day close: the round awaiting its check ({"t", "expected"}),
    #: the rounds done and whether a failed check stopped it (per close day)
    _eod_pending: Optional[dict] = None
    _eod_rounds = 0
    _eod_failed: Optional[str] = None
    _eod_day: Optional[float] = None
    #: refused quote legs in a row, and the latch they trip (no more pairs)
    _pair_refusals = 0
    _pair_latched: Optional[str] = None
    #: dry run in 'market' mode: the paper position and its two ledgers
    paper_pos_units = 0.0
    paper_realized_usd = 0.0
    paper_pairs = 0
    #: the window's extremes (BASIS_TRIGGER_MODE 'min/max'): the highest bid
    #: basis and the lowest ask basis; None until the window has coverage
    basis_max_bid: Optional[float] = None
    basis_min_ask: Optional[float] = None
    #: the BASIS_MID_WINDOW_S mid-mid basis average (BASIS_TRIGGER_MODE 'mid+live')
    basis_mid_avg: Optional[float] = None
    #: the position-fault guard (_venue_read_contradicts): units this bot's
    #: fills moved the venue position since the last ACCEPTED read; when a
    #: contradicting read was first seen; the fault, once it outlasted
    #: POSITION_FAULT_GRACE_S ({"read", "expected", "since"}) — None = clear
    _fills_since_read = 0.0
    _pos_suspect_since: Optional[float] = None
    pos_fault: Optional[dict] = None

    # ── strategy hooks (each strategy overrides) ─────────────────────────────
    STRATEGY_KEY = "bot"          # short id: the heartbeat's ``strategy`` field
                                  # and the MT5 hedge-order comment's default
    STRATEGY_LABEL = "MM bot"     # human label for the startup banner

    @property
    def hedge_comment(self) -> str:
        """What the hedge writes in the MT5 order's comment field:
        ``MT5_COMMENT`` where the strategy sets one, nothing at all where it
        sets None, else ``hedge <market>
        <key>`` (the key shortened by COMMENT_KEYS) — the venue symbol's base (``XYZ-EUR``, ``XAUT``) and the
        strategy type, so the terminal tells two projects' hedges apart:
        before, every grid wrote ``hedge grid`` (2026-09-28: xyz:EUR, xyz:JPY
        and xyz:JP225 on one terminal). Cut to MT5_COMMENT_MAX, printable
        ASCII only: a terminal refused 31 characters (2026-11-04), and the
        MT5 client resends a refused comment without one.
        The magic, not this, is how the bot knows its own book."""
        market = str(SYMBOL_VENUE or "").split("/", 1)[0].strip()
        key = COMMENT_KEYS.get(self.STRATEGY_KEY, self.STRATEGY_KEY)
        default = f"hedge {market} {key}" if market else f"hedge {key}"
        if MT5_COMMENT is None:
            return ""
        return _mt5_comment(MT5_COMMENT or default)

    @property
    def quote_comment(self) -> str:
        """What an MT5 QUOTE leg's market orders carry in the comment field:
        ``MT5_QUOTE_COMMENT``, else ``VENUE_CLIENT_OPTIONS['comment']``, else
        ``quote <market> <key>`` — so the terminal tells the quote leg's
        tickets from the hedge's on one account. None = no comment at all
        (over the client option too). Truncated as the hedge's."""
        market = str(SYMBOL_VENUE or "").split("/", 1)[0].strip()
        key = COMMENT_KEYS.get(self.STRATEGY_KEY, self.STRATEGY_KEY)
        default = f"quote {market} {key}" if market else f"quote {key}"
        if MT5_QUOTE_COMMENT is None:
            return ""
        given = MT5_QUOTE_COMMENT or str(VENUE_CLIENT_OPTIONS.get("comment") or "").strip()
        return _mt5_comment(given or default)
    # 1 s spread history the engine keeps and persists (s). A strategy that
    # computes on the samples (the Bollinger bands) overrides this to cover
    # its own window + grace.
    SAMPLES_KEEP_S = 3 * 3600.0
    # how far back the report's 1 m bars are filled at startup (s): the
    # panel's 24 h chart; a strategy whose chart overlay needs a longer window
    # (a daily band) overrides it, within the reporter's bar retention
    REPORT_HISTORY_S = REPORT_HISTORY_S

    def _clip_units(self) -> float:
        """Nominal order size in units (Bollinger clip, ...): sizes the
        amend-vs-replace tolerance and the min-lot sanity check."""
        raise NotImplementedError

    def _target_orders(self) -> list[DesiredOrder]:
        """The raw desired-order set for the current market/position — the
        ONLY thing a strategy must decide. The close-only / spread / funding /
        one-per-side filters in :meth:`_desired_orders` are shared."""
        raise NotImplementedError

    def _extra_state(self) -> dict:
        """Extra keys merged into the bot_state heartbeat (strategy block)."""
        return {}

    def __init__(self) -> None:
        if BASIS_RELEASE_STEP_RATIO is not None and self.grid_step() is None:
            raise RuntimeError(f"BASIS_RELEASE_STEP_RATIO is a fraction of GRID_STEP: "
                               f"a {self.STRATEGY_LABEL} has no grid step - set it to "
                               f"None and use BASIS_RELEASE")
        # an MT5 quote leg's order comment (MT5VenueClient's ``comment``);
        # no other connector takes one
        quote_opts = ({"comment": self.quote_comment,
                       "adopt_magics": list(MT5_QUOTE_ADOPT_MAGICS)}
                      if EXCHANGE_ID == "mt5" else {})
        self.venue = Venue(EXCHANGE_ID, SYMBOL_VENUE, client_path=VENUE_CLIENT,
                           client_options={**VENUE_CLIENT_OPTIONS, **quote_opts,
                                           "client_name": f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}",
                                           "symbol": SYMBOL_VENUE, "log": _log,
                                           **({"readonly": True} if _is_paper() else {})},
                           base_inventory=BASE_INVENTORY_UNITS,
                           default_type=DEFAULT_TYPE,
                           position_base=POSITION_BASE_UNITS, leverage=VENUE_LEVERAGE)
        # the MT5 hedge: the MT5 gateway's connector — this process attaches
        # to no terminal of its own
        self.mt5 = _mt5_gateway_class()(
            magic=MT5_MAGIC, client_name=f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}",
            log=_log, **{**MT5_CLIENT_OPTIONS, **({"readonly": True} if _is_paper() else {})})
        self.fill_q: "queue.Queue[Trade]" = queue.Queue()
        # event-loop wake-up: a ws fill or a perp BBO push sets the flag from
        # the feed thread and the loop turns at once instead of at its next
        # poll slot (see _loop_once)
        self._wake = threading.Event()
        self._bbo_seen = 0            # feed ticker pushes consumed so far
        self._last_pass_t = 0.0       # last quote pass
        self._pass_pending = False    # a pass deferred by QUOTE_THROTTLE_S ...
        self._pass_due_t = 0.0        # ... and when it is due
        #: the venue feed (prices + own fills): the gateway connector's, made
        #: once the connector is attached (``make_feed``)
        self.feed = None

        self.pos_units = 0.0                   # tracked net position (+ long): the
                                               # bot's own fills, bookkeeping only
        self.venue_pos_units: Optional[float] = None   # the venue's position (signed;
                                               # on spot: base balance − base inventory):
                                               # re-read on every refresh / hedge,
                                               # advanced instantly by booked fills;
                                               # drives quoting AND hedging. None
                                               # until the first read (keyless dry run)
        self.venue_entry_px: Optional[float] = None
        self.venue_upnl: Optional[float] = None
        self.venue_ufunding: Optional[float] = None
        self.venue_liq_px: Optional[float] = None
        self.orders: dict[str, OrderRec] = {}  # key -> resting order
        self.intents: dict[str, dict] = {}     # dry-run: what would rest
        self._retired: dict[str, float] = {}   # recently settled order_id -> t
        # ... and its record: a ws trade that lands after the settle keeps
        # the order's key and purpose in the report
        self._retired_recs: dict[str, OrderRec] = {}
        # order_id -> rec with an inferred booking whose venue trade has not
        # arrived yet (reported after INFERRED_FILL_WAIT_S if it never does)
        self._inferred_wait: dict[str, OrderRec] = {}
        # order_id -> (rec, reason): cancelled by a requote, final-state read
        # still owed (_drain_settling, on the slow tick); ws fills book here
        self._settling: dict[str, tuple[OrderRec, str]] = {}

        # MT5 market metadata, filled in at startup (the crypto side's live
        # on self.venue — see the delegating properties below)
        self.fx_rate = 1.0                     # MT5 ccy per venue ccy (FX_CONVERSION_SYMBOL)
        self._fx_orient = 1
        self._fx_t = 0.0
        self._broker_contract = 100.0          # the broker's MT5 units per lot
        self.contract_size = 100.0             # VENUE units one MT5 lot hedges:
                                               # the broker's contract / HEDGE_RATIO
                                               # (mt5_contract_size = the broker's)
        self.volume_min = 0.01
        self.volume_step = 0.01
        self.volume_max = 0.0                  # one MT5 order's cap (0 = none read)
        #: the symbol's most per direction, every magic, positions + orders
        #: (MT5's volume_limit; 0 = none) — the pre-place check's MT5 side
        self.volume_limit = 0.0
        self.mt5_netting = False               # the hedge account nets positions
        self.mt5_foreign: Optional[Mt5Book] = None   # other magics' lots, None = unread
        self._mt5_foreign_t = 0.0
        self._mt5_foreign_err: Optional[str] = None
        #: the last hedge MT5 refused for the request itself (see _hedge)
        self.hedge_refusal: Optional[dict] = None

        # per-tick market snapshot
        self.venue_ticker = None
        self.venue_source = "ws"
        # perp extras from the ticker feed
        self.mark_px: Optional[float] = None
        self.index_px: Optional[float] = None
        self.oracle_px: Optional[float] = None           # the venue's oracle price
        # (t, oracle basis) samples over BASIS_WINDOW_S (the oracle filter)
        self._oracle_samples: "deque[tuple[float, float]]" = deque()
        # the dynamic cap (ALLOCATION_PCT): base units per side, None = not yet
        self.dyn_cap_units: Optional[float] = None
        self._dyn_cap_t = 0.0
        self.dyn_cap_detail: dict = {}
        self.funding_rate: Optional[float] = None        # relative, per funding period
        self.funding_rate_pred: Optional[float] = None
        self.next_funding_ms: Optional[int] = None
        # websocket gate (see _ws_gate): False = asleep, quotes down
        self.ws_ok = False
        self.ws_sleep_reason: Optional[str] = "starting"
        self.xau_mid: Optional[float] = None
        self.xau_bid: Optional[float] = None
        self.xau_ask: Optional[float] = None   # (the MT5 quote as quoted;
                                               # ref_* = in venue terms)
        # PRICE_REFERENCE = 'ibkr': the IBKR reference quote, its offset to
        # the MT5 mid (rolling median) and the read-only lease that serves it
        self.ref_client = None
        self.ref_feed = None
        self.ref_src_bid: Optional[float] = None
        self.ref_src_ask: Optional[float] = None
        self.ref_src_mid: Optional[float] = None
        self.ref_offset: Optional[float] = None
        self._ref_offsets: deque = deque()
        self._ref_sample_t = 0.0
        self._ref_seen = 0
        self.spread_now: Optional[float] = None
        # the HEDGE_RATIO guard: what the prices imply, and why quotes are
        # down while the live prices disagree with k (None = they agree)
        self.ratio_implied: Optional[float] = None
        self.ratio_reason: Optional[str] = None     # the quote gate
        self.ratio_mismatch: Optional[str] = None   # what disagrees, gated or not
        self.session_open = False
        # 1 s spread samples (ts, spread), oldest first — sampled in the fast
        # pass, persisted to SAMPLES_FILE, reloaded at startup
        self._samples: deque[tuple[float, float]] = deque(
            maxlen=int(self.SAMPLES_KEEP_S / SAMPLE_INTERVAL_S) + 300)
        # ... and the bid / ask basis at the same moments (ts, bid, ask): the
        # chart draws them instead of the mid; a separate series so every
        # reader of the (ts, spread) pairs above stays as it is
        self._basis_1s: deque[tuple[float, float, float]] = deque(
            maxlen=int(self.SAMPLES_KEEP_S / SAMPLE_INTERVAL_S) + 300)
        self._basis_now: Optional[tuple[float, float, float]] = None   # (ts, bid, ask)
        self._sample_t = 0.0           # last 1 s sample time
        self._samples_persist_t = 0.0  # last spread_1s.json write
        # the spread SAMPLE filter (SPREAD_SAMPLE_* / SPREAD_SPIKE_*): why the
        # live spread is not recorded right now (None = recorded), and the
        # current run of left-out samples for the log
        self._spike = SpikeFilter(SPREAD_SPIKE_MAX, SPREAD_SPIKE_WINDOW, SPREAD_SPIKE_CONFIRM_S)
        self.sample_reject: Optional[str] = None
        self._reject_run: Optional[list] = None     # [reason, first t, count]
        self.samples_dropped = 0
        # basis trigger (BASIS_TRIGGER): rolling window of side-aware basis
        # samples (ts, perp_bid − ref_bid, perp_ask − ref_ask), one per fast
        # pass, time-evicted; the averages gate order submission and
        # _basis_armed keeps per-order hysteresis state across passes
        self._basis_samples: deque[tuple[float, float, float]] = deque()
        # (t, mid-mid basis) over BASIS_MID_WINDOW_S, with its running sum
        # (BASIS_TRIGGER_MODE 'mid+live'; the heartbeat publishes the average)
        self._mid_samples: deque[tuple[float, float]] = deque()
        self._mid_sum = 0.0
        self.basis_mid_avg: Optional[float] = None
        # the window is also fed by the basis filler thread while the loop is
        # stuck in a blocking venue call (_basis_fill_once): one lock for both
        self._basis_lock = threading.Lock()
        self._basis_loop_t = 0.0       # the loop's last basis sample
        self._basis_filler_stop = threading.Event()
        self._basis_armed: dict[str, bool] = {}
        self.basis_avg_bid: Optional[float] = None
        self.basis_avg_ask: Optional[float] = None
        self.mt5_net_units = 0.0
        self.hedge_ok = True
        self._hedge_dirty = False
        self._close_by_unsupported = False  # latched when the broker refuses
        # the event hedger (HEDGE_MODE = 'event'): built at startup once the
        # broker's lot specs are known; its executed orders come back here
        # to be booked on THIS thread, where the ledgers live
        self.hedger = None
        self._hedge_results: "queue.Queue[tuple]" = queue.Queue()

        # MT5 quote-change watchdog (tick timestamps are broker-TZ, so
        # staleness is "how long since the quote last changed").
        # ``_mt5_change_t`` is None until a LIVE tick: the first read after
        # a start is the terminal's last tick, of any age — Friday's close
        # on a Saturday — so it is only the baseline (``_mt5_first_t``, when
        # it was read) and the session opens on the first tick AFTER it.
        # (2026-12-05: a bot restarted on a Saturday took Friday's close for
        # a live quote for MT5_STALE_S, filled an exit against it, and the
        # hedge was refused "Market closed".)
        self._mt5_sig: Optional[tuple] = None
        self._mt5_ticks: deque = deque(_reload_mt5_ticks())   # MT5_TICKS_FILE's rows
        self._mt5_ticks_persist_t = 0.0
        self._mt5_change_t: Optional[float] = None
        self._mt5_first_t: Optional[float] = None
        # trading blackouts (atjte.engines.common.blackout): the scheduled window in
        # force, the next one (heartbeat), and the session-reopen guard —
        # ``_session_was_open`` is None until the first pass so a fresh start
        # is not mistaken for a reopen
        self.blackout = None
        self.blackout_next = None
        self._session_was_open: Optional[bool] = None
        self._session_reopen_t: Optional[float] = None
        self._pending_marks: list[dict] = []   # fill marks awaiting their +1 s MT5 tick

        # margin / soft gates. ``close_only_reasons`` is what gates entries
        # and what every reader (dashboard, control panel) shows: it is the
        # margin reasons plus the daily-limit reasons, composed by
        # _update_gate_reasons so neither refresh can drop the other's.
        self.close_only_reasons: list[str] = []
        self._margin_reasons: list[str] = []
        self._bal_t = 0.0
        #: the spot account valued in USD (spot only) — see
        #: Venue.value_balances; None until the first balance read
        self._spot_value: Optional[dict] = None
        self._venue_margin_t = 0.0    # when the margin-account margin was last read
        self._margin_want = False     # an entry found it stale: the slow tick re-reads
        self._margin_read_error: Optional[str] = None   # last such re-read failed
        self._bal_dirty = True
        #: no new entries before this time: the venue rejected one for
        #: insufficient margin (MARGIN_REJECT_PAUSE_S)
        self._entry_pause_until = 0.0
        #: trade id -> (report record, write-by): fills waiting for their fee
        self._fee_waits: dict[str, tuple[dict, float]] = {}
        self.venue_available_margin: Optional[float] = None
        self.venue_margin_equity: Optional[float] = None
        self.venue_portfolio_value: Optional[float] = None
        self.venue_initial_margin: Optional[float] = None
        self.venue_initial_margin_orders: Optional[float] = None
        self.venue_maintenance_margin: Optional[float] = None
        self.venue_unrealized_funding: Optional[float] = None
        self.venue_total_unrealized: Optional[float] = None
        self.venue_pnl: Optional[float] = None
        self.mt5_margin_level: Optional[float] = None
        self.mt5_free_margin: Optional[float] = None

        # ── risk controls (atjte.engines.common.risk) ────────────────────────────────
        # The day's own book (realized per leg, settled funding, traded
        # notional per venue, the sticky limit latches) + one average-cost
        # ledger per leg in USD/unit, all persisted with the position state and
        # re-seeded from the venues at startup. The daily limits gate
        # entries; the margin de-risk latch flattens the position.
        self.day = DayBook()
        self.venue_ledger = Ledger()
        self.mt5_ledger = Ledger()
        self.risk_reasons: list[str] = []       # the daily limits' close-only reasons
        self.risk_pnl_usd: Optional[float] = None      # the gated figure: realized + open move
        self.risk_unrealized_usd: Optional[float] = None
        self.risk_open_change_usd: Optional[float] = None   # last priced open move today
        self.derisk_active = False              # armed = flatten; sticky until restart
        self.derisk_reasons: list[str] = []
        # the forced exit's direction and size, fixed when it arms, what it
        # has traded since, and why it stopped short (_derisk_allowance)
        self.derisk_side: Optional[str] = None
        self.derisk_total_units = 0.0
        self.derisk_done_units = 0.0
        self.derisk_stopped: Optional[str] = None
        # DERISK_PARTIAL: when the forced exit last filled, and the reasons
        # of an exit that stopped because the margin recovered (close-only
        # until restart while set)
        self._derisk_fill_t = 0.0
        self.derisk_released: Optional[list] = None
        self._derisk_seen: Optional[tuple] = None   # (balance read t, reasons): unconfirmed
        self.derisk_since: Optional[str] = None
        self.liq_distance_pct: Optional[float] = None
        self._funding_next_ms: Optional[int] = None   # last seen funding period
        self._ufunding_last: Optional[float] = None   # ... and its accrual

        # reconcile state machine
        self._next_check_at = time.time() + RECONCILE_INTERVAL_S
        self._recheck_at: Optional[float] = None
        #: how long a due re-check may still wait for the event hedger to go quiet
        self._recheck_defer_until: Optional[float] = None
        self.reconcile_last: Optional[str] = None
        # the MT5 book right after a hedge (see _arm_mt5_settle)
        self._mt5_settle_until = 0.0
        self._mt5_settle_prev = 0.0

        self._poll_t = 0.0
        self._tick_t = 0.0
        self._started_utc = datetime.now(timezone.utc)

        # tracked-position reconcile (pos_units vs the venue position — see
        # _reconcile_position). ``position_diverged`` gates NEW entries while
        # the tracked position is known wrong; the fields feed the heartbeat
        # so the divergence is visible, not silent.
        self.position_diverged = False
        self.pos_target_units: Optional[float] = None
        self.pos_divergence_units: Optional[float] = None
        self.position_reconcile_last: Optional[str] = None
        self._pos_reconcile_at = time.time()

        # per-tick phase isolation (see _phase / tick): a venue read that
        # raises records here and the rest of the tick still runs
        self.phase_errors: dict[str, str] = {}

        # lifecycle guards (see teardown): a bot whose startup never got past
        # position recovery must NOT touch the state files on the way out.
        self._pos_state_loaded = False   # position_state.json existed & parsed
        self._teardown_ready = False     # startup recovered state; teardown may act
        self._shutdown = False           # final heartbeat carries alive=False

        # token bucket pacing order API calls (amend/place/cancel)
        self._ops_tokens = float(ORDER_OPS_BURST)
        self._ops_refill_t = time.time()
        self.counters = {"fill_events": 0, "fills_booked_units": 0.0, "hedges": 0,
                         "fills_untracked": 0,
                         "close_bys": 0,
                         "quotes_placed": 0, "quotes_amended": 0,
                         "quotes_cancelled": 0,
                         "reconcile_checks": 0, "reconcile_fixes": 0,
                         "pos_resyncs": 0}
        #: reconciler fixes since the last clean parity read (MAX_RECONCILE_FIXES)
        self.reconcile_fix_streak = 0
        #: why the bot HALTED its hedging (quotes down until a restart), else None
        self.hedge_halt: Optional[str] = None
        #: since when parity reads have shown a drift (epoch s), the last
        #: drift, and the ALARM once that has lasted MAX_UNHEDGED_S
        self.unhedged_since: Optional[float] = None
        self.unhedged_drift: Optional[float] = None
        self.unhedged_alarm: Optional[str] = None
        self.last_error: Optional[str] = None
        # reporting (atjte.reporting): created in startup once the state
        # files may be touched; the broker clock offset is inferred from
        # the first live MT5 tick (deal / ticket timestamps are server time)
        self.reporter: Optional[_reporting.Reporter] = None
        self._srv_offset_s: Optional[float] = None
        self._history_backfilled = False
        self._funding_poll_t = 0.0
        self._funding_since: Optional[float] = None
        self._report_deals_t = 0.0
        self._report_deals_dirty = True
        self._last_msgs: dict[str, str] = {}
        #: when each standing condition was last restated (:meth:`_log_restate`)
        self._restated_t: dict[str, float] = {}

    # ── logging helper: only log when the message for `key` changes ─────────
    def _log_once(self, key: str, msg: str) -> None:
        if self._last_msgs.get(key) != msg:
            self._last_msgs[key] = msg
            _log(msg)

    def _order_event(self, ev: str, **fields) -> None:
        """One row of the order log (``report/orders.jsonl``, the control
        panel's Order log): every place, amend, cancel, fill and hedge with
        its outcome and how long it took, the time to the millisecond. A
        dry run's rows say so. Never raises — safe from any thread."""
        rep = getattr(self, "reporter", None)
        if rep is None:
            return
        try:
            rep.record_order({"ev": ev, "live": bool(LIVE_TRADING), **fields})
        except Exception:                                   # noqa: BLE001
            pass

    def _order_event_once(self, _dedupe: str, _ev: str, **fields) -> None:
        """:meth:`_order_event` for a refusal that repeats every pass (a
        pause, a post-only cross): one row each time its text changes, like
        :meth:`_log_once` — never a row per pass."""
        seen = self.__dict__.setdefault("_order_event_last", {})
        sig = (fields.get("result"), fields.get("msg"))
        if seen.get(_dedupe) == sig:
            return
        seen[_dedupe] = sig
        self._order_event(_ev, **fields)

    def _order_event_clear(self, _dedupe: str) -> None:
        self.__dict__.setdefault("_order_event_last", {}).pop(_dedupe, None)

    @staticmethod
    def _ms_since(t0: float) -> float:
        return round((time.perf_counter() - t0) * 1000.0, 1)

    def _log_restate(self, key: str, msg: str, every_s: float = None) -> None:
        """Say a STANDING condition: once when it starts, then again every
        ``every_s`` for as long as it holds, carrying the figures as they
        are then.

        The condition is the KEY, never the wording: the figures move with
        every tick, and re-saying it whenever they do is the flood this is
        meant to avoid (2026-11-02). Saying it once and then nothing is the
        other end, and reads as an idle bot (2026-11-06: PAXG said "skipped
        until it fits" and was silent for the next hour, starved of margin
        the whole time). ``every_s`` 0 keeps the old say-it-once."""
        every_s = GATE_RESTATE_S if every_s is None else every_s
        now = time.time()
        # per instance on first use: a bot built for a test holds only the
        # attributes the method under test needs
        seen = self.__dict__.setdefault("_restated_t", {})
        if key not in self._last_msgs:
            self._last_msgs[key] = msg
            seen[key] = now
            _log(msg)
        elif every_s and now - seen.get(key, 0.0) >= every_s:
            self._last_msgs[key] = msg
            seen[key] = now
            _log(f"{msg} (still)")

    def _log_cleared(self, key: str, msg: str) -> None:
        """A standing condition has lifted: say so, once, if it was said."""
        if self._last_msgs.pop(key, None) is not None:
            self.__dict__.setdefault("_restated_t", {}).pop(key, None)
            _log(msg)

    # ── crypto-market facts (owned by atjte.engines.arb.venue, read here) ────────────
    # The venue object learns these from the market at connect(); the engine
    # reads them by these short names, which is what every strategy and gate
    # already uses. All sizes are BASE UNITS — Venue converts contracts.
    @property
    def price_tick(self) -> float:
        return self.venue.price_tick

    @property
    def amount_step(self) -> float:
        return self.venue.amount_step

    @property
    def amount_min(self) -> float:
        return self.venue.amount_min

    @property
    def im_rate(self) -> float:
        """Initial-margin rate of the contract; 0 on a spot market, where
        entries are bounded by the free balance instead."""
        return self.venue.im_rate

    @property
    def is_perp(self) -> bool:
        """True on a contract market. Guards every perp-only feature —
        funding, reduce-only exits, liquidation distance, margin figures."""
        return self.venue.is_perp

    # ── startup ──────────────────────────────────────────────────────────────
    def _banner(self) -> None:
        """Startup log line; strategies extend it with their own parameters."""
        _log(f"{SYMBOL_VENUE} ({EXCHANGE_ID}) <-> {SYMBOL_MT5} (MT5) "
             f"{self.STRATEGY_LABEL} [strategies/{STRATEGY_DIR.name}] — "
             f"{'LIVE TRADING' if LIVE_TRADING else 'DRY RUN (signal only, no orders)'}")
        if ENGINE_OVERRIDES:   # names only — values may be local paths
            _log(f"engine settings overridden by strategies/{STRATEGY_DIR.name}/"
                 f"strategy_settings.py: {', '.join(ENGINE_OVERRIDES)}")
        if ALLOW_TAKER_ENTRY or ALLOW_TAKER_EXIT:
            which = " and ".join(p for p, on in (("entries", ALLOW_TAKER_ENTRY),
                                                 ("exits", ALLOW_TAKER_EXIT)) if on)
            _log(f"order mode: {which} may TAKE liquidity — sent as plain limits at "
                 f"their level's price (never past it), no post-only; a taker fill pays "
                 f"the venue's taker fee, which the levels do not include"
                 + ("" if ALLOW_TAKER_ENTRY and ALLOW_TAKER_EXIT else
                    f"; {'exits' if ALLOW_TAKER_ENTRY else 'entries'} stay post-only makers"))
        if MIN_TOB_SPREAD is not None:
            _log(f"min TOB spread: a maker quote rests at least {float(MIN_TOB_SPREAD):g} "
                 f"(price, rounded up to the {float(self.price_tick):g} tick) from the "
                 f"opposite top of book — a sell >= best bid + that, a buy <= best ask − "
                 f"that")
        if OPTIMIZE_LIMIT_OFFSET is not None:
            _log(f"limit optimisation: an order (entry or exit) the {BASIS_WINDOW_S:g} s "
                 f"basis average is already through is priced "
                 f"{float(OPTIMIZE_LIMIT_OFFSET):g} "
                 f"{'bp' if UNITS.get('OPTIMIZE_LIMIT_OFFSET') == 'bps' else 'USD'} inside the average instead "
                 f"of at its level (never past the level)"
                 + ("" if OPTIMIZE_LIMIT_TAKER or not (ALLOW_TAKER_ENTRY or ALLOW_TAKER_EXIT)
                    else " — MAKER orders only: a taker order is priced at its level "
                         "(OPTIMIZE_LIMIT_TAKER = False)"))
        _log(f"{EXCHANGE_ID}: through its gateway ({VENUE_CLIENT.rsplit('.', 1)[-1]}"
             f"{', account ' + str(VENUE_CLIENT_OPTIONS['account']) if VENUE_CLIENT_OPTIONS.get('account') else ''}"
             f") — no venue key and no venue connection in this process")
        _log(f"MT5 hedge book: magic {MT5_MAGIC} on {SYMBOL_MT5}"
             + (" (exits reduce-only)" if REDUCE_ONLY_EXITS and self.is_perp else ""))
        if HEDGE_RATIO != 1.0:
            _log(f"leg ratio: spread = {SYMBOL_VENUE} − {HEDGE_RATIO:g} × {SYMBOL_MT5} "
                 f"(USD per {UNIT_LABEL}); each {UNIT_LABEL} is hedged by "
                 f"{HEDGE_RATIO:g} {SYMBOL_MT5} units (HEDGE_RATIO)")
        if not self.is_perp:
            _log(f"spot market: position = {self.venue.base or 'base'} balance − "
                 f"BASE_INVENTORY_UNITS ({BASE_INVENTORY_UNITS:g} {UNIT_LABEL} held and "
                 f"hedged elsewhere); the short side can only sell that inventory"
                 + ("" if BASE_INVENTORY_UNITS > 0 else
                    " — with it at 0 the bot can only sell what it has bought"))

    def _assert_daily_limits(self) -> None:
        """A LIVE start is refused while the max daily loss or a daily volume
        cap is off (2026-10-19): they are the bot's only bound on a bad day,
        and None was the default. A dry run starts without them."""
        if not LIVE_TRADING:
            return
        missing = daily_limits_missing(MAX_DAILY_LOSS_USD, MAX_DAILY_VENUE_VOLUME_USD,
                                       MAX_DAILY_MT5_VOLUME_USD)
        if missing:
            raise RuntimeError(
                "LIVE start refused: " + "; ".join(missing) + " — set them in the "
                "strategy's settings (Maximum Loss / Maximum Volume settings), or run "
                "with LIVE_TRADING = False")

    def _assert_single_bot(self) -> None:
        """Every strategy under ``strategies/`` trades the same market
        and the same MT5 hedge book (``MT5_MAGIC``) — two live bots
        would fight (each cancels the other's "untracked" orders and
        re-quotes over it). Refuse to start while ANY strategy folder's
        heartbeat — a sibling's or another instance of this one — is fresh,
        unless that heartbeat is the FINAL write of a clean shutdown
        (alive=False) or a READ-ONLY paper run's (``read_only``: it trades
        nothing, so it is no second trader). Runs BEFORE connecting, so a
        refused start never touches a live bot's orders."""
        if not LIVE_TRADING:
            return
        for state_file in sorted(STRATEGIES_ROOT.glob("*/bot_state.json")):
            try:
                age = time.time() - state_file.stat().st_mtime
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if state.get("read_only"):
                continue
            if age < HEARTBEAT_FRESH_S and state.get("alive", True):
                raise RuntimeError(
                    f"strategies/{state_file.parent.name}/{state_file.name} was "
                    f"written {age:.0f}s ago — another bot looks alive on "
                    f"this account; stop it first (or wait "
                    f"{HEARTBEAT_FRESH_S:.0f} s)")

    #: the market kind a strategy TYPE trades (2026-12-01): None = either;
    #: 'spot' = spot pairs only; 'futures' = perpetuals and dated futures
    #: only. Spot trading and futures trading are separate types, and each
    #: refuses the other's market at start (:meth:`_check_market_kind`)
    MARKET_ONLY: Optional[str] = None
    #: the type to use instead, named in the refusal
    MARKET_ALT_TYPE: str = ""

    def _check_market_kind(self) -> None:
        if self.MARKET_ONLY is None:
            return
        spot = not self.is_perp
        if spot != (self.MARKET_ONLY == "spot"):
            raise RuntimeError(
                f"{SYMBOL_VENUE} on {EXCHANGE_ID} is a "
                f"{'spot pair' if spot else 'perpetual / dated future'}, and the "
                f"{self.STRATEGY_LABEL} trades "
                f"{'spot pairs only' if self.MARKET_ONLY == 'spot' else 'perpetuals and dated futures only'}"
                + (f" — use the {self.MARKET_ALT_TYPE} strategy type"
                   if self.MARKET_ALT_TYPE else ""))

    def _venue_ready(self) -> None:
        """Hook: the venue's markets are loaded (``self.venue.exchange``
        answers), nothing hedges or quotes yet. A strategy that needs a
        market fact to start (a dated future's expiry) checks it here —
        :meth:`_banner` runs before any connection. An override calls this
        first: it is where sizes in contracts become base units, and where
        the type's market kind is checked (MARKET_ONLY)."""
        self._check_market_kind()
        if SIZE_UNIT == "contracts":
            self._sizes_to_units(float(self.venue.contract_size or 1.0))

    # the strategy type's size settings — the module holding them and their
    # names — that SIZE_UNIT = 'contracts' multiplies by the contract size
    SIZE_SETTINGS: tuple = ()

    def _size_module(self):
        return sys.modules[type(self).__module__]

    def _sizes_to_units(self, contract: float) -> None:
        """Every size setting in :attr:`SIZE_SETTINGS` × ``contract`` (base
        units per contract), once, then :meth:`_sizes_derived`. Everything
        after this runs in base units, as with SIZE_UNIT = 'units'."""
        if getattr(self, "_sizes_in_units", False):
            return
        mod, done = self._size_module(), []
        for name in self.SIZE_SETTINGS:
            v = getattr(mod, name, None)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(mod, name, v * contract)
                done.append(f"{name} {v:g} = {v * contract:g} {UNIT_LABEL}")
        self._sizes_derived()
        self._sizes_in_units = True
        _log(f"sizes in contracts (1 contract = {contract:g} {UNIT_LABEL}): "
             + (", ".join(done) or "none set"))

    def _sizes_derived(self) -> None:
        """Hook: re-derive what a type computed from its sizes at import."""

    def _mt5_ready(self) -> None:
        """Hook: the MT5 symbol's lot specs are read (``volume_min``,
        ``volume_step``, ``contract_size`` in venue units), nothing hedges or
        quotes yet. A type that sizes in MT5 lots sets its sizes here."""

    def startup(self) -> None:
        self._banner()
        self._spread_window_banner()
        # ONE process per strategy folder, decided by the OS. _assert_single_bot
        # below covers the wider rule (one bot per account across sibling
        # folders) but reads heartbeats, which only exist for a LIVE bot, go
        # stale after HEARTBEAT_FRESH_S and cannot make check-then-start
        # atomic. This lock has none of those gaps: the kernel arbitrates, and
        # it is released however the holder dies, so it never needs clearing.
        self._instance_lock = _InstanceLock(STRATEGY_DIR).acquire()
        self._assert_daily_limits()  # a LIVE bot never runs without them
        self._assert_single_bot()   # BEFORE connecting: never touch a live
                                    # sibling's resting orders
        if STOP_FILE.exists():
            _log(f"removing stale stop file {STOP_FILE.name}")
            try:
                STOP_FILE.unlink()
            except OSError:
                pass
        # Venue.connect() attaches to the venue's gateway (waiting for it),
        # loads the markets it hands over and reads every crypto-side fact
        # (kind, precision, contract size, initial-margin rate) — see
        # atjte.engines.arb.venue. A stop while it waits ends the run (the
        # wait polls the stop signal and the panel lease)
        from atjte.clients.gateway.base import GatewayWaitStopped
        try:
            self.venue.client.stop_wait = self._startup_stop_reason
        except AttributeError:
            pass
        try:
            self.venue.connect()
        except GatewayWaitStopped as e:
            _log(f"{e} while waiting for the venue's gateway — shutting down cleanly")
            raise _StartupStopped() from None
        if IOC_MODE and not getattr(self.venue.client, "ioc_orders", False):
            raise RuntimeError(
                f"EXECUTION_MODE = 'ioc' needs a venue gateway that sends IOC limit "
                f"orders; {type(self.venue.client).__name__} does not")
        if MARKET_PAIR and not IOC_MODE and not getattr(self.venue.client, "market_orders",
                                                         False):
            raise RuntimeError(
                f"EXECUTION_MODE = 'market' needs a venue leg that fills market orders "
                f"at once (atjte.clients.gateway.MT5VenueClient); "
                f"{type(self.venue.client).__name__} rests limit orders")
        self._check_same_platform()
        if MARKET_PAIR and BASIS_MODE != "market-market":
            _log(f"WARNING: EXECUTION_MODE 'market' with BASIS_MODE {BASIS_MODE!r} — the "
                 f"trigger judges a spread the pair does not execute at (market-market "
                 f"is: buy at the venue ask vs the hedge bid, sell the reverse)")
        if (MARKET_PAIR and not LIVE_TRADING
                and getattr(self.venue.client, "margin_verified", True) is False):
            _log(f"WARNING: {SYMBOL_VENUE}: the broker's margin could not be read ("
                 f"{getattr(self.venue.client, 'margin_note', '') or 'no reason given'}) — "
                 f"this DRY RUN sizes its margin checks on the ACCOUNT leverage, which "
                 f"may be far below what the broker charges this symbol (a fixed-rate CFD: "
                 f"10 % where 1:500 says 0.2 %); a LIVE start is refused until it reads")
        if (MARKET_PAIR and LIVE_TRADING
                and getattr(self.venue.client, "margin_verified", True) is False):
            note = getattr(self.venue.client, "margin_note", "") or (
                "the quote gateway predates its calc_margin read — restart that gateway")
            raise RuntimeError(
                f"{SYMBOL_VENUE}: the broker's margin could not be read ({note}); the "
                f"account leverage would be a guess, and an entry the broker then "
                f"refuses still sends its hedge — refusing to start LIVE")
        if MARKET_PAIR:
            self._load_paper()
            _log("execution: MARKET PAIR — when a level's basis trigger arms, a market "
                 f"order on {SYMBOL_VENUE} and the opposite {SYMBOL_MT5} market order go out "
                 f"AT THE SAME TIME; basis mode {BASIS_MODE}; a refused leg is left to the "
                 f"reconciler ({RECONCILE_RECHECK_DELAY_S:g}s re-check)"
                 + ("" if LIVE_TRADING else
                    f" — DRY RUN: PAPER pairs at the touch, paper position "
                    f"{self.paper_pos_units:+g} units, report/paper_trades.jsonl"))
            if not LIVE_TRADING:
                self._check_paper_book()
        self.mt5.connect()
        if not HEDGE_ENABLED:
            _log(f"HEDGING OFF (HEDGE_ENABLED = False): pure market making on "
                 f"{SYMBOL_VENUE} - {SYMBOL_MT5} is read for PRICES only and never traded; "
                 f"the position is open market risk, bounded by the position caps and "
                 f"the daily loss limit")
        else:
            self._check_netting_hedge()
        self._apply_leverage()      # LEVERAGE / MARGIN_MODE, once, never fatal
        # the terminal must be able to take a hedge BEFORE anything can fill:
        # Algo Trading off (say) would otherwise surface as a refused hedge on
        # the first fill, with the venue position already open
        h = self._check_mt5_health(time.time(), force=True)
        if not h.get("ok") and HEDGE_ENABLED:
            why = "; ".join(h.get("reasons") or ["unknown"])
            if LIVE_TRADING:
                raise RuntimeError(f"MT5 cannot hedge: {why} — refusing to start LIVE")
            _log(f"WARNING: MT5 cannot hedge: {why} (dry run: starting anyway)")
        # the gateway streams for this bot: its ticker and own fills arrive on
        # the lease — the same surface VenueFeed offered the engine — and this
        # process opens no venue socket of its own
        self.feed = self.venue.client.make_feed(on_fill=self._on_ws_fill,
                                                on_ticker=self._wake.set)
        if PRICE_REFERENCE != "mt5":
            self._connect_ref()

        # MARKET_KIND is a guard, not a switch: a symbol typo that lands on
        # the wrong market kind must stop the bot, not quietly change what it
        # trades (a spot fill and a perp fill hedge the same but risk very
        # differently).
        if MARKET_KIND in (KIND_SPOT, KIND_SWAP) and self.venue.kind != MARKET_KIND:
            raise RuntimeError(
                f"MARKET_KIND is {MARKET_KIND!r} but {SYMBOL_VENUE} on {EXCHANGE_ID} "
                f"is a {self.venue.kind!r} market — fix SYMBOL_VENUE, or set "
                f"MARKET_KIND = 'auto' if the change is intended")
        if not self.is_perp and BASE_INVENTORY_UNITS < 0:
            raise RuntimeError("BASE_INVENTORY_UNITS must be >= 0 on a spot market "
                               f"— got {BASE_INVENTORY_UNITS:g}")
        self._venue_ready()

        specs = self.mt5.get_symbol_specs(SYMBOL_MT5)
        self._setup_fx(specs)
        self._setup_ratio_fit()              # a FITTED k, before anything sizes off it
        # the hedge's overnight swap terms, for the report (the panel shows
        # them annualized beside the perp's funding)
        self.mt5_swap = _reporting.swap_terms(specs.get("raw") or {})
        # every size in the engine is in VENUE units; one MT5 lot hedges
        # contract / (k x fx) of them (k = HEDGE_RATIO MT5 units per venue
        # unit, fx = MT5 currency per venue currency: 1 on same-currency legs)
        self._broker_contract = float(specs["contract_size"])
        self.contract_size = self._broker_contract / (HEDGE_RATIO * self.fx_rate)
        if callable(getattr(self.mt5, "units_per_lot", None)):
            # an INVERSE hedge (IbkrHedgeInverseGatewayClient): what one
            # contract hedges moves with the price (M x p**2), so the client
            # says it, now and from then on (_refresh_lot_units)
            upl = self.mt5.units_per_lot(SYMBOL_MT5)
            if upl is not None:
                if upl <= 0:
                    raise RuntimeError(f"{SYMBOL_MT5}: the inverse hedge cannot be sized "
                                       f"(no price for it yet)")
                self._broker_contract = float(upl)
                self.contract_size = self._broker_contract / (HEDGE_RATIO * self.fx_rate)
                self._lot_units_t = time.time()
                _log(f"{SYMBOL_MT5}: INVERSE hedge — one contract hedges "
                     f"{self.contract_size:.4g} venue units at this price (re-sized as it "
                     f"moves); prices, sides and the book are the future's, inverted")
        self.volume_min = specs["volume_min"]
        self.volume_step = specs["volume_step"]
        self.volume_max = float(specs.get("volume_max") or 0.0)
        self.volume_limit = float((specs.get("raw") or {}).get("volume_limit") or 0.0)
        try:
            acct_raw = getattr(self.mt5.get_account(), "raw", None) or {}
            self.mt5_netting = acct_raw.get("margin_mode") in (0, 1)
        except Exception as e:                              # noqa: BLE001
            _log(f"MT5 account mode unread ({type(e).__name__}: {e}) — the volume "
                 f"limit is counted per direction")
        self._refresh_mt5_foreign(time.time(), force=True)
        self._mt5_ready()                    # sizes from the MT5 lot (stock grid)
        self._resolve_hedge_threshold()      # before the hedger starts
        # a hedge gate worth many MT5 lots leaves that much unhedged, with no
        # error anywhere: warn about it before the hedger thread starts
        self._check_hedge_thresholds(self.volume_min * self.contract_size)
        _log(self.venue.market_line() + f" | {SYMBOL_MT5}: "
             + (f"contract={self.contract_size:g} {UNIT_LABEL}/lot, "
                if HEDGE_RATIO == 1.0 and self.fx_rate == 1.0 else
                f"contract={self.mt5_contract_size:g} units/lot = "
                f"{self.contract_size:g} {UNIT_LABEL}/lot at HEDGE_RATIO {HEDGE_RATIO:g}"
                + (f" x {FX_CONVERSION_SYMBOL} {self.fx_rate:g}" if self.fx_rate != 1.0 else "")
                + ", ")
             + f"min lot={self.volume_min:g}, step={self.volume_step:g}"
             + (f", max lot={self.volume_max:g} (a bigger hedge is split)"
                if self.volume_max > 0 else "")
             + (f", volume limit={self.volume_limit:g} lot per direction"
                f"{' (net)' if self.mt5_netting else ''} — an entry whose hedge would "
                f"pass it is not placed" if self.volume_limit > 0 else ""))
        if self.venue.amount_max:
            _log(f"{SYMBOL_VENUE}: max order {self.venue.amount_max:g} {UNIT_LABEL} — "
                 f"a bigger order is not placed")
        if HEDGE_MODE == "event" and HEDGE_ENABLED:
            self._start_event_hedger()       # needs the lot specs above

        min_lot_units = self.volume_min * self.contract_size
        if HEDGE_THRESHOLD_UNITS < min_lot_units:
            _log(f"WARNING: HEDGE_THRESHOLD_UNITS={HEDGE_THRESHOLD_UNITS:g} is below one broker "
                 f"min lot ({min_lot_units:g} units) — residues under a min lot cannot be hedged")
        clip_units = self._clip_units()
        if clip_units < min_lot_units:
            _log(f"WARNING: order clip {clip_units:g} units < one min lot ({min_lot_units:g} units); "
                 f"single fills cannot be hedged until they accumulate")

        self._load_samples()
        self._recover_position()
        self._teardown_ready = True   # from here teardown may write state files
        self.reporter = _reporting.Reporter(
            STRATEGY_DIR, {"strategy": self.STRATEGY_KEY, "strategy_dir": STRATEGY_DIR.name,
                           "project": PROJECT_DIR.name, "engine": "arb",
                           "account": ACCOUNT},
            snapshot_interval_s=REPORT_SNAPSHOT_S, log=_log)
        _log(f"report: {self.reporter.dir} ({self.reporter.records_loaded} trade "
             f"records on file; snapshot every {REPORT_SNAPSHOT_S:g} s)")
        self._start_transfer_watch()
        # the last hour of both legs' quotes as the bot saw them (the panel's
        # Fill overlay)
        self.tick_log = _TickLog(self.reporter.dir / _TICK_FILE,
                                 {"venue": SYMBOL_VENUE, "hedge": SYMBOL_MT5})
        if LIVE_TRADING:
            self._cancel_stray_orders()

        # websocket feed up BEFORE any quoting so no fill can be missed
        self.feed.start()
        t0 = time.time()
        while self.feed.get_ticker() is None and time.time() - t0 < 10.0:
            time.sleep(0.25)
        tk = self.feed.get_ticker()
        _log(f"quote exchange feed (gateway): "
             f"{'ticker live' if tk else 'no ticker yet — quoting waits for it'}"
             f"{'' if self.feed.private_ok else ', fills stream not confirmed yet (quoting waits for it too)'}"
             f", order ops: {self.venue.order_ops}")
        self._start_fill_catch_up()

        self._refresh_balances(time.time(), force=True)
        if self._auto_inventory(time.time(), startup=True):
            self._read_venue_position()      # the position against the new inventory
        mt5_units = self._read_mt5_net_units()
        if self.venue_pos_units is None and not self._pos_state_loaded:
            if (HEDGE_ENABLED and abs(self.pos_units) < POS_EPS
                    and abs(mt5_units) >= HEDGE_THRESHOLD_UNITS):
                # keyless run, no readable position state, but a live hedge
                # book: adopt it as the position rather than "correcting"
                # (unwinding) the hedge
                self.pos_units = -mt5_units
                self._persist_position()
                _log(f"WARNING: {POSITION_FILE.name} was missing/unreadable and the venue "
                     f"position is unknown — adopted pos {self.pos_units:+.4f} units from the "
                     f"MT5 hedge book rather than unwinding a live hedge")
        drift = round(self._venue_exposure_units() + mt5_units, 8)
        _log(f"startup: perp position={self._position_units():+.4f} units "
             f"({'venue' if self.venue_pos_units is not None else 'tracked, no venue read'}), "
             f"MT5 hedge={mt5_units:+.4f} units, tracked pos={self.pos_units:+.4f} units "
             f"(bookkeeping only)"
             + (f" — exposure drift {drift:+.4f} units, correcting now"
                if HEDGE_ENABLED and abs(drift) >= HEDGE_THRESHOLD_UNITS else ""))
        if not HEDGE_ENABLED and abs(mt5_units) > POS_EPS:
            _log(f"WARNING: hedging is OFF but {SYMBOL_MT5} holds {mt5_units:+.4f} units of "
                 f"this bot's hedge (magic {MT5_MAGIC}) - it is LEFT OPEN and no longer "
                 f"follows the position; close it on the terminal if it is not wanted")
        # k must match the prices BEFORE anything is hedged at it: a k off by
        # a decimal place would size this very hedge 10x wrong
        self._verify_hedge_ratio()
        # a hedge book under another magic is invisible to the parity read:
        # the startup hedge would double it (2026-10-15) — refuse first
        if HEDGE_ENABLED:
            self._check_foreign_hedge_book(drift)
        # ...and a QUOTE book under another magic (an MT5 quote leg) reads as
        # flat: the startup hedge then CLOSES the real hedge (2026-10-27)
        self._check_foreign_quote_book()
        self._hedge(source="startup")  # correct any startup drift immediately
        # resync pos_units to the venue position so the strategy never begins
        # from a diverged tracked position
        self._reconcile_position(time.time(), force=True)
        self._resync_tracked_at_start()   # ...and a gap under that tolerance too
        if HEDGE_ENABLED:
            self._compact_mt5_book()   # pair off ticket pairs left by prior runs
        self._roll_day()           # the day's risk book, then both legs'
        self._seed_ledgers()       # ledgers against what the venues hold
        self._risk_banner()
        self._blackout_banner()
        self._next_check_at = time.time()   # first reconcile check on the first
        # slow tick: verify parity right at startup, not a full interval later

    #: the start-up catch-up re-reads this far before the newest venue fill
    #: on file (``record_fill`` drops what it already holds, by id)
    FILL_CATCHUP_OVERLAP_S = 300.0

    def _start_fill_catch_up(self) -> None:
        """Book the venue fills the report missed while this bot was down —
        on a thread, so the start is never held up by a slow venue history:
        the report only, never the position or the hedge (both read the
        venues). The live fills recorded meanwhile are deduped by id. A dry
        run books simulated fills, never the account's real ones."""
        if not LIVE_TRADING or self.reporter is None or not self.reporter.ok:
            return
        threading.Thread(target=self._catch_up_fills, name="fill-catch-up",
                         daemon=True).start()

    def _catch_up_fills(self) -> None:
        """Every own fill on SYMBOL_VENUE from the newest venue fill on file
        (less :data:`FILL_CATCHUP_OVERLAP_S`) — never before the seed, the
        report's basis — read through the gateway like ``atjte backfill``
        reads it, and recorded with ``source = "catchup"``. With no seed yet
        (a first start) there is nothing to catch up."""
        from atjte import accounting as _acc
        from atjte import backfill as _bf

        def say(m: str) -> None:
            _log(f"fill catch-up: {m}")
        try:
            report = _reporting.Report(STRATEGY_DIR)
            seed_ts = (report.seed() or {}).get("ts")
            if seed_ts is None:
                return
            seed_ts = float(seed_ts)
            last = max((float(r.get("ts") or 0.0) for r in report.fills()
                        if r.get("venue") == EXCHANGE_ID and not _acc.inferred_fill(r)),
                       default=None)
            since = seed_ts if last is None else max(seed_ts, last - self.FILL_CATCHUP_OVERLAP_S)
            note = ""
            try:
                trades = _bf.fetch_venue_trades(self.venue.exchange, EXCHANGE_ID,
                                                SYMBOL_VENUE, since, log=say)
            except _bf.Partial as p:
                trades, note = p.trades, f" (history incomplete: {p})"
            records = [{**r, "source": "catchup"} for r in _bf.to_fill_records(
                trades, EXCHANGE_ID, SYMBOL_VENUE, self.venue.base, self.venue.quote,
                getattr(self.venue, "contract_size", 1.0) or 1.0)
                if float(r["ts"]) >= seed_ts]
            new = sum(1 for r in records if self.reporter.record_fill(r))
            say(f"{len(records)} fill(s) since "
                f"{datetime.fromtimestamp(since, tz=timezone.utc):%Y-%m-%d %H:%M} UTC, "
                f"{new} not on file — booked{note}")
        except Exception as e:                      # noqa: BLE001 — the report only
            say(f"WARNING: not done ({type(e).__name__}: {e}); Reporting → Rebuild "
                f"history repairs the report")

    def _recover_position(self) -> None:
        """Reload the persisted net position and settle any orders that were
        still resting when the last run died (their downtime fills must be
        booked, and they must be cancelled before we quote again)."""
        if not POSITION_FILE.exists():
            return
        try:
            data = json.loads(POSITION_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            _log(f"WARNING: cannot read {POSITION_FILE.name} ({e}); starting from pos=0")
            return
        self._pos_state_loaded = True
        self.pos_units = float(data.get("pos_units") or 0.0)
        # the day's risk book + both legs' ledgers (rolled/verified below by
        # _roll_day and _seed_ledgers once the venues have been read)
        self.day = DayBook.from_dict(data.get("day"))
        self.venue_ledger = Ledger.from_dict(data.get("venue_ledger"))
        self.mt5_ledger = Ledger.from_dict(data.get("mt5_ledger"))
        stale = data.get("open_orders") or []
        if stale and LIVE_TRADING:
            for r in stale:
                rec = OrderRec(key=r["key"], side=r["side"],
                               purpose=r.get("purpose", "entry"),
                               level_index=int(r.get("level_index") or 0),
                               level=float(r.get("level") or 0.0),
                               grid_level=r.get("grid_level"),
                               order_id=r["order_id"],
                               price=float(r.get("price") or 0.0),
                               amount=float(r.get("amount") or 0.0),
                               booked=float(r.get("booked") or 0.0),
                               taker=bool(r.get("taker")))
                self.orders[rec.key] = rec
                self._settle(rec.key, cancel_first=True, reason="crash recovery")
        elif stale:
            _log(f"note: {len(stale)} persisted order(s) ignored (dry run)")
        _log(f"recovered position {self.pos_units:+.4f} units from {POSITION_FILE.name}")

    def _cancel_stray_orders(self) -> None:
        """Clean book at startup: cancel every open order on SYMBOL_VENUE so
        the bot starts from a known state — and so ws fills for unknown
        orders can be safely ignored. Symbol-scoped: anything else the
        account trades on this venue is never touched.

        A stray is BY DEFINITION an order this process did not place, which
        on FIX is an order no ``35=F`` can reach (a cancel is scoped to the
        session that placed it). So where the transport offers a mass cancel,
        use it: one by-symbol ``35=q``, same blast radius as the loop it
        replaces."""
        try:
            strays = self.venue.open_orders()
        except Exception as e:
            _log(f"WARNING: could not list open orders at startup: {e}")
            return
        if not strays:
            return
        for o in strays:
            _log(f"cancelling stray {SYMBOL_VENUE} order {o.order_id} "
                 f"({o.side.value} {o.remaining}@{o.price})")
            t0 = time.perf_counter()
            try:
                self.venue.cancel(o.order_id)
                self._order_event("cancel", key="stray", side=o.side.value,
                                  order_id=str(o.order_id), price=o.price,
                                  ms=self._ms_since(t0), result="ok",
                                  reason="stray order at startup")
            except Exception as e:
                self._order_event("cancel", key="stray", side=o.side.value,
                                  order_id=str(o.order_id), price=o.price,
                                  ms=self._ms_since(t0), result="failed",
                                  reason="stray order at startup", msg=str(e)[:300])
                _log(f"WARNING: cancel {o.order_id} failed: {e}")

    # ── persistence ──────────────────────────────────────────────────────────
    def _persist_position(self) -> None:
        recs = [{"key": r.key, "side": r.side, "purpose": r.purpose,
                 "level_index": r.level_index, "level": r.level,
                 "order_id": r.order_id, "price": r.price,
                 "amount": r.amount, "booked": r.booked,
                 "grid_level": r.grid_level, "taker": r.taker}
                for r in self.orders.values()]
        _atomic_write(POSITION_FILE, {"pos_units": self.pos_units, "updated_utc": _utcnow(),
                                      "open_orders": recs,
                                      # the day's risk book: a restart inside
                                      # the day resumes its figures and latches
                                      "day": self.day.to_dict(),
                                      "venue_ledger": self.venue_ledger.to_dict(),
                                      "mt5_ledger": self.mt5_ledger.to_dict()})

    # ── fill accounting (ws is primary, REST cumulative is the backstop) ─────
    def _rec_by_order_id(self, order_id: str) -> Optional[OrderRec]:
        for rec in self.orders.values():
            if rec.order_id == order_id or order_id in rec.prior_ids:
                return rec
        for rec, _reason in getattr(self, "_settling", {}).values():
            if rec.order_id == order_id or order_id in rec.prior_ids:
                return rec
        return None

    def _note_overfill(self, rec: OrderRec, cum: float, source: str) -> None:
        """The venue reports MORE filled on an order than it was placed for.

        :meth:`_book` caps booking at the order size, which keeps the
        position from running away — but the surplus is real: the hedger saw
        it (``_report_fill`` takes the raw fill) while the position did not,
        so the tracked position undercounts by the difference until a venue
        read corrects it. Logged once per order id and counted, because the
        silent cap is what hid the Hyperliquid amend bug for two months."""
        over = round(cum - rec.amount, 8)
        if over <= POS_EPS:
            return
        self.counters["overfilled_units"] = round(
            self.counters.get("overfilled_units", 0.0) + over, 8)
        self._log_once(
            f"overfill_{rec.key}_{rec.order_id}",
            f"OVERFILL {rec.key} {rec.order_id}: the venue reports {cum:g} filled "
            f"on an order placed for {rec.amount:g} ({source}) — booking is capped "
            f"at the order size, so the position undercounts by {over:g} "
            f"{UNIT_LABEL} until the next read")

    def _book(self, rec: OrderRec, source: str,
              trade: Optional[Trade] = None) -> float:
        """Apply any un-booked fill on `rec` to the net position; returns the
        units booked. A venue ``trade`` is booked at its own price (a taker
        exit fills away from its limit); a booking with no trade behind it
        is at the order's price and waits for the venue's trade before it is
        reported (:meth:`_defer_inferred`)."""
        raw = max(rec.ws_cum, rec.rest_cum)
        self._note_overfill(rec, raw, source)
        target = min(rec.amount, raw)
        delta = target - rec.booked
        if delta <= POS_EPS:
            return 0.0
        price = float(trade.price) if trade is not None and trade.price else rec.price
        rec.booked = target
        self._last_fill_t = time.time()
        if rec.key == RISK_FLAT_KEY:
            self.derisk_done_units = round(getattr(self, "derisk_done_units", 0.0) + delta, 8)
            self._derisk_fill_t = self._last_fill_t     # DERISK_PARTIAL re-reads after it
        signed = delta if rec.side == "buy" else -delta
        self.pos_units = round(self.pos_units + signed, 8)
        if self.venue_pos_units is not None:   # keep the quoting anchor current
            # when the fill reached us: a ws trade carries its arrival
            # (_on_ws_fill), anything else is learnt now
            arrived = float(getattr(trade, "rx_t", 0.0) or 0.0) or self._last_fill_t
            if arrived - self._read_ok_t < POSITION_READ_SETTLE_S:
                # a read was accepted moments after this fill arrived — or
                # AFTER it, while it waited in the queue — and may ALREADY
                # hold it (the venue books it before its socket says so):
                # adding it would move the anchor twice. Leave it, and let
                # the next read say what the position really is. Timed from
                # the ARRIVAL: from the booking, a fill queued 6 s behind a
                # busy loop (2026-11-09, XYZ-JP225) was outside the window
                # and counted twice.
                self._anchor_uncertain = True
                self._bal_dirty = True
            else:
                self.venue_pos_units = round(self.venue_pos_units + signed, 8)
        self._fills_since_read = round(self._fills_since_read + delta, 8)
        self._check_fill_side(rec.side, delta, rec.key)
        if self.pos_fault is not None:
            # a fill of ours moves the figure the venue is being judged
            # against, so the read has to hold still again before it is
            # adopted (_venue_read_contradicts). _fills_since_read cannot
            # say this: it only resets when a read is ACCEPTED, which is
            # the one thing a fault prevents
            self.pos_fault["stable_since"] = self._last_fill_t
        self.counters["fills_booked_units"] = round(
            self.counters["fills_booked_units"] + delta, 8)
        # the day's risk book: this leg's realized PnL and traded notional
        # (the trade's price; the order's when no trade is behind it — a
        # later venue trade for that part corrects it: _cover_inferred)
        self._roll_day()
        q = self._q2usd()                       # quote ccy -> USD (EUR on USDC/EUR)
        xw = self.__dict__.get("_xfer")
        if xw is not None:                      # what the balances will show
            xw.on_fill(time.time(), rec.side, delta, price)
        self.day.realized_venue_usd += self.venue_ledger.apply(rec.side, delta, price) * q
        self.day.venue_volume_usd += delta * price * q
        self._vol_after_fill("venue")           # the cap on EVERY fill, at once
        self._hedge_dirty = True
        self._bal_dirty = True
        credit = getattr(self.venue, "note_spot_fill", None)   # a perp: a no-op
        if credit is not None:                  # spot: what it received is free now
            credit(rec.side, delta, price)
        _log(f"FILL {rec.key} {rec.side} {delta:g} units @ "
             f"{'' if trade is not None else '~'}{price} [{source}] "
             f"-> pos {self.pos_units:+.4f} units")
        venue_ts = getattr(trade, "timestamp", None) if trade is not None else None
        self._order_event("fill", key=rec.key, side=rec.side, purpose=rec.purpose,
                          order_id=rec.order_id, amount=delta, price=price,
                          order_price=rec.price, level=rec.level, source=source,
                          inferred=trade is None,
                          trade_id=str(getattr(trade, "trade_id", "") or "") or None,
                          venue_ts=(round(venue_ts.timestamp(), 3)
                                    if venue_ts is not None else None),
                          pos_units=self.pos_units)
        self._persist_position()
        if trade is None:           # a venue trade is reported by the ws handler,
            self._defer_inferred(rec, delta, source)   # at its OWN size, not this delta
        if source != "ws":          # ws fills are marked per trade by the caller
            self._mark_fill(rec.side, delta, rec.price, rec.key, "", rec.order_id, source,
                            purpose=rec.purpose, level=rec.level)
        return delta

    def _defer_inferred(self, rec: OrderRec, delta: float, source: str) -> None:
        """Hold the report row of a fill booked with no venue trade behind
        it. The venue's trade nearly always follows on the ws stream (a
        cancel's REST read or final state ran ahead of it), and reporting
        the guess as well counted that part twice at the order's price —
        PAXG_PERP's market-chunks exit on 2026-10-19 reported 7.833 units
        for 5.0 traded. The trade covers it (:meth:`_cover_inferred`); what
        no trade covers in INFERRED_FILL_WAIT_S is reported as inferred
        (:meth:`_flush_inferred`)."""
        rec.inferred = round(rec.inferred + delta, 10)
        rec.inferred_t = time.time()
        rec.inferred_src = source
        if getattr(self, "_inferred_wait", None) is None:
            self._inferred_wait = {}
        self._inferred_wait[rec.order_id] = rec

    def _cover_inferred(self, rec: OrderRec, units: float, price: float) -> None:
        """A venue trade of ``units`` @ ``price`` on ``rec`` that the position
        had ALREADY taken by inference: it replaces that inferred part — no
        second report row — and the leg's ledger moves from the order's
        price to the trade's."""
        covered = min(rec.inferred, units)
        if covered <= POS_EPS:
            return
        rec.inferred = round(rec.inferred - covered, 10)
        if rec.inferred <= POS_EPS:
            rec.inferred = 0.0
            getattr(self, "_inferred_wait", {}).pop(rec.order_id, None)
            # the guess's fill mark too, if it is still waiting for its late tick
            self._pending_marks = [m for m in getattr(self, "_pending_marks", [])
                                   if not (m["row"][3] == rec.order_id and m["row"][1] != "ws")]
        diff = (price - rec.price) * covered
        xw = self.__dict__.get("_xfer")
        if xw is not None and abs(diff) > 1e-12:
            xw.on_quote_adjust(time.time(), -diff if rec.side == "buy" else diff)
        if abs(diff) > 1e-9:
            led = self.venue_ledger
            self._roll_day()
            if ((led.inv_units > POS_EPS and rec.side == "buy")
                    or (led.inv_units < -POS_EPS and rec.side == "sell")):
                led.avg_cost += diff / abs(led.inv_units)   # it opened: the basis moves
            else:                                           # it reduced: the PnL does
                r = diff if rec.side == "sell" else -diff
                led.realized_usd += r
                self.day.realized_venue_usd += r * self._q2usd()
            led.volume_usd += diff
            self.day.venue_volume_usd += diff * self._q2usd()
            self._persist_position()
        _log(f"FILL {rec.key} {rec.side} {covered:g} units @ {price} [ws] — the venue's "
             f"trade for what {rec.inferred_src or 'a read'} booked at ~{rec.price}; "
             f"the position already had it")
        self._order_event("fill", key=rec.key, side=rec.side, purpose=rec.purpose,
                          order_id=rec.order_id, amount=covered, price=price,
                          order_price=rec.price, level=rec.level, source="ws",
                          confirms=rec.inferred_src or "a read", pos_units=self.pos_units)

    def _flush_inferred(self, now: float, final: bool = False) -> None:
        """Report what was booked by inference and never covered by a venue
        trade within INFERRED_FILL_WAIT_S (``final``: all of it, at
        teardown) — recorded as inferred, at the order's price."""
        waiting = getattr(self, "_inferred_wait", {})
        for oid, rec in list(waiting.items()):
            if rec.inferred <= POS_EPS:
                waiting.pop(oid, None)
                continue
            if not final and now - rec.inferred_t < INFERRED_FILL_WAIT_S:
                continue
            waiting.pop(oid, None)
            amount, rec.inferred = rec.inferred, 0.0
            self._report_fill(rec, amount, rec.inferred_src or "inferred")

    def _mark_fill(self, side: str, amount: float, price: float, key: str,
                   trade_id: str, order_id: str, source: str,
                   purpose: str = "", level: Optional[float] = None) -> None:
        """Log the MT5 tick at the moment a perp fill is known, as the
        HYPOTHETICAL hedge fill — whether or not a hedge is sent (dry run,
        sub-lot residue that only accumulates, a fill that nets out before
        the hedge fires). A perp BUY would be hedged by an MT5 SELL at the
        bid, a perp SELL by an MT5 BUY at the ask; ``spread`` = fill price −
        ``HEDGE_RATIO`` × that price (negative on buys / positive on sells =
        edge; the MT5 prices themselves are logged as quoted). One
        ``FILL-MARK`` log line now; the ``fill_marks.csv`` row is written by
        :meth:`_flush_fill_marks` once the fast pass has read the MT5 tick
        ``FILL_MARK_LATE_S`` later, so it also carries the LATE tick and the
        spread a hedge executed that late would have got."""
        try:
            tk = self.mt5.get_ticker(SYMBOL_MT5)
            bid, ask = float(tk.bid), float(tk.ask)
        except Exception as e:
            _log(f"FILL-MARK {key} {side} {amount:g} units @ {price}: {SYMBOL_MT5} tick "
                 f"unavailable ({e})")
            return
        hyp_side = "sell" if side == "buy" else "buy"
        hyp_px = bid if hyp_side == "sell" else ask
        spread = price - HEDGE_RATIO * hyp_px
        age = time.time() - self._mt5_change_t if self._mt5_change_t else float("nan")
        mode = "" if LIVE_TRADING else ", dry"
        vs_level = None if level is None else spread - level
        nd = _price_nd(price)
        lvl = ("" if level is None
               else f", {purpose or 'level'} {level:+.{nd}f} -> vs level {vs_level:+.{nd}f}")
        _log(f"FILL-MARK {key} {side} {amount:g} units @ {price} | {SYMBOL_MT5} "
             f"{bid}/{ask} -> hyp. hedge {hyp_side} @ {hyp_px} "
             f"(spread {spread:+.{nd}f}{lvl}, quote age {age:.1f} s) [{source}{mode}]")
        self._pending_marks.append({
            "t0": time.time(), "due": time.time() + FILL_MARK_LATE_S,
            "key": key, "side": side, "price": price, "hyp_side": hyp_side,
            "spread0": spread,
            "row": [_utcnow(), source, trade_id, order_id, key, side, amount, price,
                    SYMBOL_MT5, bid, ask, round(age, 3), hyp_side, hyp_px,
                    round(spread, 8), int(LIVE_TRADING), purpose,
                    "" if level is None else round(level, 8),
                    "" if vs_level is None else round(vs_level, 8)]})

    def _flush_fill_marks(self, now: float, bid: Optional[float] = None,
                          ask: Optional[float] = None, final: bool = False) -> None:
        """Complete every fill mark whose +FILL_MARK_LATE_S moment has passed
        with the MT5 tick just read (``bid``/``ask``; the cached one when not
        given) and append it to ``fill_marks.csv``. ``final`` (teardown)
        writes the rest too — an undue mark gets blank late columns rather
        than being lost."""
        due = [m for m in self._pending_marks if final or now >= m["due"]]
        if not due:
            return
        self._pending_marks = [m for m in self._pending_marks if m not in due]
        if bid is None or ask is None:
            bid, ask = self.xau_bid, self.xau_ask
        rows = []
        for m in due:
            late: list = ["", "", "", "", ""]
            if now >= m["due"] and bid is not None and ask is not None:
                hyp_px = bid if m["hyp_side"] == "sell" else ask
                sp = m["price"] - HEDGE_RATIO * hyp_px
                late = [bid, ask, hyp_px, round(sp, 8), round(now - m["t0"], 3)]
                nd = _price_nd(m["price"])
                _log(f"FILL-MARK+{FILL_MARK_LATE_S:g}s {m['key']} {m['side']}: {SYMBOL_MT5} "
                     f"{bid}/{ask} -> hyp. hedge {m['hyp_side']} @ {hyp_px} (spread "
                     f"{sp:+.{nd}f}, was {m['spread0']:+.{nd}f} at the fill, "
                     f"{now - m['t0']:.2f} s later)")
            rows.append(m["row"] + late)
        try:
            write_header = True
            if FILL_MARKS_FILE.exists():
                heads = [l for l in FILL_MARKS_FILE.read_text(encoding="utf-8").splitlines()
                         if l.startswith("ts_utc")]
                write_header = not heads or heads[-1].strip() != ",".join(FILL_MARKS_HEADER)
            with FILL_MARKS_FILE.open("a", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                if write_header:
                    w.writerow(FILL_MARKS_HEADER)
                w.writerows(rows)
        except OSError as e:
            self._log_once("fill_marks_io", f"warning: cannot append {FILL_MARKS_FILE.name}: {e}")

    def _on_ws_fill(self, tr: Trade) -> None:
        """Feed-thread callback: hand the fill to the event hedger FIRST
        (its thread sends the MT5 order while this loop is still waking),
        then queue it for booking and wake the loop.

        The fill is stamped with the moment it ARRIVED (``rx_t``): it can wait
        in the queue for seconds while the loop is busy (6 s on 2026-11-09,
        XYZ-JP225), and a position read served in that time already holds it
        — :meth:`_book` judges that race from the arrival, not the booking."""
        try:
            tr.rx_t = time.time()
        except Exception:                                       # noqa: BLE001
            pass
        if self.hedger is not None:
            self.hedger.submit(tr)
        self.fill_q.put(tr)
        self._wake.set()

    def _process_fill_events(self, first: Trade) -> None:
        """Drain the ws fill queue, book everything, then hedge once —
        this is the low-latency path (requirement: hedge every fill
        immediately)."""
        fills = [first]
        while True:
            try:
                fills.append(self.fill_q.get_nowait())
            except queue.Empty:
                break
        for tr in fills:
            self.counters["fill_events"] += 1
            if tr.symbol and tr.symbol != SYMBOL_VENUE:
                continue   # another contract's fill on the same account
            if getattr(tr, "fee", None) is not None and self._fee_arrived(tr):
                continue   # the fee of a fill already booked (IBKR)
            rec = self._rec_by_order_id(tr.order_id) if tr.order_id else None
            if rec is None and tr.order_id and self._hold_fill(tr):
                continue   # a replacement's fill: booked once its amend reply names it
            if rec is None:
                # ignore silently when it's a pre-start trade (the fills
                # snapshot replays recent fills on every ws (re)connect) or
                # one of our own just-settled orders
                if tr.order_id in self._retired:
                    # settled already (often by inference, when the cancel
                    # found it gone): the position took it then, but the
                    # report still needs the venue's trade itself — under
                    # the order's key and purpose, in place of the inferred
                    # part it covers
                    old = getattr(self, "_retired_recs", {}).get(tr.order_id)
                    if old is not None:
                        if tr.trade_id in old.ws_trade_ids:
                            continue  # ws replay/snapshot duplicate
                        old.ws_trade_ids.add(tr.trade_id)
                    units = self.venue.to_units(tr.amount)
                    self._report_fill(old, units, "ws", tr)
                    if old is not None:
                        self._note_overfill(old, old.ws_cum + units, "ws (adopted)")
                        old.ws_cum = min(old.amount, old.ws_cum + units)
                        # what the settle did NOT already book: a trade it
                        # could not see (a REST `filled` the account's trades
                        # did not confirm is never booked — Hyperliquid shrinks
                        # a reduce-only order, 2026-11-09 — and the venue's
                        # real trade lands here instead). Until now such a
                        # trade was reported but never moved the position.
                        booked = self._book(old, source="ws", trade=tr)
                        self._cover_inferred(old, units - booked,
                                             float(tr.price or old.price))
                        # the trade's own fill mark, as for a live order:
                        # _cover_inferred dropped the guess's, and without
                        # this the chart had no mark for the fill at all
                        # (2026-11-09: MGC grid-entry-L1, amend found it gone)
                        self._mark_fill(old.side, units, tr.price, old.key, tr.trade_id,
                                        tr.order_id, "ws", purpose=old.purpose,
                                        level=old.level)
                elif tr.timestamp is not None and tr.timestamp >= self._started_utc:
                    # Not an order of ours — a trade placed by hand on the
                    # same symbol, most often. It is still REPORTED, because
                    # _on_ws_fill handed it to the hedger before this lookup
                    # and the hedge is already on its way: dropping the venue
                    # leg books half a round trip, the hedge's profit without
                    # the position's loss. (2026-11-05: 57 hand-placed closes
                    # on XYZ-JPY booked +1,422 of MT5 hedge against none of
                    # -1,275 of venue realized, and the day read +1,282
                    # instead of +7.) The start-up catch-up books these too,
                    # so the live path must agree with it. The position is
                    # left to the parity check, which reads the venue: it is
                    # the authority on a fill nobody here placed, and moving
                    # pos_units from under it would double count.
                    self.counters["fills_untracked"] += 1
                    self._log_once(f"untracked_{tr.order_id}",
                                   f"note: ws fill for untracked order {tr.order_id} "
                                   f"({tr.side.value} {tr.amount:g}) — not this bot's "
                                   f"order: hedged and reported, position follows "
                                   f"the parity check")
                    self._report_fill(None, self.venue.to_units(tr.amount), "ws", tr)
                continue
            if tr.trade_id in rec.ws_trade_ids:
                continue  # ws replay/snapshot duplicate
            rec.ws_trade_ids.add(tr.trade_id)
            # the feed reports the venue's own amount unit (contracts on a
            # contract market); every figure the engine keeps is base units
            fill_units = self.venue.to_units(tr.amount)
            self._report_fill(rec, fill_units, "ws", tr)
            self._note_overfill(rec, rec.ws_cum + fill_units, "ws")
            rec.ws_cum = min(rec.amount, rec.ws_cum + fill_units)
            rec.last_fill_t = time.time()
            booked = self._book(rec, source="ws", trade=tr)
            # what the position already took by inference (a REST read ran
            # ahead of this trade): the trade replaces that guess
            self._cover_inferred(rec, fill_units - booked, float(tr.price or rec.price))
            self._mark_fill(rec.side, fill_units, tr.price, rec.key, tr.trade_id,
                            tr.order_id or rec.order_id, "ws",
                            purpose=rec.purpose, level=rec.level)
            if rec.remaining <= POS_EPS:
                self._retire_rec(rec)
        if self._hedge_dirty:
            self._hedge()
            self.dump_state()

    def _drop_rec(self, key: str) -> None:
        rec = self.orders.pop(key, None)
        if rec is not None:
            self._note_retired(rec)
            self._persist_position()

    def _note_retired(self, rec: OrderRec) -> None:
        """Remember a settled order — its id against a late ws fill, and its
        record, so that fill is reported under the order's key and purpose."""
        self._retired[rec.order_id] = time.time()
        recs = getattr(self, "_retired_recs", None)
        if recs is None:
            recs = self._retired_recs = {}
        recs[rec.order_id] = rec
        if len(self._retired) > 200:  # prune old entries
            cutoff = time.time() - 600
            self._retired = {k: v for k, v in self._retired.items() if v > cutoff}
            self._retired_recs = {k: v for k, v in recs.items() if k in self._retired}

    def _retire_rec(self, rec: OrderRec) -> None:
        """Drop a fully booked record wherever it is tracked: the resting
        book (by key) or the settling pool. A settling record shares its key
        with the replacement quote, so it must never be dropped by key."""
        if self.orders.get(rec.key) is rec:
            self._drop_rec(rec.key)
            return
        if getattr(self, "_settling", {}).pop(rec.order_id, None) is not None:
            self._note_retired(rec)

    #: how long a REST ``filled`` checked against the account's trades is
    #: trusted before the same figure is checked again (a resting order the
    #: venue resized keeps showing it on every order poll)
    REST_FILL_RECHECK_S = 30.0

    def _rest_filled_units(self, rec: OrderRec, o, source: str) -> float:
        """The units of ``rec`` a REST order read (``o``) says are filled,
        for ``rest_cum`` — on a venue whose ``filled`` is DERIVED rather
        than counted, only as much of it as the account's own trades show.

        Hyperliquid's order reads carry no filled amount: ccxt computes it
        as ``origSz - sz``. Hyperliquid also lowers ``sz`` itself, with no
        trade, when a reduce-only order is bigger than the position it can
        close, so that difference was booked as a fill that never happened
        (2026-11-09, XYZ-JP225: every phantom equalled the order's size less
        the position, the venue's position never moved, and the parity
        reconciler sold 3 lots of MT5 on it). There, a ``filled`` beyond what
        the ws trades already gave is checked against ``fetch_my_trades`` and
        capped at it. A failed check books nothing new: a real trade still
        arrives on the ws and is booked then, retired or not, and a trade
        nobody saw moves the venue's position, which the parity check reads."""
        f = self.venue.to_units(o.filled or 0.0) if o is not None else 0.0
        known = max(rec.ws_cum, rec.rest_cum)
        if f <= known + POS_EPS or self.venue.rest_filled_trade_backed:
            return f
        now = time.time()
        if (abs(f - rec.trades_checked_f) <= POS_EPS
                and now - rec.trades_checked_t < self.REST_FILL_RECHECK_S):
            return max(min(f, rec.trades_checked_units), rec.ws_cum)
        try:
            traded = self.venue.order_trade_units(
                [rec.order_id, *rec.prior_ids], since_s=rec.placed_t)
        except Exception as e:                                  # noqa: BLE001
            self._log_once(f"rest_fill_check_{rec.order_id}",
                           f"WARNING: {rec.key} {rec.order_id}: {EXCHANGE_ID} reports "
                           f"{f:g} {UNIT_LABEL} filled ({source}) but its trades could "
                           f"not be read to confirm it ({e}) — not booked; a real trade "
                           f"is booked when it arrives")
            return rec.rest_cum
        rec.trades_checked_f, rec.trades_checked_units = f, traded
        rec.trades_checked_t = now
        if traded < f - POS_EPS:
            self.counters["rest_fill_unconfirmed"] = (
                self.counters.get("rest_fill_unconfirmed", 0) + 1)
            raw = (getattr(o, "raw", None) or {}).get("info") or {}
            entry = raw.get("order") if isinstance(raw.get("order"), dict) else raw
            sizes = (f" (origSz {entry.get('origSz')}, sz {entry.get('sz')}, "
                     f"status {raw.get('status')})"
                     if isinstance(entry, dict) and "origSz" in entry else "")
            self._log_once(f"rest_fill_unconfirmed_{rec.order_id}:{f:.8f}",
                           f"note: {rec.key} {rec.order_id} reads {f:g} of {rec.amount:g} "
                           f"{UNIT_LABEL} filled ({source}){sizes}, but {EXCHANGE_ID}'s trades "
                           f"show {traded:g} — booking only the trades (the venue resized "
                           f"the order; nothing was filled for the rest)")
        return max(min(f, traded), rec.ws_cum)

    def _drain_settling(self, now: float) -> None:
        """The final-state read a requote's cancel owes, done on the slow tick
        rather than between pricing a quote and placing its replacement (a
        Kraken Futures REST fetchOrder took ~2 s there, and the replacement
        went out priced off a tick that old). Books any fill the ws missed;
        an order still resting is cancelled again and kept; a transient read
        error keeps the record for the next tick."""
        for oid, (rec, reason) in list(self._settling.items()):
            if _no_order_id(oid):
                self._book(rec, source=reason)
                self._retire_rec(rec)
                continue
            try:
                o = self.venue.get_order(oid)
            except Exception as e:
                if _classify_order_error(e) == "gone":
                    self._book(rec, source=reason)
                    self._retire_rec(rec)
                else:
                    self._log_once(f"settling_{oid}",
                                   f"WARNING: final read of cancelled {rec.key} {oid} "
                                   f"failed ({reason}): {e} — will retry")
                continue
            self._last_msgs.pop(f"settling_{oid}", None)
            rec.rest_cum = max(rec.rest_cum, self._rest_filled_units(rec, o, reason))
            self._book(rec, source=reason)
            if _still_resting(o):
                self._log_once(f"settling_open_{oid}",
                               f"{rec.key} {oid} is still resting after its cancel "
                               f"({reason}) — cancelling it again")
                try:
                    self.venue.cancel(oid)
                except Exception:
                    pass
                continue
            self._last_msgs.pop(f"settling_open_{oid}", None)
            self._retire_rec(rec)

    def _poll_orders(self, now: float) -> None:
        """REST open-orders backstop: catches fills the ws missed, settles
        tracked orders that left the book (after a grace period, giving the
        ws stream time to deliver the fill first), and enforces the
        order-count rule by cancelling any open order on the contract the
        bot is not tracking (leaked by a crash, or placed manually)."""
        if not LIVE_TRADING:
            return
        if now - self._poll_t < ORDERS_SAFETY_POLL_S:
            return
        self._poll_t = now
        open_orders = {o.order_id: o for o in self.venue.open_orders()}
        for key in list(self.orders):
            rec = self.orders[key]
            o = open_orders.get(rec.order_id)
            if o is not None:
                rec.rest_cum = max(rec.rest_cum, self._rest_filled_units(rec, o, "poll"))
                self._book(rec, source="poll")
            elif now - max(rec.placed_t, rec.last_fill_t) >= SETTLE_GRACE_S:
                self._settle(key, cancel_first=False, reason="left the book")
        tracked = {rec.order_id for rec in self.orders.values()}
        for oid, o in open_orders.items():
            if oid in tracked:
                continue
            _log(f"cancelling untracked {SYMBOL_VENUE} order {oid} "
                 f"({o.side.value} {o.remaining}@{o.price}) — only the bot's "
                 f"1 buy + 1 sell may rest")
            t0 = time.perf_counter()
            try:
                self.venue.cancel(oid)
                self.counters["quotes_cancelled"] += 1
                self._bal_dirty = True
                self._order_event("cancel", key="untracked", side=o.side.value,
                                  order_id=oid, price=o.price, ms=self._ms_since(t0),
                                  result="ok", reason="untracked order")
            except Exception as e:
                self._order_event("cancel", key="untracked", side=o.side.value,
                                  order_id=oid, price=o.price, ms=self._ms_since(t0),
                                  result="failed", reason="untracked order", msg=str(e)[:300])
                _log(f"WARNING: cancel {oid} failed: {e}")

    def _settle(self, key: str, cancel_first: bool, reason: str,
                defer_read: bool = False) -> None:
        """Cancel (optionally) + fetch the final state of a tracked order and
        book any fill delta. On a TRANSIENT venue error the order stays tracked
        so the next pass retries — a fill can never be silently lost.

        An id the venue does not have is not transient. ccxt raises
        ``OrderNotFound`` for it (krakenfutures: "fetchOrder could not find
        order id ..."), and no later call can succeed, so the record is booked
        from what is already known and dropped. Retrying it is the storm this
        guards against: the read sits on the housekeeping path, so a dead id
        was logging and re-requesting many times a second for as long as the
        bot ran. Own fills arrive over the websocket and are booked there, so
        dropping the record loses no fill.

        ``defer_read`` (the quote pass's cancels): once the cancel is
        accepted, the record moves to the settling pool and the final-state
        read waits for the slow tick (:meth:`_drain_settling`), so the
        replacement is not held behind a REST round trip. Where the cancel's
        own answer states the final filled amount (the FIX gateway's
        ExecutionReport: ``Venue.cancel_final``), the order is settled from
        it there and then, with no read at all. A cancel that fails takes
        the synchronous path below as before."""
        rec = self.orders.get(key)
        if rec is None:
            return
        if _no_order_id(rec.order_id):
            # no id to cancel or read: book what is known and drop it. A
            # real order behind it is untracked from here: the order poll
            # cancels it, and the reconciler's parity check (venue position
            # vs MT5) hedges anything it filled
            _log(f"settle {key} ({reason}): the record has no order id — booking "
                 f"what is known and dropping it")
            try:
                self._book(rec, source=reason)
            except Exception as be:          # accounting must not strand the record
                _log(f"WARNING: booking {key} while dropping it failed: {be}")
            self._drop_rec(key)
            self._bal_dirty = True
            return
        try:
            cancel_failed = False
            final = None
            if cancel_first:
                ev = {"key": key, "side": rec.side, "purpose": rec.purpose,
                      "order_id": rec.order_id, "price": rec.price, "amount": rec.amount,
                      "reason": reason}
                t0 = time.perf_counter()
                try:
                    if defer_read:
                        final = self.venue.cancel_final(rec.order_id)
                    else:
                        self.venue.cancel(rec.order_id)
                    self.counters["quotes_cancelled"] += 1
                except Exception as e:  # keep going: the order may already be gone
                    self._order_event("cancel", **ev, ms=self._ms_since(t0),
                                      result="failed", msg=str(e)[:300])
                    _log(f"cancel {rec.order_id} failed ({e}); settling anyway")
                    cancel_failed = True
                else:
                    self._order_event("cancel", **ev, ms=self._ms_since(t0), result="ok",
                                      filled=(None if final is None
                                              else float(final.filled or 0.0)))
                    # no _bal_dirty on these paths: the cancel only FREES
                    # margin, so the cached head-room errs safe, and marking
                    # it dirty would put a REST margin read in front of the
                    # replacement — the delay this path exists to remove
                    if final is not None:
                        rec.rest_cum = max(rec.rest_cum,
                                           self._rest_filled_units(rec, final, reason))
                        self._book(rec, source=reason)
                        self._release_entry_margin(rec)   # what is left unfilled
                        self._drop_rec(key)
                        self.counters["cancels_final"] = self.counters.get("cancels_final", 0) + 1
                        return
                    if defer_read:
                        self.orders.pop(key, None)
                        self._settling[rec.order_id] = (rec, reason)
                        self._release_entry_margin(rec)
                        self._persist_position()
                        return
            o = self.venue.get_order(rec.order_id)
            rec.rest_cum = max(rec.rest_cum, self._rest_filled_units(rec, o, reason))
            self._book(rec, source=reason)
            if cancel_failed and _still_resting(o):
                # The cancel did NOT take and the order is still live on the
                # book. Dropping the record here is how one stale quote
                # becomes two: untracked, it keeps its place in the queue
                # while the next quote is placed BESIDE it rather than
                # instead of it, and every requote after that adds another.
                # Keep the record and cancel it again next pass — a level
                # that stops quoting is a fault; a level that multiplies its
                # resting orders is a loss.
                self._log_once(f"settle_open_{key}",
                               f"{key} {rec.order_id} is still resting after a failed "
                               f"cancel ({reason}) — keeping it tracked and retrying "
                               f"rather than leaving it loose on the book")
                self._bal_dirty = True
                return
            self._drop_rec(key)
            self._bal_dirty = True   # the cancel freed order margin
        except Exception as e:
            if _classify_order_error(e) == "gone":
                _log(f"settle {key} {rec.order_id} ({reason}): the venue has no "
                     f"such order — booking what is known and dropping it")
                try:
                    self._book(rec, source=reason)
                except Exception as be:      # accounting must not strand the record
                    _log(f"WARNING: booking {key} while dropping it failed: {be}")
                self._drop_rec(key)
                self._bal_dirty = True
                return
            _log(f"WARNING: settle {key} {rec.order_id} failed ({reason}): {e} — will retry")

    def _retire_all_quotes(self, reason: str) -> None:
        if self.orders:
            self._log_once("retire", f"cancelling resting quotes: {reason}")
            for key in list(self.orders):
                self._settle(key, cancel_first=True, reason=reason)
        self.intents = {}

    # ── the MT5 quote in VENUE terms (HEDGE_RATIO) ───────────────────────────
    # k x the raw quote: what one venue unit's hedge is worth. The spread,
    # every order price, the basis and the MT5 risk ledger use these; the raw
    # xau_* are what is displayed and reported. None while there is no quote.
    # With PRICE_REFERENCE = 'ibkr' they are the IBKR reference instead
    # (:meth:`_ref_quote`); the MT5 risk ledger and every hedge-side use read
    # the MT5 quote itself (``mt5_mid_k``), whatever prices the quotes.
    @property
    def ref_bid(self) -> Optional[float]:
        if PRICE_REFERENCE == "mt5":
            return None if self.xau_bid is None else HEDGE_RATIO * self.xau_bid
        q = self._ref_quote(self.xau_bid, self.xau_ask)
        return None if q is None else HEDGE_RATIO * q[0]

    @property
    def ref_ask(self) -> Optional[float]:
        if PRICE_REFERENCE == "mt5":
            return None if self.xau_ask is None else HEDGE_RATIO * self.xau_ask
        q = self._ref_quote(self.xau_bid, self.xau_ask)
        return None if q is None else HEDGE_RATIO * q[1]

    @property
    def ref_mid(self) -> Optional[float]:
        if PRICE_REFERENCE == "mt5":
            return None if self.xau_mid is None else HEDGE_RATIO * self.xau_mid
        q = self._ref_quote(self.xau_bid, self.xau_ask)
        return None if q is None else HEDGE_RATIO * (q[0] + q[1]) / 2.0

    @property
    def mt5_mid_k(self) -> Optional[float]:
        """k x the MT5 mid: the hedge's own mark, never the reference."""
        return None if self.xau_mid is None else HEDGE_RATIO * self.xau_mid

    def _ref_quote(self, mt5_bid: Optional[float],
                   mt5_ask: Optional[float]) -> Optional[tuple]:
        """``(bid, ask)`` in MT5 price terms (before k) the quotes are priced
        off: the MT5 quote itself, or (PRICE_REFERENCE 'ibkr') the IBKR mid
        put in MT5 terms by the measured offset, with the MT5 half spread
        added back side-aware. None while either part is unknown."""
        if mt5_bid is None or mt5_ask is None:
            return None
        if PRICE_REFERENCE == "mt5":
            return mt5_bid, mt5_ask
        if self.ref_src_mid is None or self.ref_offset is None:
            return None
        half = (float(mt5_ask) - float(mt5_bid)) / 2.0
        mid = self.ref_src_mid + self.ref_offset
        return mid - half, mid + half

    def _update_ref(self, now: float, sample: bool = True) -> None:
        """Read the IBKR reference quote from its lease's cache and, with
        ``sample`` (the loop, MT5 session open), add one (MT5 mid - IBKR mid)
        sample a second to the offset window; the offset is that window's
        median once it spans REF_OFFSET_MIN_S."""
        f = self.ref_feed
        if f is None:
            return
        tk = f.get_ticker()
        if tk is None or tk.bid is None or tk.ask is None:
            return
        self.ref_src_bid, self.ref_src_ask = float(tk.bid), float(tk.ask)
        self.ref_src_mid = (self.ref_src_bid + self.ref_src_ask) / 2.0
        if not sample or self.xau_mid is None or f.ticker_age_s > REF_STALE_S:
            return
        if now - self._ref_sample_t < 1.0:
            return
        self._ref_sample_t = now
        if "_ref_offsets" not in self.__dict__:
            self._ref_offsets = deque()
        self._ref_offsets.append((now, float(self.xau_mid) - self.ref_src_mid))
        while self._ref_offsets and self._ref_offsets[0][0] < now - REF_OFFSET_WINDOW_S:
            self._ref_offsets.popleft()
        span = now - self._ref_offsets[0][0]
        if self.ref_offset is not None or span >= REF_OFFSET_MIN_S:
            self.ref_offset = _median(x[1] for x in self._ref_offsets)
        if now - self.__dict__.get("_ref_saved_t", 0.0) >= REF_OFFSETS_SAVE_S:
            self._ref_saved_t = now
            self._save_ref_offsets()

    def _ref_identity(self) -> dict:
        """What the saved samples are FOR: another reference, hedge symbol,
        inversion or hedge ratio measures another offset."""
        return {"source": PRICE_REFERENCE, "ref_symbol": REF_SYMBOL,
                "mt5_symbol": SYMBOL_MT5, "inverse": bool(REF_INVERSE)}

    def _save_ref_offsets(self) -> None:
        try:
            _atomic_write(REF_OFFSETS_FILE, {**self._ref_identity(),
                                             "samples": [[round(t, 3), o] for t, o
                                                         in self._ref_offsets]},
                          indent=None)
        except Exception as e:                              # noqa: BLE001
            self._log_once("ref_offsets_save", f"price reference: offset samples not "
                                               f"saved ({e})")

    def _load_ref_offsets(self, now: Optional[float] = None) -> int:
        """At start: the samples saved within the last REF_OFFSET_WINDOW_S
        for this same reference (2026-12-01) — a restart quotes at once
        instead of measuring the offset again. The offset is taken only when
        they span REF_OFFSET_MIN_S, as when measured live. Returns how many
        were reloaded."""
        now = time.time() if now is None else now
        try:
            d = json.loads(REF_OFFSETS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(d, dict) or any(d.get(k) != v
                                          for k, v in self._ref_identity().items()):
            return 0
        keep = deque()
        for row in d.get("samples") or ():
            try:
                t, o = float(row[0]), float(row[1])
            except (TypeError, ValueError, IndexError):
                continue
            if now - REF_OFFSET_WINDOW_S <= t <= now:
                keep.append((t, o))
        if not keep:
            return 0
        self._ref_offsets = keep
        if keep[-1][0] - keep[0][0] >= REF_OFFSET_MIN_S:      # the samples' own span
            self.ref_offset = _median(o for _t, o in keep)
        return len(keep)

    def _connect_ref(self) -> None:
        self._connect_ref_lease()
        n = self._load_ref_offsets()
        if n:
            offs = self._ref_offsets
            span = offs[-1][0] - offs[0][0]
            _log(f"price reference: {n} offset sample(s) of the last "
                 f"{REF_OFFSET_WINDOW_S:g} s reloaded ({span:.0f} s span)"
                 + (f" — offset {self.ref_offset:+.6g}, quoting without a new warm-up"
                    if self.ref_offset is not None else
                    f" — measuring on until {REF_OFFSET_MIN_S:g} s"))

    def _connect_ref_lease(self) -> None:
        """PRICE_REFERENCE 'ibkr': a READ-ONLY lease on the venue's own
        gateway for REF_SYMBOL - it places nothing and never clashes with
        the bot's own lease; its ticker pushes wake the loop like the
        venue's. 'databento': a read-only lease on the Databento gateway
        (REF_GATEWAY_PORT) streaming REF_SYMBOL, inverted with REF_INVERSE."""
        if PRICE_REFERENCE == "databento":
            self._connect_databento_ref()
            return
        if EXCHANGE_ID != "ibkr":
            raise RuntimeError(f"PRICE_REFERENCE = 'ibkr' needs an IBKR venue (EXCHANGE_ID "
                               f"'ibkr', the reference comes from its gateway) - this "
                               f"project trades {EXCHANGE_ID!r}")
        if not REF_SYMBOL:
            raise RuntimeError("PRICE_REFERENCE = 'ibkr' needs REF_SYMBOL (e.g. 'XAUUSD/USD')")
        cls = self.venue._client_class()
        kw: dict = {}
        if getattr(cls, "NEEDS_EXCHANGE_ID", False):
            kw["exchange_id"] = EXCHANGE_ID
        kw.update({**VENUE_CLIENT_OPTIONS,
                   "client_name": f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}_ref",
                   "symbol": REF_SYMBOL, "readonly": True, "log": _log})
        self.ref_client = cls(**kw)
        try:
            self.ref_client.connect()
        except RuntimeError as e:
            raise RuntimeError(f"PRICE_REFERENCE = 'ibkr': {e} - add it to the IBKR gateway's "
                               f"contracts (XAUUSD SMART USD CMDTY) and restart the "
                               f"gateway") from e
        self.ref_feed = self.ref_client.make_feed(on_fill=lambda _t: None,
                                                  on_ticker=self._wake.set)
        _log(f"PRICE REFERENCE (experimental): quotes priced off IBKR {REF_SYMBOL} + the "
             f"measured offset to {SYMBOL_MT5} (rolling median, {REF_OFFSET_WINDOW_S:g} s) "
             f"+ the MT5 half spread; hedges stay on MT5. No quotes until "
             f"{REF_OFFSET_MIN_S:g} s of offset are measured, nor while the reference "
             f"is down or unchanged >{REF_STALE_S:g} s")

    def _connect_databento_ref(self) -> None:
        if not REF_SYMBOL:
            raise RuntimeError("PRICE_REFERENCE = 'databento' needs REF_SYMBOL (the Databento "
                               "symbol, e.g. '6EH7')")
        from atjte.engines.arb.ref_feed import DatabentoRefFeed
        feed = DatabentoRefFeed(REF_SYMBOL, port=REF_GATEWAY_PORT, inverse=REF_INVERSE,
                                client=f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}_ref",
                                on_ticker=self._wake.set, log=_log)
        feed.connect()            # in the background: a gateway not up yet is waited for
        self.ref_client = self.ref_feed = feed
        _log(f"PRICE REFERENCE (experimental): quotes priced off Databento {REF_SYMBOL}"
             + (" inverted (1 / price)" if REF_INVERSE else "")
             + f" from the Databento gateway on port {REF_GATEWAY_PORT} + the measured "
             f"offset to {SYMBOL_MT5} (rolling median, {REF_OFFSET_WINDOW_S:g} s) + the "
             f"hedge half spread; hedges stay on {SYMBOL_MT5}. No quotes until "
             f"{REF_OFFSET_MIN_S:g} s of offset are measured, nor while the reference is "
             f"down or unchanged >{REF_STALE_S:g} s")

    def _ref_gate(self) -> Optional[str]:
        """Why the IBKR price reference is unfit to quote on (None = fit).
        Down or stale means quotes DOWN - never a silent switch to MT5."""
        f = self.ref_feed
        if f is None:
            return f"price reference {REF_SYMBOL} not connected"
        if f.get_ticker() is None:
            return (f"price reference: no {REF_SYMBOL} ticker yet"
                    + (f" ({f.ticker_error})" if f.ticker_error else ""))
        if not f.public_ok:
            return f"price reference {REF_SYMBOL} feed down - {f.public_reason}"
        if f.ticker_age_s > REF_STALE_S:
            return (f"price reference {REF_SYMBOL} unchanged for >{REF_STALE_S:g}s "
                    f"(REF_STALE_S)")
        if self.ref_offset is None:
            offs = self.__dict__.get("_ref_offsets") or ()
            span = offs[-1][0] - offs[0][0] if offs else 0.0
            return (f"price reference: measuring the {REF_SYMBOL} -> {SYMBOL_MT5} offset "
                    f"({span:.0f} of {REF_OFFSET_MIN_S:g} s)")
        return None

    @property
    def mt5_contract_size(self) -> float:
        """The broker's MT5 units per lot (``contract_size`` is in venue
        units) — what the report and the MT5 deal volumes are in."""
        broker = getattr(self, "_broker_contract", None)
        if broker is not None:
            return broker
        return round(self.contract_size * HEDGE_RATIO * getattr(self, "fx_rate", 1.0), 10)

    # ── the control panel's lease ────────────────────────────────────────────
    def _panel_lease_lapsed(self, now: float) -> Optional[float]:
        """Seconds since the panel's last heartbeat when that is past
        ``PANEL_LEASE_S`` — the bot then exits — else None. Only a bot the
        panel STARTED watches (``ATJ_PANEL_HEARTBEAT``); the lease counts
        from this bot's own start too, so a missing file is judged only
        after a full lease. Read at most every ``PANEL_LEASE_POLL_S``; an
        unreadable file is a missing beat, never an exception."""
        if PANEL_HEARTBEAT_FILE is None or PANEL_LEASE_S is None:
            return None
        if now - getattr(self, "_panel_poll_t", 0.0) < PANEL_LEASE_POLL_S:
            return None
        self._panel_poll_t = now
        seen = getattr(self, "_panel_seen_t", None)
        if seen is None:
            seen = self._panel_seen_t = now          # the lease runs from start
        try:
            beat = float(json.loads(PANEL_HEARTBEAT_FILE.read_text(encoding="utf-8"))["ts"])
        except (OSError, ValueError, KeyError, TypeError):
            beat = None
        if beat is not None and beat > seen:
            seen = self._panel_seen_t = beat
        self.panel_heartbeat_age_s = now - seen
        return self.panel_heartbeat_age_s if self.panel_heartbeat_age_s > PANEL_LEASE_S else None

    # -- hedge gates vs the MT5 lot -------------------------------------------
    def _resolve_hedge_threshold(self) -> None:
        """HEDGE_THRESHOLD_UNITS / RECONCILE_TOLERANCE_UNITS None: one MT5
        min lot in venue units (the lot specs are loaded) — the smallest
        hedge the broker takes. A value in the settings is used as written.

        A derived gate is remembered (``_lot_gates``) and follows the lot:
        :meth:`_rederive_lot_gates` re-sizes it when FX_CONVERSION_SYMBOL
        moves the venue units one lot hedges. Rounded to 8 places, the
        rounding every gap it is compared with gets, so a gap of exactly one
        min lot clears it (xyz:JP225 2026-10-19: a 1-lot MT5 book against a
        flat venue read 0.00631536 < 0.006315364 and was never closed)."""
        global HEDGE_THRESHOLD_UNITS, RECONCILE_TOLERANCE_UNITS
        global POSITION_RECONCILE_TOLERANCE_UNITS
        lot_units = round(self.volume_min * self.contract_size, 8)
        # HEDGE_ROUND_FRACTION < 1 hedges a gap from that share of a lot: the
        # gates derived from the lot open there too, or they would hold back
        # the very gap the rounding sends (and the reconciler call it parity)
        gate_units = round(lot_units * HEDGE_ROUND_FRACTION, 8)
        share = ("one" if HEDGE_ROUND_FRACTION >= 1.0
                 else f"{HEDGE_ROUND_FRACTION:g} of a (HEDGE_ROUND_FRACTION)")
        self._lot_gates = set()
        if HEDGE_THRESHOLD_UNITS is None:
            HEDGE_THRESHOLD_UNITS = gate_units
            self._lot_gates.add("HEDGE_THRESHOLD_UNITS")
            self.hedge_threshold_from = "mt5_min_lot"
            _log(f"hedge threshold: {share} {SYMBOL_MT5} min lot ({self.volume_min:g} lot) = "
                 f"{HEDGE_THRESHOLD_UNITS:g} {UNIT_LABEL} (HEDGE_THRESHOLD_UNITS None)")
        if RECONCILE_TOLERANCE_UNITS is None:
            RECONCILE_TOLERANCE_UNITS = gate_units
            self._lot_gates.add("RECONCILE_TOLERANCE_UNITS")
            _log(f"reconcile tolerance: {share} {SYMBOL_MT5} min lot = "
                 f"{RECONCILE_TOLERANCE_UNITS:g} {UNIT_LABEL} (RECONCILE_TOLERANCE_UNITS None)")
        if HEDGE_ROUND_FRACTION < 1.0:
            for name, value in (("HEDGE_THRESHOLD_UNITS", HEDGE_THRESHOLD_UNITS),
                                ("RECONCILE_TOLERANCE_UNITS", RECONCILE_TOLERANCE_UNITS)):
                if name not in self._lot_gates and value > gate_units + 1e-9:
                    _log(f"WARNING: {name}={value:g} {UNIT_LABEL} is above "
                         f"HEDGE_ROUND_FRACTION {HEDGE_ROUND_FRACTION:g} of a min lot "
                         f"({gate_units:g} {UNIT_LABEL}): a gap between the two is not "
                         f"rounded up" + (" by this check" if name.startswith("RECONCILE")
                                          else "") + f" — set {name} = None to follow it")
        if HEDGE_ROUND_FRACTION < 1.0:
            _log(f"hedge rounding: a leftover of {HEDGE_ROUND_FRACTION:g} of a "
                 f"{SYMBOL_MT5} lot step or more is hedged as a whole step "
                 f"(HEDGE_ROUND_FRACTION)")
        if POSITION_RECONCILE_TOLERANCE_UNITS is None:
            POSITION_RECONCILE_TOLERANCE_UNITS = lot_units / 2.0
            self._lot_gates.add("POSITION_RECONCILE_TOLERANCE_UNITS")
            _log(f"position reconcile tolerance: half a {SYMBOL_MT5} min lot = "
                 f"{POSITION_RECONCILE_TOLERANCE_UNITS:g} {UNIT_LABEL} "
                 f"(POSITION_RECONCILE_TOLERANCE_UNITS None)")

    def _rederive_lot_gates(self) -> None:
        """The gates :meth:`_resolve_hedge_threshold` derived from the lot,
        re-sized to the CURRENT lot (an FX re-size moved it). Frozen at the
        start-up rate, a USDJPY that rose made one lot worth less than the
        gate: a whole-lot gap read 'under one lot' and was carried for good
        (xyz:JP225 2026-10-19, threshold 0.00632039 from 158.218, one lot
        0.00631536 at 158.344). Settings written as values are left alone."""
        global HEDGE_THRESHOLD_UNITS, RECONCILE_TOLERANCE_UNITS
        global POSITION_RECONCILE_TOLERANCE_UNITS
        gates = getattr(self, "_lot_gates", set())
        if not gates:
            return
        lot_units = round(self.volume_min * self.contract_size, 8)
        gate_units = round(lot_units * HEDGE_ROUND_FRACTION, 8)
        if "HEDGE_THRESHOLD_UNITS" in gates:
            HEDGE_THRESHOLD_UNITS = gate_units
            if self.hedger is not None:
                self.hedger.threshold_units = gate_units
        if "RECONCILE_TOLERANCE_UNITS" in gates:
            RECONCILE_TOLERANCE_UNITS = gate_units
        if "POSITION_RECONCILE_TOLERANCE_UNITS" in gates:
            POSITION_RECONCILE_TOLERANCE_UNITS = lot_units / 2.0
        self.mt5_min_lot_units = self.volume_min * self.contract_size

    def _check_hedge_thresholds(self, min_lot_units: float) -> None:
        """WARN (log + the report's ``market.hedge_gate_warnings``) when
        HEDGE_THRESHOLD_UNITS or RECONCILE_TOLERANCE_UNITS is worth more than
        HEDGE_GATE_MAX_LOTS broker min lots (see :func:`hedge_gate_verdict`).
        The bot starts either way: the operator decides — the panel's Save
        pop-up shows the same warning."""
        unit_value = None
        try:
            t = self.mt5.get_ticker(SYMBOL_MT5)
            if t is not None and t.bid and t.ask:
                unit_value = HEDGE_RATIO * (t.bid + t.ask) / 2.0
        except Exception:                                   # noqa: BLE001
            pass                                            # the refusal stands without it
        self.mt5_min_lot_units = min_lot_units
        self.hedge_gate_warnings = []
        for name, value in (("HEDGE_THRESHOLD_UNITS", HEDGE_THRESHOLD_UNITS),
                            ("RECONCILE_TOLERANCE_UNITS", RECONCILE_TOLERANCE_UNITS),
                            ("POSITION_RECONCILE_TOLERANCE_UNITS",
                             POSITION_RECONCILE_TOLERANCE_UNITS)):
            msg = hedge_gate_verdict(name, value, min_lot_units, unit_value,
                                     UNIT_LABEL, self.venue.quote or "",
                                     venue_step_units=getattr(self.venue, "amount_step",
                                                              None))
            if msg:
                self.hedge_gate_warnings.append(msg)
                _log("WARNING: " + msg)

    # -- quote-currency conversion (FX_CONVERSION_SYMBOL) --------------------
    def _setup_fx(self, specs: dict) -> None:
        """Startup GUARD on the legs' quote currencies, then the first rate.

        Refuses to start when the currencies differ with no
        ``FX_CONVERSION_SYMBOL`` (the hedge would be sized unit for unit
        across currencies: JP225 ~1/158 of the exposure) or match with one
        set (scaled by a rate that does not apply), and when the pair does
        not convert venue -> MT5 currency or has no H1 bar to read."""
        venue_ccy = self.venue.quote or ""
        mt5_ccy = str(((specs.get("raw") or {}).get("currency_profit")) or "")
        err = _fx.startup_verdict(venue_ccy, mt5_ccy, FX_CONVERSION_SYMBOL)
        if err:
            raise RuntimeError(f"quote currency: {err} -- refusing to start")
        if not FX_CONVERSION_SYMBOL:
            return
        fx_raw = self.mt5.get_symbol_specs(FX_CONVERSION_SYMBOL).get("raw") or {}
        try:
            self._fx_orient = _fx.orientation(venue_ccy, mt5_ccy,
                                              fx_raw.get("currency_base", ""),
                                              fx_raw.get("currency_profit", ""))
        except ValueError as e:
            raise RuntimeError(f"FX_CONVERSION_SYMBOL = {FX_CONVERSION_SYMBOL!r}: {e} "
                               f"-- refusing to start") from None
        rate = _fx.factor(self.mt5.bar_open(FX_CONVERSION_SYMBOL, "H1"), self._fx_orient)
        if rate is None:
            raise RuntimeError(f"FX_CONVERSION_SYMBOL = {FX_CONVERSION_SYMBOL!r} has no H1 "
                               f"bar on the terminal -- the hedge cannot be sized; "
                               f"refusing to start")
        self.fx_rate, self._fx_t = rate, time.time()
        v, m = _fx.norm_ccy(venue_ccy), _fx.norm_ccy(mt5_ccy)
        _log(f"WARNING -- CROSS-CURRENCY LEGS: {SYMBOL_VENUE} is quoted in {v}, "
             f"{SYMBOL_MT5} in {m}. The hedge is sized by VALUE at "
             f"{FX_CONVERSION_SYMBOL} = {rate:g} ({m} per {v}, this hour's H1 open): "
             f"{HEDGE_RATIO * rate:g} MT5 units per venue unit, re-sized once an hour. "
             f"Between re-sizings the hedge carries {FX_CONVERSION_SYMBOL} exposure, "
             f"and the MT5 leg's PnL moves with it")

    # -- the FITTED hedge ratio (HEDGE_RATIO_FIT_SYMBOL) ------------------------
    @staticmethod
    def _ratio_fit_due(ts: float) -> float:
        """The first scheduled fit moment (HEDGE_RATIO_FIT_UTC) after ``ts``."""
        day0 = ts - ts % 86400.0
        due = day0 + HEDGE_RATIO_FIT_MIN * 60.0
        return due if due > ts else due + 86400.0

    def _fit_ratio_now(self, now: float) -> Optional[dict]:
        """k = the through-origin regression of HEDGE_RATIO_FIT_SYMBOL's closes
        on SYMBOL_MT5's, the last HEDGE_RATIO_FIT_DAYS of the hedge gateway's
        bars. None = too few joined bars. Raises when a read fails."""
        frm = datetime.fromtimestamp(now - HEDGE_RATIO_FIT_DAYS * 86400.0, tz=timezone.utc)
        to = datetime.fromtimestamp(now, tz=timezone.utc)
        y = self.mt5.rates(HEDGE_RATIO_FIT_SYMBOL, frm, to, HEDGE_RATIO_FIT_TIMEFRAME)
        x = self.mt5.rates(SYMBOL_MT5, frm, to, HEDGE_RATIO_FIT_TIMEFRAME)
        fit = _ratio.fit_through_origin(y, x, HEDGE_RATIO_FIT_MIN_BARS)
        if fit is None:
            self.ratio_fit_note = (f"{len(y or ())} {HEDGE_RATIO_FIT_SYMBOL} / "
                                   f"{len(x or ())} {SYMBOL_MT5} bars: fewer than "
                                   f"{HEDGE_RATIO_FIT_MIN_BARS} joined")
            return None
        fit.update(ts=now, y=HEDGE_RATIO_FIT_SYMBOL, x=SYMBOL_MT5,
                   timeframe=HEDGE_RATIO_FIT_TIMEFRAME, days=HEDGE_RATIO_FIT_DAYS)
        return fit

    def _setup_ratio_fit(self) -> None:
        """At start: the k of this fit period (reused from ratio_fit.json when
        no scheduled fit has passed since it), else a fresh fit. No fit =
        refusing to start; a fit too far from the last one too (a bad bar, a
        split -- delete ratio_fit.json to take it)."""
        self.ratio_fit = None
        self.ratio_fit_note = None
        self._ratio_job = None
        self._ratio_retry_t = 0.0
        if not HEDGE_RATIO_FIT_SYMBOL:
            return
        now = time.time()
        try:
            saved = json.loads(RATIO_FIT_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None
        same = (isinstance(saved, dict) and saved.get("y") == HEDGE_RATIO_FIT_SYMBOL
                and saved.get("x") == SYMBOL_MT5
                and saved.get("timeframe") == HEDGE_RATIO_FIT_TIMEFRAME
                and float(saved.get("days") or 0) == HEDGE_RATIO_FIT_DAYS
                and float(saved.get("k") or 0) > 0)
        if same and now < self._ratio_fit_due(float(saved.get("ts") or 0)):
            self._apply_ratio_fit(saved, startup=True, how="reused from ratio_fit.json")
            return
        fit = self._fit_ratio_now(now)
        if fit is None:
            raise RuntimeError(f"HEDGE_RATIO_FIT_SYMBOL: no fit ({self.ratio_fit_note}) "
                               f"-- refusing to start")
        if same and not _ratio.fit_change_ok(fit["k"], saved["k"], HEDGE_RATIO_FIT_MAX_CHANGE):
            raise RuntimeError(f"HEDGE_RATIO_FIT_SYMBOL: the fit k {fit['k']:.6g} is more than "
                               f"{float(HEDGE_RATIO_FIT_MAX_CHANGE) * 100:g}% from the last one "
                               f"{float(saved['k']):.6g} -- refusing to start (a bad bar, a "
                               f"split?). Delete {RATIO_FIT_FILE.name} to take it.")
        self._apply_ratio_fit(fit, startup=True, how="fitted")

    def _apply_ratio_fit(self, fit: dict, startup: bool, how: str) -> None:
        """Make ``fit["k"]`` the running HEDGE_RATIO. At start that is all
        (nothing is sized yet); later it re-sizes the hedge like an FX
        re-size: the venue-units-per-lot factor moves and the parity check
        hedges the gap once."""
        global HEDGE_RATIO
        old = HEDGE_RATIO
        HEDGE_RATIO = float(fit["k"])
        self.ratio_fit = {k: (round(v, 8) if isinstance(v, float) else v)
                          for k, v in fit.items()}
        self.ratio_fit_note = None
        try:
            tmp = RATIO_FIT_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.ratio_fit), encoding="utf-8")
            os.replace(tmp, RATIO_FIT_FILE)
        except OSError as e:
            _log(f"WARNING: {RATIO_FIT_FILE.name} not written ({type(e).__name__}: {e})")
        rel = fit.get("rel_rmse")
        _log(f"hedge ratio {how}: k = {HEDGE_RATIO:.6g} {SYMBOL_MT5} per venue unit "
             f"({fit.get('y')} = k x {fit.get('x')}, {fit.get('n')} "
             f"{fit.get('timeframe')} bars over {float(fit.get('days') or 0):g} d, through "
             f"the origin; rmse {float(fit.get('rmse') or 0):.4g}"
             + (f" = {rel * 100:.3f}%" if rel else "") + ")"
             + ("" if startup else f"; was {old:.6g} -- the parity check re-sizes the hedge"))
        if startup:
            return
        self.contract_size = self._broker_contract / (HEDGE_RATIO * self.fx_rate)
        if self.hedger is not None:
            self.hedger.contract_size = self.contract_size
        self._rederive_lot_gates()
        self._hedge_dirty = True

    def _refresh_ratio_fit(self, now: float) -> None:
        """Once a day at HEDGE_RATIO_FIT_UTC: fit again in a background thread
        (TWS history takes seconds; the loop must not wait), and take the
        result on a later pass. A failed fit keeps the k and retries in 10 min;
        a fit too far from the running k is not taken (retried in an hour)."""
        if not HEDGE_RATIO_FIT_SYMBOL or self.ratio_fit is None:
            return
        job = self._ratio_job
        if job is not None:
            if job["thread"].is_alive():
                return
            self._ratio_job = None
            fit, err = job.get("fit"), job.get("error")
            if fit is None:
                self._ratio_retry_t = now + 600.0
                self.ratio_fit_note = err or self.ratio_fit_note
                _log(f"WARNING: hedge ratio re-fit failed ({self.ratio_fit_note}) -- "
                     f"k stays {HEDGE_RATIO:.6g}, retry in 10 min")
                return
            if not _ratio.fit_change_ok(fit["k"], HEDGE_RATIO, HEDGE_RATIO_FIT_MAX_CHANGE):
                self._ratio_retry_t = now + 3600.0
                self.ratio_fit_note = (f"re-fit k {fit['k']:.6g} is more than "
                                       f"{float(HEDGE_RATIO_FIT_MAX_CHANGE) * 100:g}% from "
                                       f"{HEDGE_RATIO:.6g} -- not taken")
                _log("WARNING: hedge ratio " + self.ratio_fit_note)
                return
            self._apply_ratio_fit(fit, startup=False, how="re-fitted")
            return
        if (now < self._ratio_fit_due(float(self.ratio_fit.get("ts") or 0))
                or now < self._ratio_retry_t):
            return
        job = {}

        def work() -> None:
            try:
                job["fit"] = self._fit_ratio_now(now)
                if job["fit"] is None:
                    job["error"] = self.ratio_fit_note
            except Exception as e:                          # noqa: BLE001
                job["error"] = f"{type(e).__name__}: {e}"

        job["thread"] = threading.Thread(target=work, name="ratio-fit", daemon=True)
        self._ratio_job = job
        job["thread"].start()

    def _refresh_fx(self, now: float) -> None:
        """Once a minute look at the H1 open; on a NEW hour's rate re-size
        the hedge to it: the venue-units-per-lot factor moves, the parity
        check sees the value gap and hedges it once (if it clears
        HEDGE_THRESHOLD_UNITS). No rate: keep the last one (at most an hour
        old) and say so once."""
        if not FX_CONVERSION_SYMBOL or now - self._fx_t < FX_POLL_S:
            return
        self._fx_t = now
        rate = _fx.factor(self.mt5.bar_open(FX_CONVERSION_SYMBOL, "H1"), self._fx_orient)
        if rate is None:
            self._log_once("fx_rate", f"WARNING: {FX_CONVERSION_SYMBOL} H1 open unavailable "
                                      f"-- the hedge stays sized at {self.fx_rate:g}")
            return
        self._last_msgs.pop("fx_rate", None)
        if abs(rate - self.fx_rate) < 1e-12:
            return
        old = self.fx_rate
        self.fx_rate = rate
        self.contract_size = self._broker_contract / (HEDGE_RATIO * rate)
        if self.hedger is not None:
            self.hedger.contract_size = self.contract_size
        self._rederive_lot_gates()
        _log(f"{FX_CONVERSION_SYMBOL} hourly rate {old:g} -> {rate:g}: the hedge is now "
             f"{HEDGE_RATIO * rate:g} MT5 units per venue unit -- the parity check re-sizes it")
        self._hedge_dirty = True

    #: how often an inverse hedge's size per contract is re-read, and the
    #: move (fraction) that re-sizes it
    LOT_UNITS_POLL_S = 60.0
    LOT_UNITS_MOVE = 0.002

    def _refresh_lot_units(self, now: float) -> None:
        """An INVERSE hedge: once a minute re-read what one contract hedges
        (``units_per_lot``, M x p**2); a move past LOT_UNITS_MOVE re-sizes
        the hedge as an FX re-size does — the parity check then hedges the
        value gap once it clears HEDGE_THRESHOLD_UNITS."""
        upl_fn = getattr(self.mt5, "units_per_lot", None)
        if not callable(upl_fn) or now - getattr(self, "_lot_units_t", 0.0) < self.LOT_UNITS_POLL_S:
            return
        self._lot_units_t = now
        try:
            upl = upl_fn(SYMBOL_MT5)
        except Exception as e:                              # noqa: BLE001
            self._log_once("lot_units", f"WARNING: {SYMBOL_MT5} size per contract unread "
                                        f"({type(e).__name__}: {e}) -- kept at "
                                        f"{self.contract_size:.4g} venue units")
            return
        if not upl or upl <= 0:
            return
        self._last_msgs.pop("lot_units", None)
        old = self._broker_contract
        if old and abs(upl - old) / old < self.LOT_UNITS_MOVE:
            return
        self._broker_contract = float(upl)
        self.contract_size = self._broker_contract / (HEDGE_RATIO * self.fx_rate)
        if self.hedger is not None:
            self.hedger.contract_size = self.contract_size
        self._rederive_lot_gates()
        _log(f"{SYMBOL_MT5}: one contract now hedges {self.contract_size:.4g} venue units "
             f"(was {old / (HEDGE_RATIO * self.fx_rate):.4g}) -- the parity check re-sizes it")
        self._hedge_dirty = True

    # ── hedging (MT5 leg) ────────────────────────────────────────────────────
    def _read_mt5_net_units(self) -> float:
        """The magic-tagged MT5 net in VENUE units (lots x contract / k),
        so parity is simply venue position + this = 0. A PAPER run reads
        its paper book's hedge: exactly the opposite of the paper position."""
        if _is_paper():
            return -self._paper_units()
        lots = 0.0
        for p in self.mt5.get_positions(SYMBOL_MT5):
            if not _book_position(p):
                continue
            lots += p.size if p.side is PositionSide.LONG else -p.size
        return lots * self.contract_size

    def _read_mt5_book(self) -> tuple[float, Optional[float]]:
        """``(net units, average open price)`` of the magic-tagged hedge book —
        the seed for the MT5 risk ledger, both in VENUE terms (units = lots x
        contract / k, price = k x the MT5 open price, so units x price is
        still the notional). The average is taken over the
        tickets on the NET side only (a hedging-mode account can hold
        offsetting tickets until close-by compaction pairs them off, and
        averaging across directions would be meaningless); None when the
        book is flat or unreadable. A PAPER run: its paper hedge, no price."""
        if _is_paper():
            return -self._paper_units(), None
        lots = 0.0
        legs: list[tuple[float, float]] = []      # (signed lots, open price)
        try:
            for p in self.mt5.get_positions(SYMBOL_MT5):
                if not _book_position(p):
                    continue
                signed = p.size if p.side is PositionSide.LONG else -p.size
                lots += signed
                legs.append((signed, float(p.entry_price or 0.0)))
        except Exception as e:
            self._log_once("mt5_book", f"warning: MT5 hedge book read failed: {e}")
            return 0.0, None
        net_units = lots * self.contract_size
        side = [(abs(q), px) for q, px in legs
                if px > 0 and (q > 0) == (net_units > 0)]
        total = sum(q for q, _px in side)
        avg = (sum(q * px for q, px in side) / total) if total > 0 else None
        return net_units, (None if avg is None else HEDGE_RATIO * avg)

    def _hedge(self, source: str = "fill") -> None:
        """Drive the MT5 book toward −(perp position) with a market order.
        Called on every booked fill (the fast path in ``HEDGE_MODE =
        'parity'``), at startup, and by the reconciler.

        Both legs are re-read from the venues here: parity is defined on
        REAL exposure — the venue's perp position vs the MT5 net — never on
        the bot's tracked ``pos_units``.

        ONE attempt, no retry loop: on failure the bot latches
        ``hedge_ok = False`` — all perp quotes come down so no new exposure
        can appear — and the reconcile cycle (check, wait 15 s, confirm,
        fix) is the safeguard that repairs parity and lifts the latch.

        In ``HEDGE_MODE = 'event'`` the event hedger has already sent the
        MT5 order from the fill itself, so a fill does not hedge here: it
        schedules the reconciler's re-check instead, and a drift that is
        still there after the delay is fixed by this method from the
        reconciler. Never both at once."""
        self._hedge_dirty = False
        if not HEDGE_ENABLED:
            return                      # pure market making: nothing is hedged
        if source == "fill" and self.hedger is not None:
            self._verify_after_event_hedge()
            return
        if self.pos_fault is not None and source != "fill":
            # the venue figure parity would hedge to is the one in doubt: a
            # "correction" from it is exactly what unhedged EXANTE (2026-11-02)
            # keyed on the figures, so it says so again whenever they move:
            # under one key it was logged twice in 48 minutes while the
            # reconciler went on printing "fixing hedge" every 60 s
            wait = ""
            if POSITION_FAULT_ADOPT_S:
                left = POSITION_FAULT_ADOPT_S - (time.time()
                                                 - self.pos_fault.get("stable_since",
                                                                      time.time()))
                wait = (f"; the venue's figure is taken in {max(0.0, left):.0f}s if it "
                        f"does not move" if left > 0 else "; taking the venue's figure")
            self._log_once(f"pos_fault_parity:{self.pos_fault['read']:+.4f}:"
                           f"{self.pos_fault['expected']:+.4f}",
                           f"parity hedge ({source}) FROZEN by the position fault — "
                           f"{EXCHANGE_ID} reads {self.pos_fault['read']:+g}, this bot's "
                           f"fills say {self.pos_fault['expected']:+g} {UNIT_LABEL}{wait}")
            return
        venue_units: Optional[float] = None
        if LIVE_TRADING:
            try:
                if source == "fill":
                    self._read_venue_position()
                else:
                    # the reconciler and the startup hedge to what the
                    # GATEWAY says now, never to the anchor (_venue_parity_units)
                    venue_units = self._venue_parity_units(settle=False)
            except Exception as e:
                self.hedge_ok = False
                _log(f"ERROR: hedge ({source}) perp position read failed: {e} "
                     f"— quotes down; reconcile will re-check and fix (next "
                     f"window <= {RECONCILE_INTERVAL_S / 60:g} min)")
                if source != "fill":
                    self._parity_unreadable(f"parity hedge ({source}): {type(e).__name__}: "
                                            f"{e}", time.time())
                return
            if source != "fill" and (self._pos_suspect_since is not None
                                     or self.pos_fault is not None):
                # (a fill's own hedge in HEDGE_MODE 'parity' is exempt, as
                # from the fault above: right after a fill the venue's read
                # normally lags it for a moment, and the fill is real)
                # the read just taken DISAGREES with the fills' figure and
                # was held back: which of them is right is not known yet, and
                # a parity hedge from the fills' figure is a trade on a guess.
                # The fault froze this only after POSITION_FAULT_GRACE_S; in
                # those seconds the reconciler sold 3 lots of MT5 on phantom
                # fills (2026-11-09, XYZ-JP225, 14 s before the fault). The
                # reconciler re-checks; the figures agree or the fault decides.
                read = self._venue_read_units
                self._log_once(f"pos_suspect_parity:{read if read is not None else 0:+.4f}:"
                               f"{self.venue_pos_units or 0:+.4f}",
                               f"parity hedge ({source}) HELD: {EXCHANGE_ID} reads "
                               f"{read if read is not None else float('nan'):+g} but this "
                               f"bot's fills say {self.venue_pos_units or 0:+g} {UNIT_LABEL} "
                               f"— no MT5 order until the figures agree")
                return
        if venue_units is None:
            if LIVE_TRADING and source != "fill" and not _is_paper():
                # no gateway read: NO hedge, and no trading. The anchor is
                # never a stand-in for the venue here; the reconciler reads again
                self._parity_unreadable(f"parity hedge ({source}): no {EXCHANGE_ID} "
                                        f"position read from the gateway", time.time())
                return
            venue_units = self._venue_exposure_units()
        self.mt5_net_units = self._read_mt5_net_units()
        delta_units = round(-venue_units - self.mt5_net_units, 8)  # see hedger
        if abs(delta_units) < HEDGE_THRESHOLD_UNITS:
            self.hedge_ok = True
            self._hand_off_to_hedger(source, delta_units, 0.0)
            return
        lots = _hedge_lots(abs(delta_units) / self.contract_size, self.volume_step,
                           self.volume_min, HEDGE_ROUND_FRACTION)
        if lots < self.volume_min:
            self.hedge_ok = True  # sub-min-lot residue: nothing the broker can do
            self._hand_off_to_hedger(source, delta_units, 0.0)
            return
        side = OrderSide.BUY if delta_units > 0 else OrderSide.SELL
        sent_units = lots * self.contract_size * (1.0 if delta_units > 0 else -1.0)
        if not LIVE_TRADING:
            self._log_once("hedge", f"[dry] would hedge ({source}): {side.value} "
                                    f"{lots:g} lot {SYMBOL_MT5} (delta {delta_units:+.4f} units)")
            self._hand_off_to_hedger(source, delta_units, sent_units)
            return
        held = self._refusal_held(side, lots, time.time())
        if held is not None:
            self.hedge_ok = False
            self._log_once(f"hedge_held_{held['t']:.0f}",
                           f"hedge ({source}) HELD: {side.value} {lots:g} lot {SYMBOL_MT5} is "
                           f"the order MT5 refused at {held['at']} ({held['why']}) — not "
                           f"resent unchanged until {held['until_s']}; quotes stay down")
            return
        if source == "reconcile" and self._reconcile_over_volume(side, lots):
            return
        t0 = time.perf_counter()
        try:
            res = send_split(self._mt5_market, side, lots, self.volume_max,
                             self.volume_step, self.volume_min)
            err = res.error
        except HedgeTooLarge as e:
            res, err = None, e
        filled = res.filled_lots if res is not None else 0.0
        if source == "reconcile":
            self._fix_sent = (side.value, filled) if filled > 1e-9 else None
        elif confirmed_reject(err):
            self._note_hedge_reject(side, round(lots - filled, 8), err)
        else:
            self._hedge_reject = None       # filled, or an outcome nobody knows
        from .hedger import _order_price
        first = res.orders[0][1] if res is not None and res.orders else None
        self._order_event("hedge", mode=source, symbol=SYMBOL_MT5, side=side.value,
                          lots=filled, lots_asked=lots, price=_order_price(first),
                          order_id=str(getattr(first, "order_id", "") or "") or None,
                          ms=self._ms_since(t0), delta_units=delta_units,
                          result=("ok" if err is None else
                                  "partial" if filled > 1e-9 else "failed"),
                          msg=None if err is None else str(err)[:300])
        if filled > 1e-9:
            for got, o in res.orders:
                self.counters["hedges"] += 1
                self._book_hedge(side, got, o)
            self._report_deals_dirty = True
            sent_units = filled * self.contract_size * (1.0 if delta_units > 0 else -1.0)
            ids = ", ".join(str(getattr(o, "order_id", "?")) for _g, o in res.orders)
            _log(f"HEDGE ({source}) {side.value} {filled:g} lot {SYMBOL_MT5} "
                 f"(delta {delta_units:+.4f} units, order {ids}"
                 + (f"; {len(res.orders)} orders <= {self.volume_max:g} lot" if len(res.chunks) > 1
                    else "") + ")")
            # the hedger is told what FILLED, never what was asked: a refusal
            # half-way leaves the rest owed, and the reconciler sends it
            self._hand_off_to_hedger(source, delta_units, sent_units)
            # the terminal lists the new ticket a moment AFTER order_send
            # returns: wait for the net to move before it is cached and the
            # book compacted (a read taken too early left a phantom drift and
            # an unpaired ticket pair on 2026-09-22 16:27). The parity path is
            # rare and already on the loop thread, so it waits here; the
            # event path settles per tick.
            self._arm_mt5_settle(self.mt5_net_units)
            while self._mt5_settle_until:
                self._settle_mt5_book(time.time())
                if self._mt5_settle_until:
                    time.sleep(MT5_SETTLE_POLL_S)
        if err is not None:
            self.hedge_ok = False  # quotes come down until reconcile repairs parity
            part = (f" after {filled:g} of {lots:g} lot filled" if filled > 1e-9 else "")
            if self._note_refusal(side, lots, err, source):
                return
            _log(f"ERROR: hedge ({source}) failed{part}: {err} — quotes down; "
                 f"reconcile will re-check and fix (next window <= "
                 f"{RECONCILE_INTERVAL_S / 60:g} min)")
            return
        self.hedge_ok = True
        self.hedge_refusal = None

    def _mt5_market(self, side: OrderSide, lots: float):
        """One MT5 market hedge order (the parity path's and the hedger's).
        Its notional is RESERVED in the day's MT5 volume before it is sent
        and stays counted unless it is booked filled or a broker read shows
        no deal (:meth:`_vol_reserve`); a hedge is never refused for it.
        HEDGE_ENABLED False: refused here, whoever asks - the last line."""
        if not HEDGE_ENABLED:
            raise RuntimeError(f"HEDGE_ENABLED = False: no {SYMBOL_MT5} order is sent "
                               f"({side.value} {lots:g} lot refused)")
        px = self._mt5_px(side)
        q = self._q2usd()
        token = None
        try:
            token = self._vol_reserve("mt5", float(lots) * self.contract_size * px * HEDGE_RATIO * q,
                                      "hedge", "hedge")
        except Exception:                                   # noqa: BLE001
            token = None            # the bookkeeping never holds a hedge up
        order = self.mt5.place_order(SYMBOL_MT5, side, lots, OrderType.MARKET,
                                     deviation=MT5_DEVIATION_POINTS,
                                     comment=self.hedge_comment)
        try:
            filled = float(getattr(order, "filled", 0.0) or 0.0)
            fpx = float(((getattr(order, "raw", None) or {}).get("price") or 0.0)) or px
            self._vol_settle(token, filled * self.contract_size * fpx * HEDGE_RATIO * q,
                             order_id=getattr(order, "order_id", None))
        except Exception:                                   # noqa: BLE001
            pass
        return order

    # ── hedges the broker rejected ───────────────────────────────────────────
    def _note_hedge_reject(self, side: OrderSide, lots: float, err: BaseException) -> None:
        """A fill's hedge the broker REJECTED (``confirmed_reject``): ``lots``
        certainly did not execute, so the gap they leave is explained. The
        latest one stands alone: the event hedger carries what was refused
        into its next order, which then covers it. Runs on the hedger's
        thread (event mode) or the loop's (``HEDGE_MODE = 'parity'``)."""
        now = time.time()
        self._hedge_reject = {"side": side.value, "lots": float(lots), "error": str(err)}
        self._hedge_rejects = tuple(r for r in self._hedge_rejects
                                    if now - r[0] < HEDGE_REJECT_WINDOW_S) + ((now, str(err)),)
        self.counters["hedge_rejects"] = self.counters.get("hedge_rejects", 0) + 1
        n = len(self._hedge_rejects)
        _log(f"hedge REJECTED by the broker: {side.value} {lots:g} lot {SYMBOL_MT5} did not "
             f"execute ({n} in the last {HEDGE_REJECT_WINDOW_S / 60:g} min) — the reconciler "
             f"sends it again; that repair does not count toward MAX_RECONCILE_FIXES")

    def _fix_repairs_reject(self) -> bool:
        """Whether the fix just sent only made good the hedge the broker
        rejected: the same side, and no more lots than were refused. Anything
        else is a drift the reject does not explain, and counts."""
        r, sent = self._hedge_reject, self._fix_sent
        if r is None or sent is None or sent[0] != r["side"]:
            return False
        slack = max(float(getattr(self, "volume_step", 0.0) or 0.0), 1e-9) / 2.0
        left = round(float(r["lots"]) - float(sent[1]), 8)
        self._hedge_reject = {**r, "lots": left} if left > slack else None
        return left >= -slack

    def _hedge_reject_state(self, now: float) -> Optional[dict]:
        """The heartbeat's ``hedge_rejects``: the rejects of the last
        HEDGE_REJECT_WINDOW_S (None = none), with ``alarm`` from
        HEDGE_REJECT_ALARM of them. The bot keeps trading, but every reject
        leaves its fill unhedged until the reconciler's re-check."""
        recent = [r for r in self._hedge_rejects if now - r[0] < HEDGE_REJECT_WINDOW_S]
        if not recent:
            return None
        t, text = recent[-1]
        n = len(recent)
        return {"count": n, "window_s": HEDGE_REJECT_WINDOW_S, "last": text,
                "last_utc": datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds"),
                "alarm": (None if n < HEDGE_REJECT_ALARM else
                          f"{n} hedges rejected by the broker in the last "
                          f"{HEDGE_REJECT_WINDOW_S / 60:g} min (last: {text})")}

    # ── refusals an unchanged resend cannot fix ─────────────────────────────
    def _refusal_held(self, side: OrderSide, lots: float, now: float) -> Optional[dict]:
        """The recorded permanent refusal when ``side`` / ``lots`` is the
        very order it refused and its hold has not run out, else None. A
        DIFFERENT hedge (the drift moved, the specs changed) goes out."""
        r = self.hedge_refusal
        if r is None or now >= r["until"] or r["side"] != side.value:
            return None
        if abs(float(r["lots"]) - float(lots)) > max(self.volume_step, 1e-9) / 2.0:
            return None
        return r

    def _note_refusal(self, side: OrderSide, lots: float, err: BaseException,
                      source: str) -> bool:
        """Record and ESCALATE a refusal of the request itself (a retcode in
        :data:`PERMANENT_RETCODES`, or a hedge too large to split): the same
        order is held for MT5_REFUSED_HOLD_S instead of being resent every
        re-check (2026-10-15: 10014 ~35 times in 25 min, quotes down, a
        repeating log line the only sign). Returns False for any other error
        — those stay one attempt per re-check, as before."""
        rc = permanent_retcode(err)
        if rc is None and not isinstance(err, HedgeTooLarge):
            return False
        now = time.time()
        prev = self.hedge_refusal
        same = (prev is not None and prev["side"] == side.value
                and abs(float(prev["lots"]) - float(lots)) <= max(self.volume_step, 1e-9) / 2.0)
        count = (prev["count"] + 1) if same else 1
        why = ("too large" if rc is None else
               f"retcode {rc}, {PERMANENT_RETCODES[rc]}" if rc in PERMANENT_RETCODES else
               f"IBKR code {rc}, {IB_PERMANENT_CODES.get(rc, 'refused')}")
        until = now + MT5_REFUSED_HOLD_S
        self.hedge_refusal = {
            "side": side.value, "lots": float(lots), "retcode": rc, "why": why,
            "error": str(err), "count": count, "source": source, "t": now,
            "at": datetime.now().strftime("%H:%M:%S"), "until": until,
            "until_s": datetime.fromtimestamp(until).strftime("%H:%M:%S"),
        }
        self.counters["hedge_refusals"] = self.counters.get("hedge_refusals", 0) + 1
        self.last_error = (f"hedge: MT5 refused {side.value} {lots:g} lot {SYMBOL_MT5} "
                           f"({why}) — held, quotes down")
        _log(f"ERROR: HEDGE REFUSED ({source}): {side.value} {lots:g} lot {SYMBOL_MT5}: {err} "
             f"— {why}: the same order would be refused again, so it is NOT resent before "
             f"{self.hedge_refusal['until_s']} (MT5_REFUSED_HOLD_S {MT5_REFUSED_HOLD_S:g}s"
             + (f"; refused {count} times" if count > 1 else "")
             + f"). Quotes stay down; the exposure is unhedged until an operator acts "
               f"— check the symbol's lot limits and the MT5 hedge book (another magic?)")
        return True

    def _hand_off_to_hedger(self, source: str, delta_units: float,
                            sent_units: float) -> None:
        """Keep the event hedger's residue in step with what the parity
        path just learned (see hedger.py, TWO BOOKS): at STARTUP the residue
        is set to the sub-lot that is left — no quote rests yet, so no fill
        can be in flight and the absolute value is safe; from the
        reconciler only the RELATIVE hand-off (what was sent), because the
        fills behind that drift may still be on their way to the hedger."""
        if self.hedger is None:
            return
        left = delta_units - sent_units
        if source == "startup":
            self.hedger.rebase(left, "startup parity")
        elif sent_units:
            self.hedger.parity_sent(sent_units, f"{source} hedge")

    # ── the MT5 book right after a hedge ─────────────────────────────────────
    def _arm_mt5_settle(self, prev_net_units: float) -> None:
        """A hedge was just sent: the net will move from ``prev_net_units``
        once the terminal lists the ticket. :meth:`_settle_mt5_book` polls
        for that, bounded by ``MT5_SETTLE_WAIT_S``."""
        self._mt5_settle_prev = float(prev_net_units)
        self._mt5_settle_until = time.time() + MT5_SETTLE_WAIT_S

    def _settle_mt5_book(self, now: float) -> None:
        """Once the terminal shows the hedge (or the wait is up): pair off
        offsetting tickets and cache the net. Cheap when nothing is armed."""
        if not self._mt5_settle_until:
            return
        net = self._read_mt5_net_units()
        moved = abs(net - self._mt5_settle_prev) > 1e-9
        if not moved and now < self._mt5_settle_until:
            return
        if not moved:
            _log(f"note: MT5 net still {net:+.4f} units {MT5_SETTLE_WAIT_S * 1000:.0f} ms "
                 f"after the hedge — cached as read; the reconciler re-checks")
        self._mt5_settle_until = 0.0
        self._compact_mt5_book()   # pair off offsetting hedge tickets
        self.mt5_net_units = self._read_mt5_net_units()

    # ── the event hedger (HEDGE_MODE = 'event') ──────────────────────────────
    def _start_event_hedger(self) -> None:
        """Build and start the event hedger once the broker's lot specs are
        known (startup). Its MT5 call is the same one the parity hedge makes;
        the MT5 client serialises the two threads."""
        from .hedger import EventHedger

        self.hedger = EventHedger(
            place=self._mt5_market, symbol_venue=SYMBOL_VENUE, to_units=self.venue.to_units,
            contract_size=self.contract_size, volume_step=self.volume_step,
            volume_min=self.volume_min, volume_max=self.volume_max,
            round_fraction=HEDGE_ROUND_FRACTION,
            threshold_units=HEDGE_THRESHOLD_UNITS, live=LIVE_TRADING, started_utc=self._started_utc,
            on_result=self._on_event_hedge, on_failure=self._on_event_hedge_failed,
            on_reject=self._note_hedge_reject,
            log=_log, on_event=lambda e: self._order_event(
                e.get("ev", "hedge"), **{k: v for k, v in e.items() if k != "ev"},
                symbol=SYMBOL_MT5))
        # no after_place: the ticket pairing runs on the loop thread once the
        # terminal lists the new ticket (_settle_mt5_book), so the hedger's
        # thread is back at its queue the moment order_send returns
        self.hedger.start()
        _log("hedge mode: EVENT — each fill is hedged on its own thread from the "
             "fill's size the moment the socket delivers it; the parity check "
             f"follows {RECONCILE_RECHECK_DELAY_S:g}s later as the safety net")

    def _on_event_hedge(self, side: OrderSide, lots: float, order, delta_units: float,
                        latency_ms: float, n_fills: int) -> None:
        """Hedger-thread callback: queue the executed order for booking on
        the loop thread (the ledgers are not thread-safe) and wake it."""
        self._hedge_reject = None   # this order carried what was refused before it
        self._hedge_results.put((side, lots, order, delta_units, latency_ms, n_fills))
        self._wake.set()

    def _on_event_hedge_failed(self, exc: Exception) -> None:
        """Hedger-thread callback: the same latch the parity hedge sets —
        quotes come down at the next pass, the reconciler repairs. A
        confirmed reject is noted right after (:meth:`_note_hedge_reject`);
        any other failure is an unknown outcome, and explains nothing."""
        self._hedge_reject = None
        self.hedge_ok = False
        self._wake.set()

    def _drain_event_hedges(self) -> int:
        """Book every executed event hedge (loop thread)."""
        n = 0
        while True:
            try:
                side, lots, order, delta, latency_ms, n_fills = self._hedge_results.get_nowait()
            except queue.Empty:
                return n
            n += 1
            self.counters["hedges"] += 1
            self._report_deals_dirty = True
            self.hedge_ok = True
            self._book_hedge(side, lots, order)
            _log(f"HEDGE (event) booked: {side.value} {lots:g} lot {SYMBOL_MT5} "
                 f"(delta {delta:+.4f} units, {n_fills} fill(s), order "
                 f"{getattr(order, 'order_id', '?')}, order_send {latency_ms:.0f} ms)")
            # the terminal lists the ticket a moment later: the pairing and
            # the cached net follow in the mt5_settle phase, never blocking here
            self._arm_mt5_settle(self.mt5_net_units)

    def _verify_after_event_hedge(self) -> None:
        """What a fill does on the loop thread in event mode instead of
        hedging: book the hedges the hedger has finished, and arm the
        reconciler's re-check. The re-check reads BOTH legs after
        ``RECONCILE_RECHECK_DELAY_S`` and hedges by parity only if a drift
        is still there — so a partial or refused fast hedge is corrected,
        and a read that races the fast hedge is not acted on."""
        self._drain_event_hedges()
        now = time.time()
        if self._recheck_at is None or self._recheck_at > now + RECONCILE_RECHECK_DELAY_S:
            self._recheck_at = now + RECONCILE_RECHECK_DELAY_S
            self._log_once(f"event_recheck_{int(now // 60)}",
                           f"event hedge: parity re-check in {RECONCILE_RECHECK_DELAY_S:g}s")

    def _book_hedge(self, side: OrderSide, lots: float, order) -> None:
        """Book an executed MT5 hedge into the day's risk book: the hedge
        leg's realized PnL and its traded notional, both in USD (the MT5 symbol is
        quoted in USD per units, so lots x contract_size x price needs no FX
        conversion — unlike the broker's own profit figures, which are in
        the account currency and are NOT what the risk gate measures). Booked
        in VENUE terms like the rest of the ledger: lots x contract / k units
        at k x the MT5 price.

        The price is the execution price the terminal returned; the current
        tick is the fallback. Best-effort: a hedge is never held up by its
        own bookkeeping."""
        dropped = ((getattr(order, "raw", None) or {}).get("comment_dropped")
                   if order is not None else None)
        if dropped:
            self._log_once("hedge_comment_dropped",
                           f"note: MT5 refused the hedge comment, so hedges go without "
                           f"one (the magic, not the comment, is the book) -- {dropped}. "
                           f"Set a shorter MT5_COMMENT, or None for no comment")
        try:
            units = float(lots) * self.contract_size
            px = float(((order.raw or {}).get("price") or 0.0) if order is not None else 0.0)
            if px <= 0:
                px = self._mt5_px(side)
            px *= HEDGE_RATIO
            if units <= 0 or px <= 0:
                # 2026-12-01: the startup hedge went unbooked here, silently
                # (no MT5 tick cached yet and no price on the order)
                self._log_once("book_hedge_px", f"warning: a {lots:g} lot hedge has no price "
                                                f"to book at -- not in today's MT5 volume / PnL")
                return
            self._roll_day()
            # Already in the venue's currency (USD): ``units`` are VENUE units
            # (contract_size = broker contract / (k x fx) carries the FX rate)
            # and k x the MT5 price is the venue's price NUMBER, as in the
            # unrealized mark. Dividing by fx again made the MT5 leg's volume
            # and realized PnL ~157x too small on USDJPY / JP225 (2026-10-15).
            # ... in the venue's QUOTE currency, then to USD (_q2usd: EUR on USDC/EUR)
            q = self._q2usd()
            self.day.realized_mt5_usd += self.mt5_ledger.apply(side.value, units, px) * q
            self.day.mt5_volume_usd += units * px * q
            # saved by the next housekeeping pass (tick), not here: this runs
            # on the hedger's thread, and the state file also lists the
            # orders the loop thread is changing. Before this, a hedge was
            # saved only with the NEXT venue fill — a crash in between lost
            # it from position_state.json (GC Feb-27, 2026-11-18)
            self._hedge_book_dirty = True
            self._vol_booked("mt5", getattr(order, "order_id", None))
            self._vol_after_fill("mt5")
        except Exception as e:      # accounting must never break the hedge path
            self._log_once("book_hedge", f"warning: hedge not booked into the "
                                         f"risk ledger: {type(e).__name__}: {e}")

    def _compact_mt5_book(self) -> None:
        """Hedging-mode MT5 accounts book every reducing hedge as a NEW
        opposite position, so the bot's magic-tagged book collects offsetting
        long/short ticket pairs over time. Pair them off with MT5 'close by':
        both tickets close (for the smaller volume), their margin is freed,
        and net exposure — so also parity/reconcile — is untouched. Runs
        after every hedge and once at startup. Only positions tagged with
        MT5_MAGIC are ever touched."""
        if self._close_by_unsupported:
            return
        for _ in range(20):     # each round removes >= 1 ticket; bounded
            longs, shorts = [], []
            for p in self.mt5.get_positions(SYMBOL_MT5):
                if (p.raw or {}).get("magic") != MT5_MAGIC:
                    continue
                (longs if p.side is PositionSide.LONG else shorts).append(p)
            if not longs or not shorts:
                return
            a, b = longs[0], shorts[0]
            if not LIVE_TRADING:
                self._log_once("closeby", f"[dry] would close-by {a.size:g} lot "
                                          f"#{a.position_id} vs #{b.position_id}")
                return
            try:
                ok = self.mt5.close_by(a.position_id, b.position_id)
            except Exception as e:
                _log(f"WARNING: close-by failed: {e}")
                ok = False
            if not ok:
                self._close_by_unsupported = True
                _log("note: broker rejected close-by — offsetting MT5 positions "
                     "will accumulate instead (harmless: netting and margin "
                     "stay correct); not retrying this session")
                return
            self.counters["close_bys"] += 1
            self._report_deals_dirty = True
            _log(f"CLOSE-BY {SYMBOL_MT5}: {a.size:g} lot long #{a.position_id} "
                 f"vs {b.size:g} lot short #{b.position_id}")

    # ── the venue position (venue truth) + margin ────────────────────────────
    def _read_venue_position(self, settle: bool = True) -> None:
        """One round-trip for the crypto leg's real position, in base units,
        and the extras that go with it. What that means depends on the market
        kind and is resolved in ``atjte.engines.arb.venue``:

        - perpetual: the venue's SIGNED position (``fetch_positions``), plus
          entry price, unrealized PnL and funding, liquidation price.
        - spot: the base-currency balance MINUS ``BASE_INVENTORY_UNITS``
          (``fetch_balance``); the extras have no spot equivalent and stay
          None, and free base/quote are refreshed for the sizing path.

        Raises on venue error (callers decide how to degrade). A PAPER run
        reads its paper position instead: the account's is another bot's."""
        if _is_paper():
            self._paper_position_read()
            return
        if (settle and MARKET_PAIR
                and time.time() - self._last_fire_t < PAIR_POSITION_SETTLE_S):
            # the terminal may not list the new ticket yet: the read is OWED,
            # not dropped - _refresh_balances makes it once the settle is over.
            # Dropped, the fill's "read again" was spent on this skip, and with
            # a pair every 5 s the position went unread for 18 s at a time
            # while the forced exit sized from a figure a fill behind
            # (2026-11-18 19:02)
            self._pos_read_owed = True
            return
        self.venue.read_position()
        self._pos_read_owed = False
        # the venue's own figure, held back or not: an exit is never sized
        # past it (_clamp_exit_to_venue) and a fault reports it (dump_state).
        # The extras are the venue's own numbers too, whichever position the
        # anchor holds: a fault left them at the last accepted read, so the
        # snapshot showed the unrealized PnL of a position the account had
        # left (2026-11-09: +1.38 where the real leg was about -2)
        self._venue_read_units = self.venue.position_units
        self._venue_read_t = time.time()
        self._check_exposure(self._venue_read_units, f"{EXCHANGE_ID}'s position read")
        self.venue_entry_px, self.venue_upnl = self.venue.entry_px, self.venue.upnl
        self.venue_ufunding, self.venue_liq_px = self.venue.ufunding, self.venue.liq_px
        if self._venue_read_contradicts(self.venue_pos_units, self.venue.position_units,
                                        time.time()):
            return      # held back: the fills' figure stays the anchor
        self.venue_pos_units = self.venue.position_units
        self._fills_since_read = 0.0
        self._read_ok_t = time.time()
        self._anchor_uncertain = False

    def _paper_units(self) -> float:
        """The paper position (venue units); 0 before the paper book loads."""
        return float(getattr(self, "paper_pos_units", 0.0) or 0.0)

    def _paper_position_read(self) -> None:
        """:meth:`_read_venue_position` for a PAPER run: the paper position
        drives everything, with no entry price, PnL or liquidation figure.
        The ACCOUNT's own position is read too (a read-only read), for what
        the report shows the account holding — never traded on."""
        try:
            self.venue.read_position()
            self._acct_venue = (float(self.venue.position_units or 0.0),
                                self.venue.entry_px, self.venue.upnl, self.venue.liq_px)
            self._last_msgs.pop("paper_acct_read", None)
        except Exception as e:                              # noqa: BLE001
            self._log_once("paper_acct_read", f"note: the account's {SYMBOL_VENUE} position "
                                              f"was not read ({type(e).__name__}: {e})")
        now, units = time.time(), self._paper_units()
        self._venue_read_units = units
        self._venue_read_t = now
        self.venue_entry_px = self.venue_upnl = None
        self.venue_ufunding = self.venue_liq_px = None
        self.venue_pos_units = units
        self._fills_since_read = 0.0
        self._read_ok_t = now
        self._anchor_uncertain = False

    def _pos_fault_tolerance(self) -> float:
        """How far a venue read may sit from the fills' figure and still be
        the same position: half the venue's minimum order (one fill can never
        hide inside it), never below the position-reconcile tolerance."""
        return max((self.amount_min or 0.0) / 2.0,
                   float(POSITION_RECONCILE_TOLERANCE_UNITS or 0.0), POS_EPS)

    def _venue_read_contradicts(self, expected: Optional[float], read: float,
                                now: float) -> bool:
        """The position-fault guard: True = do NOT take ``read``.

        ``expected`` is the anchor as this bot's own fills have moved it since
        the last accepted read. A read that disagrees with it right after
        fills is either a venue that has not booked them yet (it catches up
        within seconds) or a read that is WRONG — EXANTE's gateway once
        dropped every position (2026-11-02): the bot took "flat" a second
        after each fill, re-quoted the same grid levels past its cap and the
        parity check bought back a correct hedge. Trusting either figure is
        unsafe, so the anchor stays on the fills, the read is retried, and a
        disagreement that outlasts ``POSITION_FAULT_GRACE_S`` becomes
        :attr:`pos_fault`: entries stop (the gate), parity hedges freeze
        (:meth:`_hedge`), the heartbeat carries it. A read that agrees clears
        it. A read that moved with NO fill of ours behind it (a liquidation,
        a manual trade) is taken as before — the parity check is for that."""
        tol = self._pos_fault_tolerance()
        if self._anchor_uncertain and expected is not None and abs(read - expected) >= tol:
            # a fill landed within POSITION_READ_SETTLE_S of the last accepted
            # read, so the anchor was deliberately left alone and cannot be
            # the judge of anything. Take the read: it is the only figure
            # here that is certainly the venue's own.
            self._log_once(f"anchor_uncertain:{read:+.4f}",
                           f"position check: a fill landed within "
                           f"{POSITION_READ_SETTLE_S:g}s of the last accepted read, so "
                           f"the tracked anchor may hold it twice — taking "
                           f"{EXCHANGE_ID}'s {read:+g} {UNIT_LABEL} as the position")
            self._anchor_uncertain = False
            self._pos_suspect_since = None
            if self.pos_fault is not None:
                self.pos_fault = None
                self._update_gate_reasons()
            return False
        if expected is None or abs(read - expected) < tol:
            if self.pos_fault is not None:
                _log(f"position check: {EXCHANGE_ID} reads {read:+g} {UNIT_LABEL}, as this "
                     f"bot's fills say — position fault cleared, entries and parity resume")
                self.pos_fault = None
                self._pos_suspect_since = None
                self._update_gate_reasons()
            elif self._pos_suspect_since is not None:
                _log(f"position check: {EXCHANGE_ID} caught up ({read:+g} {UNIT_LABEL})")
                self._pos_suspect_since = None
            return False
        if self._pos_suspect_since is None and self._fills_since_read < tol:
            return False    # moved with no fill of ours: the venue's own change
        if self._pos_suspect_since is None:
            self._pos_suspect_since = now
            self._bal_dirty = True              # re-read on the next pass
            _log(f"position check: {EXCHANGE_ID} reads {read:+g} {UNIT_LABEL} but this bot's "
                 f"fills make it {expected:+g} — keeping the fills' figure, re-reading "
                 f"(a fault after {POSITION_FAULT_GRACE_S:g}s)")
            return True
        if self.pos_fault is None:
            self._bal_dirty = True
            if now - self._pos_suspect_since < POSITION_FAULT_GRACE_S:
                return True
            self.pos_fault = {"read": round(read, 8), "expected": round(expected, 8),
                              "since": _utcnow(), "stable_since": now}
            _log(f"POSITION FAULT: {EXCHANGE_ID} has read {read:+g} {UNIT_LABEL} for "
                 f"{now - self._pos_suspect_since:.0f}s while this bot's fills make it "
                 f"{expected:+g} — NEW ENTRIES STOPPED and parity hedges FROZEN (exits keep "
                 f"quoting on the fills' figure). Check the account: this clears by itself "
                 f"when a read agrees; if the account really holds {read:+g}, stop the bot "
                 f"and restart it — a start takes the venue's figure")
            self._update_gate_reasons()
        else:
            prev = self.pos_fault.get("read")
            if prev is None or abs(read - prev) > tol:
                # the venue's figure is MOVING: this is the read in doubt,
                # which is the case the fault exists for. Keep waiting.
                self.pos_fault["stable_since"] = now
            self.pos_fault.setdefault("stable_since", now)
            self.pos_fault.update(read=round(read, 8), expected=round(expected, 8))
            held = now - self.pos_fault["stable_since"]
            if POSITION_FAULT_ADOPT_S and held >= POSITION_FAULT_ADOPT_S:
                _log(f"POSITION FAULT resolved: {EXCHANGE_ID} has read {read:+g} "
                     f"{UNIT_LABEL} unchanged for {held:.0f}s while this bot's fills "
                     f"make it {expected:+g} - the fills are wrong, not the venue: "
                     f"taking the venue's figure (a restart would do the same). "
                     f"Entries and parity resume.")
                self.pos_fault = None
                self._pos_suspect_since = None
                self._update_gate_reasons()
                return False        # accept it: the resync and parity follow
        return True

    def _read_venue_margin(self) -> None:
        """One fetch_balance round-trip for the account figures the entry
        gates use. On a contract venue that is the margin account —
        ``availableMargin`` is the venue's own answer to "how much more can
        be opened", already netting out every open position AND resting
        order. On spot it is the free base/quote balances, which bound
        entries through the sizing path instead. Raises on venue error."""
        self.venue.read_margin()
        self.venue_available_margin = self.venue.available_margin
        self.venue_margin_equity = self.venue.margin_equity
        self.venue_portfolio_value = self.venue.portfolio_value
        self.venue_initial_margin = self.venue.initial_margin
        self.venue_initial_margin_orders = self.venue.initial_margin_orders
        self.venue_maintenance_margin = self.venue.maintenance_margin
        self.venue_excess_liquidity = getattr(self.venue, "excess_liquidity", None)
        self.venue_excess_ahead = getattr(self.venue, "excess_liquidity_ahead", None)
        self.venue_unrealized_funding = self.venue.unrealized_funding
        self.venue_total_unrealized = self.venue.total_unrealized
        self.venue_pnl = self.venue.pnl
        self._venue_margin_t = time.time()
        self._margin_want, self._margin_read_error = False, None
        self._recompute_dyn_cap(self._venue_margin_t)

    def _refresh_place_margin(self, now: float) -> None:
        """The re-read an entry asked for when it found the cached margin
        stale (:meth:`_placeable_amount`), on the slow tick — off the path
        between pricing an order and sending it. A failure blocks entries
        until a read succeeds, as the inline read did."""
        fresh = now - self._venue_margin_t <= PLACE_MARGIN_MAX_AGE_S and not self._bal_dirty
        if not self._margin_want or fresh:
            self._margin_want = False
            return
        try:
            self._read_venue_margin()
        except Exception as e:
            self._margin_read_error = str(e)

    def _release_entry_margin(self, rec: OrderRec) -> None:
        """Credit back what a cancelled entry's placement debited from the
        cached head-room (``Venue.note_entry_placed``), so cancel/replace
        cycles between margin reads do not wear the figure down until it
        blocks entries the account can afford. The next read replaces it."""
        if rec.purpose != "entry" or rec.remaining <= POS_EPS:
            return
        self.venue.note_entry_released(
            rec.remaining, rec.price,
            margin=self._entry_margin(rec.remaining, rec.price) if self.is_perp else None,
            side=rec.side)
        self.venue_available_margin = self.venue.available_margin

    def _position_units(self) -> float:
        """The SIGNED position the strategies quote around and MT5 hedges:
        the venue's figure when read, else (keyless dry run) the bot's own
        tracked position. A dry run in EXECUTION_MODE 'market' paper-trades:
        the paper position."""
        if MARKET_PAIR and not LIVE_TRADING:
            return self.paper_pos_units
        return self.venue_pos_units if self.venue_pos_units is not None else self.pos_units

    def _reported_position_units(self) -> float:
        """The REAL venue position, for every figure the bot reports (the
        snapshot, the heartbeat, the report seed): a dry-run market pair's
        paper position is its own bookkeeping, never shown — it only
        confused the dashboard (+0.63 contracts the account did not hold,
        2026-10-27); report/paper_trades.jsonl keeps it."""
        if _is_paper():
            # what the ACCOUNT holds (a sibling's position, or none), never
            # the paper book: the panel shows the account as it is
            # (2026-11-17: a position closed by hand stayed on the page)
            acct = getattr(self, "_acct_venue", None)
            return acct[0] if acct else 0.0
        if (LIVE_TRADING and self._venue_read_units is not None
                and (self.pos_fault is not None or self._pos_suspect_since is not None)):
            # the figures disagree: report what the ACCOUNT holds, not the
            # anchor in doubt (2026-11-09: the snapshot showed +0.021 long
            # while Hyperliquid held -0.02823 short). The anchor is in the
            # snapshot as perp.tracked_units
            return self._venue_read_units
        return self._position_units()

    def _venue_exposure_units(self) -> float:
        """The crypto-leg exposure MT5 must offset."""
        return self._position_units()

    def _venue_parity_units(self, settle: bool = True) -> Optional[float]:
        """The venue leg as the reconciler measures it: the GATEWAY's answer,
        read now — never the bot's anchor. The anchor is fill bookkeeping:
        a fill left out of it (:data:`POSITION_READ_SETTLE_S`) or a read
        skipped while a pair settles left it a fill behind, and the
        reconciler hedged that fill a second time (2026-11-23 16:07:11,
        XAUUSD247: sold 0.01 lot on a +1 oz "drift" that was the exit 3 s
        before; two more fixes undid it and the third halted the bot).
        None = no read could be taken now (a pair is settling and
        ``settle``): the caller waits. A dry run has only its own book."""
        if not LIVE_TRADING or _is_paper():
            return self._venue_exposure_units()
        t0 = time.time()
        self._read_venue_position(settle=settle)
        if self._venue_read_units is None or self._venue_read_t < t0:
            return None
        return float(self._venue_read_units)

    def _parity_drift_units(self, settle: bool = True) -> Optional[float]:
        """Real cross-venue exposure: the venue position + MT5 net units,
        both read from their gateways now (:meth:`_venue_parity_units`).
        None when the venue could not be read yet. The bot's tracked
        ``pos_units`` and anchor are fill bookkeeping and take no part."""
        venue = self._venue_parity_units(settle=settle)
        if venue is None:
            return None
        self.mt5_net_units = self._read_mt5_net_units()
        return round(venue + self.mt5_net_units, 8)

    def _reconciler_read(self, now: float) -> Optional[float]:
        """The reconciler's parity read, or None. No read - a gateway that
        errs, a venue read skipped while a pair settles - means the
        reconciler cannot see the exposure it is there to fix, so TRADING
        STOPS (:meth:`_parity_unreadable`) until it reads both legs again;
        a stopped bot also lets a pair's settle run out, so the read comes."""
        try:
            drift = self._parity_drift_units()
        except Exception as e:                              # noqa: BLE001
            self._parity_unreadable(f"{type(e).__name__}: {e}", now)
            return None
        if drift is None:
            self._parity_unreadable(f"no {EXCHANGE_ID} position read yet (a pair settling)",
                                    now)
            return None
        self._parity_read_ok()
        return drift

    def _parity_unreadable(self, why: str, now: float) -> None:
        """Latch ``parity_unread``: ``hedge_ok`` reads False (quotes and
        pairs stop) and the reconciler re-reads every second until both
        gateways answer."""
        if not self.__dict__.get("parity_unread"):
            _log(f"RECONCILE: cannot read parity from the gateways ({why}) - TRADING "
                 f"STOPPED until the reconciler reads both legs")
        self.__dict__["parity_unread"] = why
        self._recheck_at = now + 1.0

    def _parity_read_ok(self) -> None:
        if self.__dict__.pop("parity_unread", None):
            _log("RECONCILE: both legs read from the gateways again - trading may resume")

    def _parity_watch(self, now: float) -> None:
        """On every venue position read (BALANCE_REFRESH_S): the venue
        position against a fresh MT5 net read. A gap arms the reconciler's
        re-check NOW instead of at the next RECONCILE_INTERVAL_S — a position
        changed by no fill of this bot (the venue liquidating it, a manual
        trade, a fill the stream never delivered: IBKR sends an API client
        only its own orders' executions) left the MT5 hedge unmatched for up
        to that whole interval. The re-check re-reads both legs and hedges
        only if the gap is still there, so a fill whose hedge is in flight
        is never acted on twice."""
        if (not HEDGE_ENABLED or not LIVE_TRADING or self._recheck_at is not None
                or self.venue_pos_units is None):
            return
        try:
            mt5_units = self._read_mt5_net_units()
        except Exception:                                   # noqa: BLE001
            return                       # the reconciler's own cycle stays the backstop
        drift = round(self._venue_exposure_units() + mt5_units, 8)
        self._note_parity(drift, now)
        if abs(drift) < RECONCILE_TOLERANCE_UNITS:
            return
        self.mt5_net_units = mt5_units
        self._recheck_at = now + RECONCILE_RECHECK_DELAY_S
        _log(f"reconcile: {EXCHANGE_ID} position {self._venue_exposure_units():+.4f} vs MT5 "
             f"{mt5_units:+.4f} units — drift {drift:+.4f} outside this bot's fills (a "
             f"liquidation, a manual trade?) — re-checking in {RECONCILE_RECHECK_DELAY_S:g}s, "
             f"then hedged if it persists")

    def _reconcile(self, now: float) -> None:
        if not HEDGE_ENABLED:
            return                      # no hedge book to hold in parity
        if self._recheck_at is not None:
            if now < self._recheck_at:
                return
            # an event hedge in flight (or a fill just pushed) is a drift the
            # hedger is closing: a parity read now would hedge it a second
            # time, and the next re-check would fix that back -- a double
            # hedge, and a streak toward MAX_RECONCILE_FIXES on a healthy bot.
            # Wait for quiet, at most one more re-check delay, then read anyway
            if self.hedger is not None and not self.hedger.quiet(now):
                if self._recheck_defer_until is None:
                    self._recheck_defer_until = now + RECONCILE_RECHECK_DELAY_S
                if now < self._recheck_defer_until:
                    self._recheck_at = now + 1.0
                    return
            # both legs from their gateways, or no trading until they are
            drift = self._reconciler_read(now)
            if drift is None:
                return
            self._recheck_defer_until = None
            self._recheck_at = None
            self._next_check_at = now + RECONCILE_INTERVAL_S
            self._note_parity(drift, now)
            if abs(drift) >= RECONCILE_TOLERANCE_UNITS:
                if self.hedge_halt:
                    self.reconcile_last = (f"{_utcnow()} drift {drift:+.4f} units — NOT "
                                           f"hedged: the bot is halted")
                    self._log_once(f"halt_drift_{int(now // 300)}",
                                   f"RECONCILE: drift {drift:+.4f} units NOT fixed — hedging "
                                   f"is HALTED ({self.hedge_halt}); restart the bot")
                    return
                self.counters["reconcile_fixes"] += 1
                self.reconcile_last = (f"{_utcnow()} drift {drift:+.4f} units persisted "
                                       f"after re-check — hedged")
                _log(f"RECONCILE: drift {drift:+.4f} units persisted after "
                     f"{RECONCILE_RECHECK_DELAY_S:g}s re-check — fixing hedge")
                traded = self.counters["hedges"]
                self._fix_sent = None
                self._hedge(source="reconcile")
                # only a fix that TRADED counts toward the halt: a refused or
                # held hedge (no money, market closed, MT5_REFUSED_HOLD_S) is
                # the broker's answer, not this bot's hedging being wrong, and
                # has its own path (quotes down, the refusal hold). Nor does
                # one that made good a fill's hedge the broker REJECTED: the
                # cause is known and the order certainly did not execute
                # (before 2026-12-07 three rejects in a row, each repaired,
                # halted a healthy bot until a restart)
                if self.counters["hedges"] > traded and self._fix_repairs_reject():
                    self.counters["reconcile_reject_repairs"] = \
                        self.counters.get("reconcile_reject_repairs", 0) + 1
                    _log("RECONCILE: repaired a hedge the broker had rejected — not counted "
                         "toward MAX_RECONCILE_FIXES")
                elif self.counters["hedges"] > traded:
                    self.reconcile_fix_streak += 1
                    _log(f"RECONCILE: fix {self.reconcile_fix_streak} in a row"
                         + (f" (halt at {MAX_RECONCILE_FIXES})" if MAX_RECONCILE_FIXES > 0
                            else ""))
                    self._halt_if_reconciler_keeps_fixing()
            else:
                self.reconcile_fix_streak = 0
                self._hedge_reject = None
                self.hedge_ok = True   # parity verified fine — quoting may resume
                self.reconcile_last = f"{_utcnow()} drift cleared on re-check"
                _log("reconcile: drift cleared on re-check — no action")
                self._rebase_hedger_if_quiet(drift, now, "re-check parity")
            return
        if now >= self._next_check_at:
            drift = self._reconciler_read(now)
            if drift is None:
                return                  # trading stopped; the re-check reads again
            self.counters["reconcile_checks"] += 1
            self._note_parity(drift, now)
            if abs(drift) >= RECONCILE_TOLERANCE_UNITS:
                self._recheck_at = now + RECONCILE_RECHECK_DELAY_S
                _log(f"reconcile: exposure drift {drift:+.4f} units "
                     f"(perp {drift - self.mt5_net_units:+.4f} vs MT5 "
                     f"{self.mt5_net_units:+.4f}) — "
                     f"re-checking in {RECONCILE_RECHECK_DELAY_S:g}s")
            else:
                self.reconcile_fix_streak = 0
                self._hedge_reject = None
                self.hedge_ok = True   # parity verified fine — quoting may resume
                self._next_check_at = now + RECONCILE_INTERVAL_S
                self.reconcile_last = f"{_utcnow()} in sync (drift {drift:+.4f} units)"
                self._rebase_hedger_if_quiet(drift, now, "periodic parity")

    def _note_parity(self, drift: float, now: float) -> None:
        """Every parity read (the reconciler's, the parity watch's): a drift
        starts or continues the UNHEDGED clock, a read in tolerance stops it
        and clears the alarm. Live only (a dry run's drift is paper)."""
        if not LIVE_TRADING:
            return
        if abs(drift) >= RECONCILE_TOLERANCE_UNITS:
            if self.unhedged_since is None:
                self.unhedged_since = now
            self.unhedged_drift = float(drift)
            return
        if self.unhedged_alarm:
            _log(f"reconcile: parity restored after "
                 f"{(now - float(self.unhedged_since or now)) / 60:.0f} min unhedged -- "
                 f"unhedged alarm cleared")
        self.unhedged_since = self.unhedged_drift = self.unhedged_alarm = None

    def _unhedged_watch(self, now: float) -> None:
        """MAX_UNHEDGED_S out of parity raises the ALARM, once per episode
        (2026-11-04: every hedge of a member's bot refused for 2 h, nothing
        louder than a log line). An alarm only: quotes are down already and
        the reconciler keeps fixing -- halting it would keep the exposure
        open. The panel's alerts and status bar carry it from the heartbeat."""
        if (not HEDGE_ENABLED or MAX_UNHEDGED_S <= 0 or self.unhedged_since is None or self.unhedged_alarm
                or now - self.unhedged_since < MAX_UNHEDGED_S):
            return
        mins = (now - self.unhedged_since) / 60.0
        why = (self.hedge_halt and f"hedging is HALTED ({self.hedge_halt})"
               or (self.hedge_refusal or {}).get("error")
               or self.last_error or "the hedge has not closed it")
        self.unhedged_alarm = (f"UNHEDGED for {mins:.0f} min: drift "
                               f"{float(self.unhedged_drift or 0.0):+.4f} {UNIT_LABEL} "
                               f"(venue vs MT5 magic {MT5_MAGIC}) since "
                               f"{datetime.fromtimestamp(self.unhedged_since).strftime('%H:%M:%S')}"
                               f" -- {why}")
        self.last_error = self.unhedged_alarm
        _log(f"ERROR: {self.unhedged_alarm}. The {EXCHANGE_ID} position is open with no "
             f"MT5 hedge against it: hedge {SYMBOL_MT5} by hand or close the venue "
             f"position. The reconciler keeps trying every "
             f"{RECONCILE_INTERVAL_S / 60:g} min (MAX_UNHEDGED_S {MAX_UNHEDGED_S:g}s)")

    def _reconcile_over_volume(self, side: OrderSide, lots: float) -> bool:
        """The reconciler keeps to the day's hedge budget,
        MAX_DAILY_MT5_VOLUME_USD (shared, no setting of its own): a fix that
        would take today's MT5 hedge notional past it is NOT sent, and the
        bot HALTS. The daily limits put the strategy close-only but never
        block a hedge -- the event hedger must still hedge the exits -- so
        the reconciler was the one path that could keep trading the hedge
        leg past the cap (2026-11-01: 0.03 lot back and forth every cycle).
        A fix that size, that late in a day, is the suspect trade. True =
        halted, nothing sent. A price it cannot read blocks nothing."""
        cap = self._limit("MAX_DAILY_MT5_VOLUME_USD", MAX_DAILY_MT5_VOLUME_USD)
        if not cap:
            return False
        px = self._mt5_px(side)
        est = float(lots) * self.contract_size * px * HEDGE_RATIO * self._q2usd()
        if est <= 0:
            return False
        self._roll_day()
        today = float(self.day.mt5_volume_usd)
        if today + est <= float(cap):
            return False
        self.hedge_halt = (f"a reconcile fix of {lots:g} lot (~{est:,.0f} USD) would take "
                           f"today's hedge volume {today:,.0f} past MAX_DAILY_MT5_VOLUME_USD "
                           f"{float(cap):,.0f} at {_utcnow()}")
        _log(f"ERROR: HEDGE HALTED — {self.hedge_halt}; NOT sent: {side.value} {lots:g} lot "
             f"{SYMBOL_MT5}. The exposure stays unhedged by that drift. Check the venue "
             f"position against the MT5 book (magic {MT5_MAGIC}), then restart the bot")
        return True

    def _halt_if_reconciler_keeps_fixing(self) -> None:
        """MAX_RECONCILE_FIXES fixes in a row: the bot's own hedging is
        wrong, and the safety net is now trading against it (2026-11-01, HL
        + IC cTrader EURUSD: a cancelled event hedge booked as filled, then
        the reconciler and the event hedger traded 0.03 lot back and forth
        across a 20-pip spread every cycle). The last fix stands -- the
        hedge is at parity as read -- and the bot HALTS: quotes come down
        and stay down, the reconciler reads parity but sends nothing, until
        an operator restarts the bot (startup re-reads both legs and
        re-seeds the event hedger from them)."""
        if (MAX_RECONCILE_FIXES <= 0 or self.hedge_halt
                or self.reconcile_fix_streak < MAX_RECONCILE_FIXES):
            return
        self.hedge_halt = (f"{self.reconcile_fix_streak} reconciler fixes in a row "
                           f"(MAX_RECONCILE_FIXES {MAX_RECONCILE_FIXES}) at {_utcnow()}")
        _log(f"ERROR: HEDGE HALTED — {self.hedge_halt}. The reconciler is the safety "
             f"net; fixing a drift every re-check means this bot's own hedging is "
             f"wrong (a hedge booked that never filled, a size mismatch, something "
             f"else moving the {SYMBOL_MT5} book). Quotes stay down and nothing more "
             f"is hedged automatically. Check the venue position against the MT5 "
             f"book (magic {MT5_MAGIC}), then restart the bot")

    def _rebase_hedger_if_quiet(self, drift: float, now: float, why: str) -> None:
        """A parity read just measured the real gap; if the event hedger has
        been QUIET (idle, empty queue, no fill for hedger.QUIET_S) that read
        cannot include a fill whose push is still on its way, so its residue
        may be set to the real sub-lot outright — the one repair for a
        residue that drifted from the truth (a lost restart carry, a fill
        the socket never delivered). Busy: skipped; the next read tries."""
        if self.hedger is None or not self.hedger.quiet(now):
            return
        self.hedger.rebase(-drift, why)

    # ── margin / soft gates ──────────────────────────────────────────────────
    def _refresh_balances(self, now: float, force: bool = False) -> None:
        """MT5 margin + the venue position + the venue's account figures,
        every BALANCE_REFRESH_S (or after a fill). Builds the entry gate
        reasons. The available-margin floor is a PERPETUAL gate — on spot
        there is no margin to run out of, and entries are bounded by the free
        balance in :meth:`_placeable_amount` instead."""
        owed = (getattr(self, "_pos_read_owed", False)
                and now - self._last_fire_t >= PAIR_POSITION_SETTLE_S)
        # the position SYNC: the venue's own figure is read at least every
        # POSITION_SYNC_S whatever else happens (a live bot only), so the
        # figure the bot trades on is never long unchecked
        # (market pairs: the mode whose reads are skipped after every fire; a
        # resting-quote bot reads on its fills and BALANCE_REFRESH_S as before,
        # so a Hyperliquid account spends no extra request weight on it)
        sync_due = (LIVE_TRADING and MARKET_PAIR and not _is_paper()
                    and now - float(getattr(self, "_venue_read_t", 0.0) or 0.0)
                    >= POSITION_SYNC_S)
        seen = getattr(self, "_derisk_seen", None)
        confirm_due = (seen is not None and not getattr(self, "derisk_active", False)
                       and now - self._bal_t >= DERISK_CONFIRM_S)
        if (owed or sync_due) and now - self._bal_t < 1.0:
            owed = sync_due = False    # at most one such pass a second (the settle may persist)
        if (not force and not self._bal_dirty and not owed and not sync_due and not confirm_due
                and now - self._bal_t < BALANCE_REFRESH_S):
            return
        self._bal_t = now
        self._bal_dirty = False
        reasons = []
        if CLOSE_ONLY:
            reasons.append("manual CLOSE_ONLY")
        try:
            mm = self.mt5.get_margin()
            self.mt5_margin_level = mm.level
            self.mt5_free_margin = mm.free
            # MT5 equity = margin used + free margin (account currency)
            self.mt5_equity_ccy = (None if mm.used is None or mm.free is None
                                   else float(mm.used) + float(mm.free))
            mt5_free_min = pct_limit(MIN_MT5_FREE_MARGIN_OPEN, self._day_base("mt5"),
                                     "MIN_MT5_FREE_MARGIN_OPEN")
            if (MIN_MARGIN_LEVEL_MT5 > 0 and mm.level is not None
                    and mm.level < MIN_MARGIN_LEVEL_MT5):
                reasons.append(f"MT5 margin level {mm.level:.0f}% < {MIN_MARGIN_LEVEL_MT5:g}%")
            if (mt5_free_min and mm.free is not None and mm.free < mt5_free_min):
                reasons.append(f"MT5 free margin {mm.free:.0f} < {mt5_free_min:.0f}"
                               + (f" ({float(MIN_MT5_FREE_MARGIN_OPEN):g}% of the day's equity)"
                                  if limit_pct("MIN_MT5_FREE_MARGIN_OPEN") else ""))
        except Exception as e:
            reasons.append(f"MT5 margin read failed ({e})")
        try:
            self._read_venue_position()
            self._parity_watch(now)
        except Exception as e:
            reasons.append(f"{EXCHANGE_ID} position read failed ({e})")
        try:
            self._read_venue_margin()
            am = self.venue_available_margin
            am_min = pct_limit(MIN_VENUE_AVAILABLE_MARGIN_USD, self._day_base("venue"),
                               "MIN_VENUE_AVAILABLE_MARGIN_USD")
            if (self.is_perp and am_min and am is not None and am < am_min):
                reasons.append(f"{EXCHANGE_ID} available margin {am:.0f} "
                               f"{self.venue.quote} < {am_min:.0f}"
                               + (f" ({float(MIN_VENUE_AVAILABLE_MARGIN_USD):g}% of the day's "
                                  f"equity)" if limit_pct("MIN_VENUE_AVAILABLE_MARGIN_USD") else ""))
            # spot, cash mode: the free quote balance is the margin
            fq = self.venue.free_quote
            if (not self.is_perp and not VENUE_LEVERAGE and MIN_QUOTE_FREE_OPEN > 0
                    and fq is not None and fq < MIN_QUOTE_FREE_OPEN):
                reasons.append(f"{EXCHANGE_ID} free {self.venue.quote} {fq:.0f} < "
                               f"{MIN_QUOTE_FREE_OPEN:g}")
        except Exception as e:
            reasons.append(f"{EXCHANGE_ID} balance read failed ({e})")
        if not self.is_perp and self.venue.free_base is not None:
            # value the account for the report. Priced from the pair's own
            # live mid where we have it, so the common case costs no REST
            # call at all; anything else is one cached fetch_tickers.
            try:
                tk = self.venue_ticker
                mid = getattr(tk, "mid", None) if tk is not None else None
                self._spot_value = self.venue.value_balances(
                    _venues.pair_usd_hints(self.venue.base, self.venue.quote, mid),
                    now=now)
                self._watch_transfers(now, mid)
            except Exception as e:
                self._log_once("spot_value", f"warning: account not valued: "
                                             f"{type(e).__name__}: {e}")
        self._margin_reasons = reasons
        self._update_gate_reasons()

    def _update_gate_reasons(self) -> None:
        """Compose the entry gate from its independent sources — the
        margin/manual reasons (rebuilt by :meth:`_refresh_balances`), the
        daily-limit reasons and the de-risk latch (both rebuilt by
        :meth:`_refresh_risk`) — and log the composition whenever it
        changes. No refresh may drop another's reasons, which is why they
        are kept apart and merged here."""
        reasons = list(self._margin_reasons) + list(self.risk_reasons) + self._vol_reasons()
        if getattr(self, "_loss_paused", None):
            reasons.append(f"PAUSED: {self._loss_paused}")
        if getattr(self, "_halt_reason", None):
            reasons.append(f"TRADING HALTED until restart: {self._halt_reason}")
        try:
            if CLOSE_ONLY_FILE.exists():
                why = (CLOSE_ONLY_FILE.read_text(encoding="utf-8").strip().splitlines()
                       or ["no reason given"])[0][:200]
                reasons.append(f"close-only signal ({CLOSE_ONLY_FILE.name}): {why}")
        except OSError:
            pass
        dlv = getattr(self, "delivery_close_reason", None)
        if dlv:
            reasons.append(dlv)         # no new entries this close to delivery
        if self.pos_fault is not None:
            reasons.append(f"position fault: {EXCHANGE_ID} reads {self.pos_fault['read']:+g} "
                           f"{UNIT_LABEL}, this bot's fills say "
                           f"{self.pos_fault['expected']:+g} (parity hedges frozen)")
        if getattr(self, "_session_exits_state", False):
            reasons.append("outside the trading sessions: exits only (SESSION_EXITS_OUTSIDE)")
        if self.derisk_active:
            reasons.append("liquidation threshold hit (sticky until restart): "
                           + "; ".join(self.derisk_reasons))
        elif getattr(self, "derisk_released", None):
            reasons.append("liquidation threshold hit, partly closed and the margin "
                           "recovered (close-only until restart): "
                           + "; ".join(self.derisk_released))
        reasons = self._update_direction_lock(reasons)
        # a gate that HOLDS is restated, not said once and then forgotten:
        # the terminal should never look idle while entries are stopped
        if reasons:
            self._log_restate("entry_gate", "entry gate: " + "; ".join(reasons))
        else:
            self._log_cleared("entry_gate", "entry gate: clear — entries enabled")
        self.close_only_reasons = reasons

    # ── the daily volume caps, enforced per order ───────────────────────────────
    # Market orders RESERVE their notional before they are sent (a fill can
    # never go uncounted, whatever the answer said); limit orders count on
    # their fill, and an entry is placed only while everything resting could
    # fill under the cap. The cap is checked on every fill, and the broker's
    # own deals (read for the report every REPORT_DEALS_S) are the floor of
    # the count. 2026-11-18: a reject that filled anyway is how a cap that
    # counts only confirmed fills under-counts.
    def _vol(self) -> dict:
        v = self.__dict__.get("_vol_book")
        if v is None:
            v = self.__dict__["_vol_book"] = {
                "lock": threading.Lock(), "res": {}, "n": 0,
                "broker": {"venue": None, "mt5": None}, "broker_t": {"venue": 0.0, "mt5": 0.0},
                "broker_day": None, "hit": {}, "mismatch": {}}
        return v

    def _vol_cap(self, leg: str) -> Optional[float]:
        name = "MAX_DAILY_VENUE_VOLUME_USD" if leg == "venue" else "MAX_DAILY_MT5_VOLUME_USD"
        cap = self._limit(name, MAX_DAILY_VENUE_VOLUME_USD if leg == "venue"
                          else MAX_DAILY_MT5_VOLUME_USD)
        return float(cap) if cap else None

    def _vol_counted(self, leg: str) -> float:
        """Today's volume on ``leg`` as the cap sees it: the larger of the
        bot's own booked count and the broker's deals, plus every
        reservation still open."""
        v = self._vol()
        booked = float(self.day.venue_volume_usd if leg == "venue" else self.day.mt5_volume_usd)
        broker = v["broker"][leg] if v["broker_day"] == self.day.date else None
        reserved = sum(r["usd"] for r in list(v["res"].values()) if r["leg"] == leg)
        return max(booked, float(broker or 0.0)) + reserved

    def _vol_reserve(self, leg: str, usd: float, purpose: str, key: str) -> Optional[str]:
        """Reserve ``usd`` of today's ``leg`` volume for ONE market order
        about to be sent. An ENTRY that would take the leg past its cap is
        refused (None) and the cap counts as reached; an exit or a hedge is
        always reserved - they close risk, a hedge must never be held up."""
        v = self._vol()
        with v["lock"]:
            self._roll_day()
            cap = self._vol_cap(leg)
            counted = self._vol_counted(leg)
            if purpose == "entry" and cap and counted + usd > cap:
                self._vol_cap_reached(leg, counted, cap, f"the {key} entry ({usd:,.0f} USD) "
                                                          f"would take it past")
                return None
            v["n"] += 1
            token = f"{leg}-{v['n']}"
            v["res"][token] = {"leg": leg, "usd": float(usd), "t": time.time(),
                               "order_id": None, "key": key}
            return token

    def _vol_settle(self, token: Optional[str], filled_usd: float, order_id=None) -> None:
        """The order's answer: what FILLED is booked by its own path, so the
        reservation shrinks by it; what did not stays reserved until a broker
        read can show it (:meth:`_vol_expire`). ``order_id`` ties a filled
        hedge to the booking that releases it (:meth:`_vol_booked`)."""
        if token is None:
            return
        v = self._vol()
        with v["lock"]:
            r = v["res"].get(token)
            if r is None:
                return
            if order_id is not None and filled_usd > 0:
                r["order_id"] = str(order_id)       # released when it is booked
                r["filled_usd"] = float(filled_usd)
                return
            left = r["usd"] - max(float(filled_usd), 0.0)
            if left <= max(1e-6, 0.001 * r["usd"]):
                v["res"].pop(token, None)
            else:
                r["usd"], r["t"] = left, time.time()

    def _vol_booked(self, leg: str, order_id) -> None:
        """A hedge's fill was booked into the day's volume: its reservation's
        filled part goes (the rest, if any, waits like a reject's)."""
        if order_id is None:
            return
        v = self._vol()
        with v["lock"]:
            for token, r in list(v["res"].items()):
                if r["leg"] == leg and r.get("order_id") == str(order_id):
                    left = r["usd"] - float(r.get("filled_usd") or r["usd"])
                    if left <= max(1e-6, 0.001 * r["usd"]):
                        v["res"].pop(token, None)
                    else:
                        r.update(usd=left, order_id=None, t=time.time())
                    break

    def _vol_expire(self, now: float) -> None:
        """A reservation the answer did not settle (a reject, a timeout) is
        released once it is VOL_RES_SETTLE_S old AND - on a leg whose broker
        deals are read - a deal read taken after it could have shown the
        deal: from then on the broker floor counts it if it filled."""
        v = self._vol()
        with v["lock"]:
            for token, r in list(v["res"].items()):
                if now - r["t"] < VOL_RES_SETTLE_S:
                    continue
                if v["broker"][r["leg"]] is not None and v["broker_t"][r["leg"]] < r["t"] + 5.0:
                    continue
                v["res"].pop(token, None)

    def _vol_after_fill(self, leg: str) -> None:
        """Every fill, at once (not on the slow tick): the leg at its cap is
        close-only from this fill."""
        cap = self._vol_cap(leg)
        if not cap:
            return
        counted = self._vol_counted(leg)
        if counted >= cap:
            self._vol_cap_reached(leg, counted, cap, "this fill took it to")
        self._vol_hard_stop(leg, counted, cap)

    def _loss_hard_stop(self, pnl: Optional[float], cap: Optional[float]) -> None:
        """Today's PnL at or below -LOSS_HARD_STOP_MULT x MAX_DAILY_LOSS_USD
        PAUSES the bot: it keeps running, but its resting orders are taken
        down and NOTHING is sent - exits included - while the loss stands
        there; back above it, it trades again by itself (and under the 1x
        limit, close-only while that holds). The operator's choice
        (2026-11-18): past twice the limit something is losing that the limit
        did not stop. Hedges of fills already done still go. A PnL that
        cannot be read changes nothing."""
        if not LIVE_TRADING or pnl is None or not cap or float(cap) <= 0:
            return
        level = -LOSS_HARD_STOP_MULT * float(cap)
        paused = getattr(self, "_loss_paused", None)
        if pnl <= level and not paused:
            self._loss_paused = (f"today's PnL {pnl:+,.2f} USD is past {LOSS_HARD_STOP_MULT:g}x "
                                 f"the max daily loss {float(cap):,.0f}")
            _log(f"CRITICAL: PAUSED — {self._loss_paused}: resting orders cancelled, NOTHING "
                 f"is sent (exits included) until the loss is back above {level:,.0f} USD")
        elif pnl > level and paused:
            self._loss_paused = None
            _log(f"PAUSE lifted: today's PnL {pnl:+,.2f} USD is back above {level:,.0f} USD — "
                 f"trading resumes (the daily loss limit still rules the rest)")

    def _vol_hard_stop(self, leg: str, counted: float, cap: Optional[float]) -> None:
        """The last bound: past VOL_HARD_STOP_MULT x its cap a leg's volume
        is no longer close-only winding down but trading that should not
        exist (a loop the other guards missed) - the bot HALTS."""
        if not LIVE_TRADING or not cap or counted < VOL_HARD_STOP_MULT * cap:
            return
        what = "quote exchange" if leg == "venue" else "MT5 hedge"
        self._halt(f"today's {what} volume {counted:,.0f} USD is past {VOL_HARD_STOP_MULT:g}x "
                   f"its daily cap {cap:,.0f} — the hard stop")

    def _vol_cap_reached(self, leg: str, counted: float, cap: float, how: str) -> None:
        v = self._vol()
        if v["hit"].get(leg, (None,))[0] == self.day.date:
            return
        what = "the quote exchange" if leg == "venue" else "MT5"
        msg = (f"daily {what} volume cap {cap:,.0f} USD: {how} it ({counted:,.0f} USD "
               f"counted, reservations and the broker's deals included)")
        v["hit"][leg] = (self.day.date, msg)
        _log(f"RISK: {msg} — CLOSE-ONLY (no entry is sent)")

    def _vol_entry_blocked(self, key: str, units: float, price: float, resting: bool) -> bool:
        """True = this ENTRY is not sent: a leg's cap is already reached, or
        - a limit entry - today's volume plus every resting entry plus this
        one could pass the cap if they all filled (the burst a resting book
        can deliver). The hedge of an entry is the same notional on MT5."""
        v = self._vol()
        q = self._q2usd()
        usd = abs(float(units)) * float(price or 0.0) * q
        if usd <= 0:
            return False
        rest_usd = 0.0
        if resting:
            rest_units = self._resting_entry_units("buy") + self._resting_entry_units("sell")
            rest_usd = rest_units * float(price) * q
        for leg in ("venue", "mt5"):
            hit = v["hit"].get(leg)
            if hit and hit[0] == self.day.date:
                self._log_once(f"vol_hit_{leg}", f"skip entries: {hit[1]}")
                return True
            cap = self._vol_cap(leg)
            if not cap:
                continue
            counted = self._vol_counted(leg)
            if counted + usd > cap:
                self._vol_cap_reached(leg, counted, cap, f"the {key} entry ({usd:,.0f} USD) "
                                                         f"would take it past")
                return True
            if resting and counted + rest_usd + usd > cap:
                self._log_once(f"vol_room_{leg}",
                               f"skip {key}: {counted:,.0f} USD traded + {rest_usd:,.0f} resting "
                               f"+ this {usd:,.0f} could pass the daily "
                               f"{'quote exchange' if leg == 'venue' else 'MT5'} volume cap "
                               f"{cap:,.0f} if they all filled")
                return True
        return False

    def _sync_broker_volume(self, rep) -> None:
        """The broker's own deals of today (this magic's, read for the report)
        as the floor of the count; a broker figure running more than
        VOL_MISMATCH_ORDERS orders ahead of the bot's own is a deal the bot
        never booked - ERROR, and close-only (the position figure is in doubt
        too)."""
        if rep is None:
            return
        v = self._vol()
        now = time.time()
        try:
            clip = float(self._clip_units() or 0.0)
        except Exception:                                   # noqa: BLE001
            clip = 0.0
        legs = {}
        try:
            deals = [d for d in rep.deals() if d.get("symbol") == SYMBOL_MT5
                     and int(d.get("magic") or 0) == int(MT5_MAGIC)]
            legs["mt5"] = (deals, lambda d: float(d.get("lots") or 0.0) * self.contract_size
                           * float(d.get("price") or 0.0) * HEDGE_RATIO * self._q2usd())
        except Exception:                                   # noqa: BLE001
            pass
        vc = self._mt5_quote_client() if not _is_paper() else None
        if vc is not None:
            try:
                magic = getattr(vc, "magic", None)
                vdeals = [d for d in rep.venue_deals()
                          if magic is None or int(d.get("magic") or 0) == int(magic)]
                legs["venue"] = (vdeals, lambda d: self.venue.to_units(float(d.get("lots") or 0.0))
                                 * float(d.get("price") or 0.0) * self._q2usd())
            except Exception:                                   # noqa: BLE001
                pass
        day = self.day.date
        for leg, (deals, usd_of) in legs.items():
            total = 0.0
            for d in deals:
                # trades only: no adjustment, no close-by's second leg (entry 3)
                if d.get("adjust") or int(d.get("entry") or 0) == 3:
                    continue
                if _day(float(d.get("ts") or 0.0)) != day:
                    continue
                total += usd_of(d)
            with v["lock"]:
                v["broker"][leg], v["broker_t"][leg], v["broker_day"] = total, now, day
            self._vol_hard_stop(leg, self._vol_counted(leg), self._vol_cap(leg))
            booked = float(self.day.venue_volume_usd if leg == "venue" else self.day.mt5_volume_usd)
            px = float(self.mark_px or self.xau_mid or 0.0)
            tol = max(VOL_MISMATCH_ORDERS * clip * px, 1.0)
            if total > booked + tol and v["mismatch"].get(leg, (None,))[0] != day:
                what = "quote exchange" if leg == "venue" else SYMBOL_MT5 + " hedge"
                msg = (f"the broker's {what} deals today add up to {total:,.0f} USD, the bot "
                       f"booked {booked:,.0f} — a deal it never counted (a reject that filled?)")
                v["mismatch"][leg] = (day, msg)
                _log(f"ERROR: VOLUME MISMATCH: {msg}. CLOSE-ONLY; the cap counts the broker's "
                     f"figure. Check the position against both accounts")
        self._vol_expire(now)

    def _vol_reasons(self) -> list:
        """The close-only reasons of this book: a cap reached by the count,
        a broker mismatch (both for today)."""
        v = self.__dict__.get("_vol_book")
        if not v:
            return []
        day = self.day.date
        return [m for d, m in list(v["hit"].values()) + list(v["mismatch"].values()) if d == day]

    # ── the close-only direction lock and the halt ─────────────────────────────
    def _update_direction_lock(self, reasons: list) -> list:
        """CLOSE-ONLY is one direction: while any close-only reason holds, the
        venue leg may only REDUCE the position it held, so the lock takes the
        side that reduces it - SELL-only for a long, BUY-only for a short -
        from the first confirmed non-flat position, and every order the
        other way is refused (:meth:`_direction_blocked`). A flipped
        direction in close-only is never an exit (2026-11-18 19:02: the
        forced exit flip-flopped 1 oz for 40 minutes).

        The max daily loss, a daily volume cap, the liquidation-threshold
        latch and the pair latch make it STICKY: it holds - and keeps the bot
        close-only - until the bot is restarted, past the day roll that
        clears the daily limits. Any other close-only reason releases it
        when it clears. The exposure it guards is checked on every venue
        read (:meth:`_check_exposure`): growing, or crossing zero, HALTS."""
        now = time.time()
        lock = getattr(self, "dir_lock", None)
        # the loss limit is NOT among them: it follows the current PnL, and
        # its lock releases with it (2026-11-18, the operator's rule)
        day = getattr(self, "day", None)
        sticky_now = bool(getattr(day, "venue_volume_latched", False)
                          or getattr(day, "mt5_volume_latched", False)
                          or getattr(self, "derisk_active", False)
                          or getattr(self, "derisk_released", None)
                          or getattr(self, "_pair_latched", None)
                          or self._vol_reasons())
        if reasons or (lock is not None and lock["sticky"]):
            if lock is None:
                lock = self.dir_lock = {"side": None, "since": now, "why": reasons[0],
                                        "sticky": False, "floor": None, "settle_until": None}
            if sticky_now and not lock["sticky"]:
                lock["sticky"] = True
                lock["why"] = next((r for r in reasons if "volume" in r or "liquidation" in r),
                                   reasons[0]) if reasons else lock["why"]
            if lock["side"] is None and not getattr(self, "_anchor_uncertain", False):
                # the venue's own figure when it has one: the bot's can be the
                # one in doubt (a position fault is itself a close-only reason)
                read = getattr(self, "_venue_read_units", None)
                pos = float(read) if (read is not None and LIVE_TRADING) else self._position_units()
                if abs(pos) > self._lock_tolerance():
                    lock["side"] = "sell" if pos > 0 else "buy"
                    lock["floor"] = abs(pos)
                    lock["settle_until"] = now + LOCK_SETTLE_S
                    # the figure predates an order sent since (a pair whose
                    # venue leg timed out: "the order may still have reached
                    # the book"): it may not hold that order, so the first
                    # read after the lock sets the floor instead of judging it
                    # (2026-12-03 08:44: a timed-out buy filled, the lock took
                    # +39 from the read before it, and the +40 read HALTED a
                    # bot at parity)
                    lock["stale"] = (float(getattr(self, "_venue_read_t", 0.0) or 0.0)
                                     < float(getattr(self, "_last_fire_t", 0.0) or 0.0))
                    _log(f"DIRECTION LOCK: {lock['side'].upper()}-ONLY ({lock['why']}) — this bot "
                         f"may only reduce the {pos:+g} {UNIT_LABEL} it holds; an order the "
                         f"other way is refused, and the exposure growing or crossing zero "
                         f"HALTS the bot"
                         + (" (sticky until restart)" if lock["sticky"] else ""))
        elif lock is not None:
            self.dir_lock = None
            _log("DIRECTION LOCK released: close-only cleared")
        lock = getattr(self, "dir_lock", None)
        if lock is not None and lock["sticky"] and not sticky_now:
            reasons = reasons + [f"direction lock since {lock['why']} (close-only until restart)"]
        return reasons

    def _lock_tolerance(self) -> float:
        """How far past zero (or above its floor) the locked exposure may read
        and still be the same position: the position-fault tolerance, and on
        a venue with a minimum order VALUE that value's worth (a dust exit is
        lifted to it on purpose, :meth:`_lift_to_min_value`)."""
        tol = self._pos_fault_tolerance()
        try:
            cm = float(getattr(self.venue, "cost_min", 0.0) or 0.0)
            px = float(getattr(self, "mark_px", 0.0) or 0.0)
            if cm > 0 and px > 0:
                tol = max(tol, 1.5 * cm / px)
        except (TypeError, ValueError):
            pass
        return tol

    def _check_exposure(self, pos: Optional[float], source: str) -> None:
        """Under a decided direction lock the exposure may only go DOWN: a
        venue read that shows it crossed zero (an exit overshot and opened
        the other side) or grew above its lowest point since the lock (+ the
        tolerance) HALTS the bot. Judged on the venue's own reads only - its
        fills arrive before its position shows them, so the bot's figure
        and a read can disagree for a moment, but reads of one account do
        not go back in time. Orders already on their way when the lock took
        its side may still fill for LOCK_SETTLE_S: the floor is their peak."""
        lock = getattr(self, "dir_lock", None)
        if (pos is None or not LIVE_TRADING or lock is None or lock["side"] is None
                or getattr(self, "_halt_reason", None)):
            return
        tol, now = self._lock_tolerance(), time.time()
        signed = float(pos) if lock["side"] == "sell" else -float(pos)
        name = lock["side"].upper()
        lock["left"] = signed            # what the fills after this read may still close
        if signed < -tol:
            self._halt(f"{source} reads {float(pos):+g} {UNIT_LABEL}: the position crossed zero "
                       f"under the {name}-ONLY lock ({lock['why']}) — an exit overshot and "
                       f"opened the opposite position")
            return
        if now < (lock["settle_until"] or 0.0):
            lock["floor"] = max(lock["floor"] or 0.0, signed)
            return
        if lock.get("stale"):
            # the lock's side came from a read older than an order sent
            # before it: this, the first read since, is the floor
            lock["stale"] = False
            if signed > (lock["floor"] or 0.0) + tol:
                _log(f"direction lock: {source} reads {float(pos):+g} {UNIT_LABEL}, not the "
                     f"{lock['floor']:g} the lock started from — an order sent before the lock "
                     f"(its reply lost) filled; this read is the floor now")
            lock["floor"] = max(lock["floor"] or 0.0, signed)
            return
        if signed > (lock["floor"] or 0.0) + tol:
            self._halt(f"{source} reads {float(pos):+g} {UNIT_LABEL}: the exposure GREW from "
                       f"{lock['floor']:g} under the {name}-ONLY lock ({lock['why']})")
            return
        lock["floor"] = min(lock["floor"] or 0.0, max(signed, 0.0))

    def _check_fill_side(self, side: str, units: float, key: str) -> None:
        """EVERY venue fill, the moment it is booked: under a decided
        direction lock a fill the other way can only have grown the exposure
        or flipped it, whatever any position figure says - HALT. Orders
        already on their way when the lock took its side may fill for
        LOCK_SETTLE_S."""
        lock = getattr(self, "dir_lock", None)
        if (not LIVE_TRADING or lock is None or lock["side"] is None
                or getattr(self, "_halt_reason", None)
                or time.time() < (lock["settle_until"] or 0.0)):
            return
        if side != lock["side"]:
            self._halt(f"{key} FILLED a {side} of {units:g} {UNIT_LABEL} under the "
                       f"{lock['side'].upper()}-ONLY lock ({lock['why']}) — the exposure grew "
                       f"or flipped")
            return
        # the right way: it may not take more than the last read left. A fill
        # that landed by a read may already be in it (the anchor's own doubt,
        # _anchor_uncertain) - not counted twice; the next read re-bases
        left = lock.get("left")
        if left is None or getattr(self, "_anchor_uncertain", False):
            return
        lock["left"] = left - units
        if lock["left"] < -self._lock_tolerance():
            self._halt(f"{key} FILLED a {side} of {units:g} {UNIT_LABEL} with only {left:g} "
                       f"left to close under the {lock['side'].upper()}-ONLY lock "
                       f"({lock['why']}) — it crossed zero and opened the opposite position")

    def _direction_blocked(self, key: str, side: str) -> bool:
        """True = this venue order is NOT sent: the bot has halted, or it is
        the wrong way for the close-only lock."""
        why = getattr(self, "_halt_reason", None)
        if why:
            self._log_once("halted_send", f"skip {key}: the bot HALTED ({why})")
            return True
        why = getattr(self, "_loss_paused", None)
        if why:
            self._log_once("paused_send", f"skip {key}: PAUSED ({why})")
            return True
        lock = getattr(self, "dir_lock", None)
        if lock is None or lock["side"] is None or side == lock["side"]:
            return False
        self._log_once(f"dir_lock_{key}_{side}",
                       f"skip {key}: a {side} — the bot is {lock['side'].upper()}-ONLY "
                       f"({lock['why']}); close-only never flips the direction")
        return True

    def _halt(self, why: str) -> None:
        """Trading OFF for the rest of this run (the operator's rule,
        2026-11-18: never crash the bot). The bot keeps running - heartbeat,
        report, hedging of fills already done, the reconciler - but its
        resting orders are taken down and NO venue order is sent or amended
        again, exits included (:meth:`_direction_blocked`, :meth:`_amend`,
        :meth:`_desired_orders`). The position and its hedge are left as
        they are. A restart clears it."""
        if getattr(self, "_halt_reason", None):
            return
        self._halt_reason = why
        _alert("critical", "TRADING HALTED",
               f"{why}. Open orders cancelled, no order sent until a restart; the "
               f"position and its hedge are left as they are.", "halt")
        _log(f"CRITICAL: TRADING HALTED — {why}. The bot keeps running but sends no order "
             f"(exits included); its open orders are cancelled, the position and its "
             f"{SYMBOL_MT5} hedge left as they are. Check {SYMBOL_VENUE} against the hedge "
             f"(magic {MT5_MAGIC}); a restart re-enables trading")

    # ── risk controls (daily limits + margin de-risk; see atjte.engines.common.risk) ──
    def _capital_usd(self) -> Optional[float]:
        """The strategy's capital: venue margin equity + MT5 equity in USD
        (None while either is unknown). A spot account has no margin equity:
        its valued holdings stand in (2026-12-07: without them every '%'
        limit on the capital was silently OFF on spot, USDC/EUR's '1%' max
        drawdown among them)."""
        v, m = self.venue_margin_equity, self._mt5_equity_usd()
        if v is None and not self.is_perp:
            v = self._venue_value_usd()
        return None if v is None or m is None else float(v) + float(m)

    def _max_daily_loss(self) -> Optional[float]:
        """MAX_DAILY_LOSS_USD in USD: as written, or ('2%') that % of the
        capital taken once per risk day (:meth:`_day_base`)."""
        return self._limit("MAX_DAILY_LOSS_USD", MAX_DAILY_LOSS_USD)

    def _limit(self, name: str, value) -> Optional[float]:
        """A limit in its own currency, as the gates compare it: an amount as
        written, or a percentage of its base (LIMIT_BASE) at the day's start.
        Logged once per day for a percentage, with what it came to."""
        if not limit_pct(name):
            return pct_limit(value, None, name)
        base = self._day_base(LIMIT_BASE[name])
        out = pct_limit(value, base, name)
        seen = self.__dict__.setdefault("_limit_logged", {})
        if out is not None and seen.get(name) != self.day.date:
            seen[name] = self.day.date
            _log(f"{name}: {float(value):g}% of the day's {LIMIT_BASE[name]} "
                 f"{base:,.2f} = {out:,.2f} for {self.day.date}")
        return out

    def _day_base(self, kind: str) -> Optional[float]:
        """What a '%' limit is a percentage of, taken ONCE per risk day (the
        day's first reading) and kept with the day's book, so a restart keeps
        it: ``capital`` = Quote equity + Hedge equity in USD (the daily loss
        and volumes), ``venue`` = the Quote account's margin equity, ``mt5`` =
        the Hedge account's equity (its own currency). None until read."""
        self._roll_day()                # a new day takes a new base
        bases = self.day.bases
        hit = bases.get(kind)
        if hit is not None:
            return hit
        live = {"capital": self._capital_usd,
                "venue": lambda: getattr(self, "venue_margin_equity", None),
                "mt5": lambda: getattr(self, "mt5_equity_ccy", None)}[kind]()
        if live is None or float(live) <= 0:
            return None
        bases[kind] = float(live)
        return float(live)

    def _risk_banner(self) -> None:
        """Startup lines for the risk controls — what is armed, what is off,
        and where today's book stands after the state was recovered."""
        limits = []
        if MAX_DAILY_DRAWDOWN_USD:
            limits.append(f"max drawdown {float(MAX_DAILY_DRAWDOWN_USD):g}"
                          + ("% of the day's capital" if limit_pct("MAX_DAILY_DRAWDOWN_USD")
                             else " USD") + " below the day's high PnL")
        if MAX_DAILY_LOSS_USD:
            limits.append(f"max daily loss {float(MAX_DAILY_LOSS_USD):g}"
                          + ("% of the day's capital" if limit_pct("MAX_DAILY_LOSS_USD")
                             else " USD"))
        if MAX_DAILY_VENUE_VOLUME_USD:
            limits.append(f"max daily Quote volume {float(MAX_DAILY_VENUE_VOLUME_USD):,.6g}"
                          + ("% of the day's capital"
                             if limit_pct("MAX_DAILY_VENUE_VOLUME_USD") else " USD"))
        if MAX_DAILY_MT5_VOLUME_USD:
            limits.append(f"max daily Hedge volume {float(MAX_DAILY_MT5_VOLUME_USD):,.6g}"
                          + ("% of the day's capital"
                             if limit_pct("MAX_DAILY_MT5_VOLUME_USD") else " USD"))
        if UNITS_LEGACY:
            _log("units: " + ", ".join(f"{n} {_units.literal(_cfg(n), UNITS[n])}"
                                       for n in UNITS_LEGACY)
                 + " - read in bps / % because the strategy-wide SPREAD_UNIT / RISK_UNIT "
                   "says so; write the unit into each value instead (Save on the panel's "
                   "settings form does it)")
        day_label = f"day in {RISK_TZ_LABEL}"
        if limits:
            _log(f"daily limits ({day_label} {self.day.date}): {', '.join(limits)} — "
                 f"a breach latches CLOSE-ONLY until the day rolls; PnL is "
                 f"MARKED TO MARKET (realized: closing fills + settled funding, both "
                 f"legs, less venue fees and MT5 commission + swap; plus the open "
                 f"position's move since the day began); realized today so far: "
                 f"{self.day.pnl():+.2f} USD (costs {self.day.costs_usd:+.2f}), volume "
                 f"{self.day.venue_volume_usd:,.0f} (perp) / "
                 f"{self.day.mt5_volume_usd:,.0f} (MT5) USD")
        else:
            _log(f"daily limits: off (MAX_DAILY_LOSS_USD / "
                 f"MAX_DAILY_VENUE_VOLUME_USD / MAX_DAILY_MT5_VOLUME_USD all None)")
        derisk = []
        if DERISK_VENUE_AVAILABLE_MARGIN_USD:
            derisk.append(f"venue available margin < "
                          f"{float(DERISK_VENUE_AVAILABLE_MARGIN_USD):g}"
                          + ("% of the day's equity"
                             if limit_pct("DERISK_VENUE_AVAILABLE_MARGIN_USD") else " USD"))
        if DERISK_VENUE_LIQ_DISTANCE_PCT:
            derisk.append(f"liquidation distance < {float(DERISK_VENUE_LIQ_DISTANCE_PCT):g}%"
                          + (" of the entry -> liquidation cushion"
                             if LIQ_DISTANCE_BASE == "entry" else " of mark"))
        if DERISK_MT5_MARGIN_LEVEL:
            derisk.append(f"MT5 margin level < {float(DERISK_MT5_MARGIN_LEVEL):g}%")
        if DERISK_MT5_FREE_MARGIN:
            derisk.append(f"MT5 free margin < {float(DERISK_MT5_FREE_MARGIN):g}"
                          + ("% of the day's equity" if limit_pct("DERISK_MT5_FREE_MARGIN")
                             else ""))
        if DERISK_VENUE_EXCESS_LIQUIDITY_USD:
            derisk.append(f"Quote excess liquidity (now or at the next margin change) < "
                          f"{float(DERISK_VENUE_EXCESS_LIQUIDITY_USD):g}"
                          + ("% of the day's equity"
                             if limit_pct("DERISK_VENUE_EXCESS_LIQUIDITY_USD") else " USD"))
        if CLOSE_BEFORE_DELIVERY_DAYS:
            derisk.append(f"{float(CLOSE_BEFORE_DELIVERY_DAYS):g} days before the "
                          f"contract's first delivery day")
        if CLOSE_BEFORE_DELIVERY_DATE:
            derisk.append(f"from {CLOSE_BEFORE_DELIVERY_DATE:%Y-%m-%d %H:%M} UTC (a dated "
                          f"future: CLOSE_BEFORE_DELIVERY_DATE)")
        _log(f"margin de-risk: {'; '.join(derisk)} -> exit the position with "
             f"reduce-only maker orders at the touch, then CLOSE-ONLY sticky "
             f"until this bot is restarted"
             if derisk else "margin de-risk: off (DERISK_* all None)")

    def _roll_day(self) -> None:
        """Roll the day's risk book at the day boundary (midnight in the ACP
        timezone, :func:`_risk_zone`): the counters AND the sticky limit latches
        reset — a new day starts with a clean book. The de-risk latch is not
        one of them: that one survives the roll (it survives everything but a
        restart)."""
        if self.day.roll(_day()):
            # the open position's unrealized at the boundary is the new day's
            # baseline — taken here, before the fill that may have rolled the
            # day is booked against the ledgers
            self.day.unrealized_open_usd = self._unrealized_now()
            self.risk_open_change_usd = None
            _log(f"new day {self.day.date} ({RISK_TZ_LABEL}) — "
                 f"daily risk counters and limit latches reset")

    def _unrealized_now(self) -> Optional[float]:
        """Both legs marked at the bot's own prices, plus the accrued
        funding; None when an open leg cannot be priced."""
        try:
            mark = self.mark_px or (self.venue_ticker.mid if self.venue_ticker else None)
            u = combined_unrealized(self.venue_ledger, mark, self.mt5_ledger,
                                    self.mt5_mid_k, self.venue_ufunding)
            return None if u is None else u * self._q2usd()
        except Exception:
            return None

    def _q2usd(self) -> float:
        """USD per unit of the venue's QUOTE currency (2026-12-01). The
        ledgers book in the venue's price numbers, which on USDC/EUR are
        EUR: the day's PnL and volumes were EUR labelled USD. 1.0 for a USD
        (or USD-stable) quote; else <CCY>USD / USD<CCY> from the hedge
        terminal, re-read at most once a minute. No rate: the last one, else
        1.0 with a warning (the old behaviour)."""
        ccy = str(getattr(getattr(self, "venue", None), "quote", "") or "").upper()
        if not ccy or ccy in _reporting.STABLE_USD:
            return 1.0
        now = time.time()
        hit = self.__dict__.get("_q2usd_hit")
        if hit is not None and now - hit[1] < 60.0:
            return hit[0]
        rate = None
        try:
            found = _reporting.resolve_fx_symbol(self.mt5, ccy)
            if found is not None:
                sym, inverse = found
                t = self.mt5.get_ticker(sym)
                mid = (float(t.bid) + float(t.ask)) / 2.0
                if mid > 0:
                    rate = 1.0 / mid if inverse else mid
        except Exception:                                   # noqa: BLE001
            rate = None
        if rate is None:
            if hit is not None:
                return hit[0]
            self._log_once("q2usd", f"WARNING: no {ccy}USD rate on the hedge terminal -- "
                                    f"{SYMBOL_VENUE}'s daily PnL and volume are counted in "
                                    f"{ccy} as if USD until one is read")
            return 1.0
        if hit is None:
            _log(f"daily limits: {SYMBOL_VENUE} is quoted in {ccy} -- its PnL and volume "
                 f"are counted in USD at {rate:.5f} USD per {ccy} (re-read every minute)")
        self.__dict__["_q2usd_hit"] = (rate, now)
        return rate

    def _mt5_px(self, side: OrderSide) -> float:
        """The MT5 price a hedge of ``side`` trades at: the cached tick, else
        a fresh read (at startup no tick is cached yet -- 2026-12-01 the
        startup hedge was neither reserved nor booked). 0.0 = unknown."""
        px = float((self.xau_ask if side is OrderSide.BUY else self.xau_bid) or 0.0)
        if px > 0:
            return px
        try:
            t = self.mt5.get_ticker(SYMBOL_MT5)
            return float((t.ask if side is OrderSide.BUY else t.bid) or 0.0)
        except Exception:                                   # noqa: BLE001
            return 0.0

    def _seed_ledgers(self) -> None:
        """Point both average-cost ledgers at what the venues actually hold
        (startup): the perp ledger at the venue's position and entry price,
        the MT5 ledger at the magic-tagged hedge book and its open price.

        A ledger reloaded from ``position_state.json`` whose position still
        matches the venue is KEPT — its basis is what the realized PnL of
        the next closing fill will be measured against, so continuity across
        a restart matters more than re-deriving it. A mismatch (traded while
        the bot was down, a manual position) re-seeds from the venue, which
        is logged loudly: it moves the basis, and with it the realized PnL
        the daily loss limit will book on the closing fills.

        A mismatch is anything past HALF a leg's own size step — less than
        that is rounding, a step or more is a position. The tolerance was
        once the venue's minimum order, which on a whole-contract future is
        one contract (100 oz on GC): GC Feb-27 2026-11-18 lost a 1-lot hedge
        from its saved ledger in a crash, the restart found the ledger 100 oz
        off the real MT5 book and kept it, and the phantom lot's mark drove
        the daily loss limit for the rest of the day."""
        rebased = []
        venue = self.venue_pos_units
        venue_step = float(getattr(self.venue, "amount_step", 0.0) or 0.0)
        tol = max(0.5 * venue_step, POS_EPS)
        mt5_tol = max(0.5 * float(getattr(self, "volume_step", 0.0) or 0.0)
                      * float(getattr(self, "contract_size", 0.0) or 0.0), POS_EPS)
        if venue is not None and abs(self.venue_ledger.inv_units - venue) >= tol:
            rebased.append(f"perp {self.venue_ledger.inv_units:+.4f} -> {venue:+.4f} units")
            self.venue_ledger.seed(venue, self.venue_entry_px or self.mark_px
                                  or (self.venue_ticker.mid if self.venue_ticker else None))
        mt5_units, mt5_px = self._read_mt5_book()
        if abs(self.mt5_ledger.inv_units - mt5_units) >= mt5_tol:
            rebased.append(f"MT5 {self.mt5_ledger.inv_units:+.4f} -> {mt5_units:+.4f} units")
            self.mt5_ledger.seed(mt5_units, mt5_px or self.mt5_mid_k)
        if rebased:
            # a new basis moves the unrealized figure: the day's open move is
            # re-based at the next priced reading (it starts again from 0)
            self.day.unrealized_open_usd = None
            _log(f"risk ledgers re-seeded from the venues ({'; '.join(rebased)}) — "
                 f"realized PnL from here is measured against the venue basis "
                 f"(booked so far today: {self.day.realized_usd:+.2f} USD); the "
                 f"daily loss's open move is re-based at the next mark")

    def _accrue_funding(self) -> None:
        """Recognise each funding period that settles. PERPETUAL ONLY — spot
        pays no funding, and the whole path is skipped there.

        The ws ticker carries the next funding timestamp; when it moves on,
        the accrual last read on the position (``unrealizedFunding``,
        refreshed with the balances) has been paid or received, so it moves
        from the position's unrealized into the day's realized — the total
        does not jump, it just stops being reversible. The position is then
        re-read promptly so the new period's accrual replaces the settled
        one."""
        if not self.is_perp:
            return
        settled = funding_settled(self._funding_next_ms, self.next_funding_ms,
                                  self._ufunding_last)
        if settled:
            self._roll_day()
            self.day.funding_usd += settled
            # the accrual just moved into the realized funding: not counted
            # twice by the daily loss's open move until the re-read below
            self.venue_ufunding = 0.0
            self._bal_dirty = True     # re-read the position: ufunding restarted
            self._persist_position()   # keep the day's book across a restart
            # into the REPORT too: funding is a real cash flow on a perp and
            # belongs in the day it was charged, but it never arrives as a
            # fill, so without its own record every reader missed it
            if getattr(self, "reporter", None) is not None:
                try:
                    self.reporter.record_funding(_reporting.funding_record(
                        EXCHANGE_ID, ts=time.time(), usd=settled,
                        symbol=SYMBOL_VENUE))
                except Exception as e:      # never in the hedge's way
                    self._log_once("report_funding",
                                   f"warning: funding not reported: "
                                   f"{type(e).__name__}: {e}")
            _log(f"funding settled: {settled:+.4f} USD "
                 f"(day total {self.day.funding_usd:+.4f})")
        if self.next_funding_ms is not None:
            self._funding_next_ms = self.next_funding_ms
        if self.venue_ufunding is not None:
            self._ufunding_last = self.venue_ufunding

    def _poll_funding_history(self, now: float) -> None:
        """Book the venue's funding PAYMENTS from its own history, on a venue
        that pays funding as cash and shows no accrual on the position to
        watch (``_accrue_funding`` needs Kraken Futures' ``unrealizedFunding``
        — Hyperliquid has none, so its hourly funding was never booked and
        read +0.00 on every page). Every ``FUNDING_POLL_S`` the history since
        the last read, less an overlap, is read through the gateway; each
        payment is recorded once (keyed by symbol + time) in the report, and
        today's go into the day's risk book. Perpetual only; a venue whose
        gateway serves no such history is left to the accrual path."""
        if not self.is_perp or self.venue_ufunding is not None:
            return
        ex = self.venue.exchange
        if not (getattr(ex, "has", {}) or {}).get("fetchFundingHistory"):
            return
        if now - self._funding_poll_t < FUNDING_POLL_S:
            return
        self._funding_poll_t = now
        since = (self._funding_since - FUNDING_OVERLAP_S
                 if self._funding_since is not None else now - FUNDING_FIRST_LOOKBACK_S)
        try:
            rows = ex.fetch_funding_history(SYMBOL_VENUE, since=int(since * 1000))
        except Exception as e:
            self._log_once("funding_history", f"warning: funding history not read "
                                              f"({type(e).__name__}: {e})")
            return
        self._last_msgs.pop("funding_history", None)
        self._funding_since = now
        rep = getattr(self, "reporter", None)
        today = _day()
        for r in rows or ():
            ts_ms, amount = r.get("timestamp"), r.get("amount")
            if ts_ms is None or amount is None or (r.get("symbol") or SYMBOL_VENUE) != SYMBOL_VENUE:
                continue
            ts, usd = float(ts_ms) / 1000.0, float(amount)
            new = rep is None or rep.record_funding(_reporting.funding_record(
                EXCHANGE_ID, ts=ts, usd=usd, symbol=SYMBOL_VENUE,
                id=f"funding:{SYMBOL_VENUE}:{int(ts_ms)}"))
            if new and _day(ts) == today:
                self._roll_day()
                self.day.funding_usd += usd
                _log(f"funding paid by {EXCHANGE_ID}: {usd:+.4f} USD "
                     f"(day total {self.day.funding_usd:+.4f})")

    def _refresh_swap(self, now: float) -> None:
        """Re-read the MT5 symbol's swap terms every :data:`SWAP_REFRESH_S`:
        brokers revise swaps, and the report should show today's. A failed
        read keeps the last terms (logged once)."""
        if getattr(self, "venue_swap", None) is None and self._mt5_quote_client() is not None:
            self._refresh_venue_swap()             # at start, then with the hedge's
        if now - getattr(self, "_swap_t", now) < SWAP_REFRESH_S:
            if not hasattr(self, "_swap_t"):
                self._swap_t = now                 # read at start already
            return
        self._swap_t = now
        self._refresh_venue_swap()
        try:
            terms = _reporting.swap_terms(
                self.mt5.get_symbol_specs(SYMBOL_MT5).get("raw") or {})
        except Exception as e:
            self._log_once("swap_terms", f"warning: MT5 swap terms not re-read "
                                         f"({type(e).__name__}: {e})")
            return
        self._last_msgs.pop("swap_terms", None)
        if terms and terms != getattr(self, "mt5_swap", None):
            if getattr(self, "mt5_swap", None):
                _log(f"MT5 swap terms changed: {self.mt5_swap} -> {terms}")
            self.mt5_swap = terms

    def _refresh_venue_swap(self) -> None:
        """An MT5 quote leg's swap terms (its symbol's, on its own terminal),
        for the report's venue block: the Open Positions table annualizes them
        like the hedge's (2026-11-18: XAUUSD247.i's rate was blank). Other
        venues have funding instead; a failed read keeps the last terms."""
        client = self._mt5_quote_client()
        gw = getattr(client, "gateway", None)
        if gw is None:
            return
        try:
            terms = _reporting.swap_terms(gw.get_symbol_specs(SYMBOL_VENUE).get("raw") or {})
        except Exception as e:                              # noqa: BLE001
            self._log_once("venue_swap_terms", f"warning: {SYMBOL_VENUE} swap terms not read "
                                               f"({type(e).__name__}: {e})")
            return
        self._last_msgs.pop("venue_swap_terms", None)
        if terms:
            self.venue_swap = terms

    def _refresh_risk(self, now: float) -> None:
        """Re-measure the day's PnL and volumes, apply the daily limits and
        the margin de-risk trigger. Runs on the slow tick; the figures are
        accumulated as the bot trades, so unlike ``sample_project``'s
        30 s ``get_daily_pnl_usd`` poll this costs no venue round-trip."""
        try:
            from atjte.gateways.fix.client import risk_halt
            gw_halt = risk_halt()
        except Exception:                                    # noqa: BLE001
            gw_halt = None
        if gw_halt:
            # the gateway's own risk limit (atjte.gateways.risk) refused an
            # order: none will pass until its next day or a reset — stop here too
            self._halt(f"the gateway's risk limit — {gw_halt[:300]}")
        self._roll_day()
        self._accrue_funding()
        self._poll_funding_history(now)
        # the funding RATES of the last 7 days (engines.arb.funding_rates)
        from atjte.engines.arb import funding_rates as _funding_rates
        _funding_rates.poll(self, now, SYMBOL_VENUE, self._log_once)
        self._refresh_swap(now)
        mark = self.mark_px or (self.venue_ticker.mid if self.venue_ticker else None)
        # a leg holding a position with no basis (the venue reported no entry
        # price when it was seeded) would mis-book the realized PnL of its
        # next closing fill: give it the live mark once
        for ledger, px, what in ((self.venue_ledger, mark, "perp"),
                                 (self.mt5_ledger, self.mt5_mid_k, "MT5")):
            if abs(ledger.inv_units) > POS_EPS and ledger.avg_cost <= 0 and px:
                ledger.seed(ledger.inv_units, px)
                _log(f"risk: {what} ledger had no basis for its "
                     f"{ledger.inv_units:+.4f} units — marked at {px:g}")
        # the loss limit is mark-to-market: realized today + the open
        # position's move since the day began. An unpriceable leg keeps the
        # last priced move (a missing mark never shrinks a loss already seen)
        self.risk_unrealized_usd = self._unrealized_now()
        move = open_change(self.day, self.risk_unrealized_usd)
        if move is not None:
            self.risk_open_change_usd = move
        self.risk_pnl_usd = self.day.pnl() + (self.risk_open_change_usd or 0.0)
        self._loss_hard_stop(self.risk_pnl_usd, self._max_daily_loss())
        reasons = daily_limit_reasons(self.day, self.risk_pnl_usd,
                                      self._max_daily_loss(),
                                      self._limit("MAX_DAILY_VENUE_VOLUME_USD",
                                                  MAX_DAILY_VENUE_VOLUME_USD),
                                      self._limit("MAX_DAILY_MT5_VOLUME_USD",
                                                  MAX_DAILY_MT5_VOLUME_USD))
        dd = drawdown_reason(self.day, self.risk_pnl_usd,
                             self._limit("MAX_DAILY_DRAWDOWN_USD", MAX_DAILY_DRAWDOWN_USD))
        if dd:
            reasons.append(dd)
        if reasons != self.risk_reasons:
            for r in reasons:
                if r not in self.risk_reasons:
                    _log(f"RISK: {r} — CLOSE-ONLY for the rest of the day "
                         f"(exits keep quoting; the day roll clears it)")
                    _alert("warning", "daily limit, close-only",
                           f"{r} — close-only for the rest of the day", f"risk:{r[:40]}")
            self.risk_reasons = reasons
            self._persist_position()    # the latches survive a restart
        self.delivery_close_reason = self._delivery_close(now)
        self._update_derisk()           # ... then compose the gate from BOTH
        self._update_gate_reasons()

    def _update_derisk(self) -> None:
        """Arm the margin de-risk latch (``DERISK_*``). Armed, it replaces
        the whole strategy order set with one reduce-only maker order at the
        touch (:meth:`_flatten_orders`) until the position is flat; the
        MT5 hedge unwinds with it through the normal per-fill hedging, and
        once flat nothing is quoted at all — the strategy stays off the book.

        **Sticky until the process restarts**, exactly like
        ``sample_project``'s ``_risk_latched``: every figure that arms it
        recovers as the position is unwound (a flat account reports no
        liquidation price at all), so releasing on the live signal would let
        the bot re-open into the risk it just escaped. Clearing it is a
        human's decision — look at the account, then restart the bot."""
        pos = self._position_units()
        self.liq_distance_pct = liq_distance_pct(
            pos, self.mark_px, self.venue_liq_px,
            entry=self.venue_entry_px if LIQ_DISTANCE_BASE == "entry" else None)
        if LIQ_DISTANCE_BASE == "entry" and not self.venue_entry_px:
            self.liq_distance_pct = None    # no entry price: the measure cannot arm
        reasons = derisk_reasons(
            pos, venue_available=self.venue_available_margin,
            venue_available_min=self._limit("DERISK_VENUE_AVAILABLE_MARGIN_USD",
                                            DERISK_VENUE_AVAILABLE_MARGIN_USD),
            liq_pct=self.liq_distance_pct, liq_pct_min=DERISK_VENUE_LIQ_DISTANCE_PCT,
            mt5_level=self.mt5_margin_level, mt5_level_min=DERISK_MT5_MARGIN_LEVEL,
            mt5_free=self.mt5_free_margin,
            mt5_free_min=self._limit("DERISK_MT5_FREE_MARGIN", DERISK_MT5_FREE_MARGIN),
            excess=getattr(self, "venue_excess_liquidity", None),
            excess_ahead=getattr(self, "venue_excess_ahead", None),
            excess_min=self._limit("DERISK_VENUE_EXCESS_LIQUIDITY_USD",
                                   DERISK_VENUE_EXCESS_LIQUIDITY_USD))
        # a dated future inside CLOSE_BEFORE_DELIVERY_DAYS: closed like any
        # threshold (the venue would otherwise close it, or deliver)
        dlv = getattr(self, "delivery_close_reason", None)
        if dlv and abs(pos) >= max(self.amount_min, POS_EPS):
            reasons = reasons + [dlv]
        floor = max(self.amount_min, POS_EPS)
        if (DERISK_PARTIAL and self.derisk_active and not reasons
                and getattr(self, "derisk_done_units", 0.0) >= floor and abs(pos) >= floor
                and self._derisk_settled()):
            self._derisk_release(pos)
            return
        if reasons and not self.derisk_active and not self._derisk_confirmed(reasons, dlv):
            return
        if reasons and not self.derisk_active:
            self.derisk_active = True
            self.derisk_since = _utcnow()
            self.derisk_reasons = reasons
            self.derisk_side = "sell" if pos > 0 else "buy"
            self.derisk_total_units = abs(pos)
            self.derisk_done_units = 0.0
            self.derisk_stopped = None
            _log(f"LIQUIDATION THRESHOLD: {'; '.join(reasons)} — cancelling the strategy's "
                 f"quotes and exiting {pos:+.4f} units with reduce-only maker orders "
                 f"at the touch; the MT5 hedge follows. CLOSE-ONLY, sticky until "
                 f"this bot is restarted. {self._margin_figures()}")
        elif reasons:
            self.derisk_reasons = reasons
        if not reasons:
            self._derisk_unconfirmed()
        if self.derisk_active and abs(pos) < max(self.amount_min, POS_EPS):
            self._log_once("derisk_flat",
                           f"LIQUIDATION THRESHOLD: Quote position flat (hit at "
                           f"{self.derisk_since}) — nothing is quoted; the latch "
                           f"stays until this bot is restarted")

    def _derisk_settled(self) -> bool:
        """DERISK_PARTIAL: True once a balance read taken at least
        DERISK_CONFIRM_S after the forced exit's last fill exists (or it has
        not filled yet) — the margin figures then include that fill, so they
        may judge whether the next order is needed."""
        fill_t = float(getattr(self, "_derisk_fill_t", 0.0) or 0.0)
        return (not fill_t
                or float(getattr(self, "_bal_t", 0.0) or 0.0) >= fill_t + DERISK_CONFIRM_S)

    def _derisk_release(self, pos: float) -> None:
        """DERISK_PARTIAL: the margin recovered after a forced-exit fill —
        stop the forced exit and leave what is left of the position to the
        strategy's own exits. CLOSE-ONLY stays on until the bot is restarted
        (``derisk_released``, :meth:`_update_gate_reasons`): no entry may
        re-open into the risk that armed it."""
        was = list(self.derisk_reasons)
        self.derisk_active = False
        self.derisk_released = was
        self.derisk_stopped = None
        self._derisk_seen = None
        self._exit_taking = False
        _log(f"LIQUIDATION THRESHOLD (partial): closed {self.derisk_done_units:g} of "
             f"{self.derisk_total_units:g} {UNIT_LABEL} and the margin has recovered "
             f"({'; '.join(was)} no longer breached) — the forced exit stops; "
             f"{pos:+.4f} {UNIT_LABEL} stays on with its strategy exits. CLOSE-ONLY "
             f"until this bot is restarted. {self._margin_figures()}")

    def _derisk_confirmed(self, reasons: list, dlv) -> bool:
        """A threshold reading arms the forced exit only once a LATER balance
        read, at least DERISK_CONFIRM_S on, still breaches it: one terminal
        figure can be wrong (2026-11-18 18:59:56: the IC hedge account's
        margin level read 138% while its equity and margin said ~54,000%),
        and the forced exit sells the book at the touch. A dated contract's
        delivery close needs no second read: the calendar is not a reading."""
        if DERISK_CONFIRM_S <= 0 or (dlv and dlv in reasons and len(reasons) == 1):
            return True
        seen = getattr(self, "_derisk_seen", None)
        bal_t = float(getattr(self, "_bal_t", 0.0) or 0.0)
        if seen is None:
            self._derisk_seen = (bal_t, list(reasons))   # re-read DERISK_CONFIRM_S on
            _log(f"LIQUIDATION THRESHOLD reading: {'; '.join(reasons)} — re-reading before "
                 f"acting ({DERISK_CONFIRM_S:g}s; one reading arms nothing). "
                 f"{self._margin_figures()}")
            return False
        if bal_t - seen[0] < DERISK_CONFIRM_S:
            return False
        return True

    def _derisk_unconfirmed(self) -> None:
        """A threshold reading that the next read did not repeat."""
        seen = getattr(self, "_derisk_seen", None)
        if seen is not None and not self.derisk_active:
            _log(f"LIQUIDATION THRESHOLD not confirmed: {'; '.join(seen[1])} was not read "
                 f"again — nothing armed. {self._margin_figures()}")
        self._derisk_seen = None

    def _margin_figures(self) -> str:
        """The figures a threshold judged, for the log (none of them secret)."""
        f = lambda v: "?" if v is None else f"{float(v):,.2f}"          # noqa: E731
        return (f"[hedge: level {f(self.mt5_margin_level)}%, free {f(self.mt5_free_margin)}, "
                f"equity {f(getattr(self, 'mt5_equity_ccy', None))} | quote: available "
                f"{f(self.venue_available_margin)}, liq distance {f(self.liq_distance_pct)}%]")

    def _derisk_allowance(self, side: str, size: float) -> Optional[float]:
        """The forced exit trades ONE way and at most what it set out to
        close: the side and the position fixed when it armed, plus one order
        of slack. An order the other way, or past that total, is not a
        forced exit any more but a new position - the position figure is
        wrong - so the forced exit STOPS (ERROR, nothing more sent; the
        latch keeps entries off) and a human looks. 2026-11-18 19:02: it sold
        26 oz, then kept trading 1 oz back and forth for 40 minutes."""
        if getattr(self, "derisk_stopped", None):
            return None
        want = getattr(self, "derisk_side", None)
        if want is None:
            return size
        pos = self._position_units()
        if side != want:
            self._derisk_stop(f"the position reads {pos:+g} {UNIT_LABEL}: a {side} would "
                              f"reverse the forced exit, which is {want}ing the "
                              f"{self.derisk_total_units:g} {UNIT_LABEL} held when it armed")
            return None
        try:
            slack = float(self._clip_units() or 0.0)
        except Exception:                                   # noqa: BLE001
            slack = 0.0
        left = self.derisk_total_units + max(slack, self.amount_min) - self.derisk_done_units
        if left < max(self.amount_min, POS_EPS) - POS_EPS:
            self._derisk_stop(f"it has {'sold' if want == 'sell' else 'bought'} "
                              f"{self.derisk_done_units:g} of the "
                              f"{self.derisk_total_units:g} {UNIT_LABEL} held when it armed, "
                              f"and the position still reads {pos:+g}")
            return None
        if size > left:
            size = self.venue.amount_to_precision(left)
        return size if size >= max(self.amount_min, POS_EPS) else None

    def _derisk_stop(self, why: str) -> None:
        self.derisk_stopped = why
        _log(f"ERROR: LIQUIDATION THRESHOLD exit STOPPED — {why}. Nothing more is sent: "
             f"check {SYMBOL_VENUE} against the {SYMBOL_MT5} hedge (magic {MT5_MAGIC}), "
             f"close what is left by hand, then restart the bot")

    def _delivery_date(self) -> Optional[datetime]:
        """When the quoting contract delivers: the market's first delivery
        day (the IBKR gateway's ``firstDeliveryDate``, else the first weekday
        of its ``contractMonth``), else its expiry; None for a market with
        neither (a perpetual, spot). A strategy type that knows better (grid
        futures: ``CONVERGENCE_DATE``) overrides it."""
        try:
            m = self.venue.exchange.market(self.venue.symbol) or {}
        except Exception:                                   # noqa: BLE001
            return None
        info = m.get("info") or {}
        first = info.get("firstDeliveryDate")
        if not first and info.get("contractMonth"):
            from ..common.delivery import first_delivery_day
            d = first_delivery_day(info["contractMonth"])
            first = d.strftime("%Y%m%d") if d else None
        if first:
            try:
                d = datetime.strptime(str(first)[:8], "%Y%m%d")
                return d.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        ms = m.get("expiry")
        if ms:
            return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
        return None

    def _delivery_close(self, now: float) -> Optional[str]:
        """The reason to close a dated future before delivery, or None:
        inside ``CLOSE_BEFORE_DELIVERY_DAYS`` of :meth:`_delivery_date` the
        position is closed (through the liquidation threshold's exit) and no
        entry rests; likewise from ``CLOSE_BEFORE_DELIVERY_DATE`` on, whichever
        comes first. Off, or a market that never delivers: None."""
        try:
            days = float(CLOSE_BEFORE_DELIVERY_DAYS) if CLOSE_BEFORE_DELIVERY_DAYS else 0.0
        except (TypeError, ValueError):
            days = 0.0
        on = CLOSE_BEFORE_DELIVERY_DATE
        if days <= 0 and on is None:
            return None
        when = self._delivery_date()
        if when is None:
            return None             # a perpetual or spot never delivers
        if on is not None and now >= on.timestamp():
            return (f"close date {on:%Y-%m-%d %H:%M} UTC reached "
                    f"(CLOSE_BEFORE_DELIVERY_DATE; the contract delivers "
                    f"{when.strftime('%Y-%m-%d')})")
        if days <= 0:
            return None
        left = (when.timestamp() - now) / 86400.0
        if left > days:
            return None
        return (f"Quote contract delivers {when.strftime('%Y-%m-%d')} "
                f"({left:.1f} days, CLOSE_BEFORE_DELIVERY_DAYS {days:g})")

    def _flatten_orders(self) -> list[DesiredOrder]:
        """The liquidation-threshold exit's order set, by LIQUIDATION_EXIT_MODE: one
        maker order pegged at the touch (:meth:`_flatten_maker`), or capped
        chunks (:meth:`_flatten_chunk`). A market-pair strategy rests
        nothing, so it always chunks.

        DERISK_PARTIAL: after each fill of the exit nothing more is sent
        until a balance read DERISK_CONFIRM_S later has re-judged the
        thresholds (:meth:`_update_derisk` releases the exit once they
        clear); a delivery close is never held."""
        if (DERISK_PARTIAL and not self._derisk_settled()
                and getattr(self, "delivery_close_reason", None) not in (self.derisk_reasons or [])):
            now = time.time()
            if now >= float(getattr(self, "_derisk_fill_t", 0.0) or 0.0) + DERISK_CONFIRM_S:
                self._bal_dirty = True      # the read that judges the next order
            self._log_once("derisk_partial", "LIQUIDATION THRESHOLD (partial): an exit "
                                             "order filled — re-reading the margin before "
                                             "the next one")
            return []
        self._last_msgs.pop("derisk_partial", None)
        if LIQUIDATION_EXIT_MODE == "market-chunks" or MARKET_PAIR:
            return self._flatten_chunk(time.time())
        self._exit_taking = False
        return self._flatten_maker()

    def _flatten_chunk(self, now: float) -> list[DesiredOrder]:
        """One chunk every EXIT_CHUNK_INTERVAL_S: a reduce-only limit that
        may take, priced EXIT_MAX_SLIPPAGE_BPS from the mid — what the book
        holds inside that fills, the rest is cancelled by the next pass
        (which wants nothing until the interval is up). Empty between chunks
        and while there is nothing to price off."""
        pos = self._position_units()
        k = self.venue_ticker
        if (abs(pos) < max(self.amount_min, POS_EPS) or k is None
                or self.ref_bid is None or self.ref_ask is None):
            return []
        if not getattr(self, "_exit_taking", False):
            self._exit_taking = True
            _log(f"LIQUIDATION THRESHOLD: closing {pos:+.4f} {UNIT_LABEL} in chunks every "
                 f"{EXIT_CHUNK_INTERVAL_S:g} s, each at most {EXIT_MAX_SLIPPAGE_BPS:g} bp "
                 f"from the mid" + (f" and {float(EXIT_MAX_BOOK_SHARE):g} of the book's depth"
                                    if EXIT_MAX_BOOK_SHARE else ""))
        last = getattr(self, "_exit_chunk_t", None)
        if last is not None and now - last < EXIT_CHUNK_INTERVAL_S:
            return []                  # between chunks: the last one's rest is cancelled
        if LIVE_TRADING and getattr(self, "_anchor_uncertain", False):
            self._bal_dirty = True     # the last fill is not in the figure yet: read first
            return []
        chunk = self._exit_chunk(pos, k)
        if chunk is None:
            return []
        side, price, size, depth = chunk
        size = self._derisk_allowance(side, size)
        if size is None:
            return []
        self._exit_chunk_t = now
        ref = self.ref_bid if side == "buy" else self.ref_ask
        _log(f"LIQUIDATION THRESHOLD: chunk {side} {size:g} {UNIT_LABEL} at up to {price:g} "
             f"(position {pos:+.4f}" + (f", {depth:g} within the cap in the book"
                                        if depth is not None else ", no book: order size")
             + ")")
        return [DesiredOrder(key=RISK_FLAT_KEY, side=side, purpose="exit",
                             level_index=0, level=round(price - ref, 10) + 0.0,
                             size=round(size, 8))]

    def _exit_chunk(self, pos: float, k) -> Optional[tuple]:
        """``(side, limit price, size, depth within it or None)`` of the next
        chunk, or None when nothing can be taken now (the book holds less
        than the venue's minimum inside the price cap)."""
        side = "sell" if pos > 0 else "buy"
        mid = getattr(k, "mid", None) or ((k.bid + k.ask) / 2.0 if k.bid and k.ask else None)
        if not mid:
            return None
        cap = max(EXIT_MAX_SLIPPAGE_BPS, 0.0) / 10_000.0
        price = mid * (1.0 - cap) if side == "sell" else mid * (1.0 + cap)
        size = abs(pos)
        try:
            clip = float(self._clip_units() or 0.0)
        except Exception:                                   # noqa: BLE001
            clip = 0.0
        if clip > 0:
            size = min(size, clip)
        depth = self._book_depth(side, price)
        if depth is not None and EXIT_MAX_BOOK_SHARE:
            size = min(size, depth * float(EXIT_MAX_BOOK_SHARE))
        size = self.venue.amount_to_precision(size)
        if size < max(self.amount_min, POS_EPS):
            self._log_once("exit_thin", f"LIQUIDATION THRESHOLD: the book holds "
                                        f"{depth if depth is not None else 0:g} {UNIT_LABEL} "
                                        f"within {EXIT_MAX_SLIPPAGE_BPS:g} bp of the mid — "
                                        f"waiting for the next chunk")
            return None
        self._last_msgs.pop("exit_thin", None)
        return side, price, size, depth

    def _book_depth(self, side: str, limit: float) -> Optional[float]:
        """Base units the book holds on the side a ``side`` order takes from,
        at prices no worse than ``limit`` (a sell takes bids >= it, a buy asks
        <= it). None without a book from the gateway."""
        get_book = getattr(getattr(self, "feed", None), "get_book", None)
        try:
            book = get_book() if get_book else None
        except Exception:                                   # noqa: BLE001
            book = None
        if not isinstance(book, dict):
            return None
        rows = book.get("bids") if side == "sell" else book.get("asks")
        if not rows:
            return None
        total = 0.0
        for r in rows:
            try:
                px, sz = float(r[0]), float(r[1])
            except (TypeError, ValueError, IndexError):
                continue
            if (side == "sell" and px < limit) or (side == "buy" and px > limit):
                break
            total += self.venue.to_units(sz)
        return total

    def _flatten_maker(self) -> list[DesiredOrder]:
        """The de-risk order set: ONE reduce-only post-only order of the
        strategy's order size (:meth:`_clip_units`; the whole position when
        that is smaller or unknown), priced AT THE TOUCH — join the best ask
        to sell a long, the best bid to buy back a short — and the next one
        of that size once it fills, until flat. A remainder the venue could
        not trade on its own (under its minimum) goes with the last slice.
        It is expressed as a spread level (the engine prices every order as
        ``MT5 reference + level``) recomputed from the live book on every
        pass, so the order follows the touch through the ordinary amend path
        and stays a maker order the venue cannot reject as crossing.

        Empty when there is nothing to exit or nothing to price it off —
        the pass then simply rests nothing, and the next one retries."""
        pos = self._position_units()
        size = abs(pos)
        k = self.venue_ticker
        floor = max(self.amount_min, POS_EPS)
        if (size < floor or k is None
                or self.ref_bid is None or self.ref_ask is None):
            return []
        try:
            clip = float(self._clip_units() or 0.0)
        except Exception:                                   # noqa: BLE001
            clip = 0.0
        if clip > 0 and size - clip >= floor:
            size = clip
        if pos > 0:
            side, level = "sell", k.ask - self.ref_ask
        else:
            side, level = "buy", k.bid - self.ref_bid
        size = self._derisk_allowance(side, size)
        if size is None:
            return []
        return [DesiredOrder(key=RISK_FLAT_KEY, side=side, purpose="exit",
                             level_index=0, level=_grid_lvl(level),
                             size=round(size, 8))]

    # ── trading blackouts (see atjte.engines.common.blackout) ─────────────────────────
    def _blackout_banner(self) -> None:
        """Startup lines for the two schedules and the reopen guard."""
        if REOPEN_BLACKOUT_S:
            _log(f"session-reopen blackout: no quotes for the first "
                 f"{REOPEN_BLACKOUT_S / 60:g} min after {SYMBOL_MT5} starts "
                 f"quoting again (every open, halt and the Sunday reopen)")
        if DAILY_SPECS or EVENT_SPECS:
            _log(f"trading blackouts ({BLACKOUT_TZ}): "
                 + _blackout.describe(DAILY_SPECS, EVENT_SPECS, BLACKOUT_ZONE)
                 + " — quotes come down inside a window; hedging, reconcile "
                   "and the margin gates keep running")
        elif not REOPEN_BLACKOUT_S and not HOLIDAY_SPECS \
                and not _blackout.sessions_limited(SESSIONS):
            _log("trading blackouts: off (SESSION_REOPEN_BLACKOUT_MIN 0, "
                 "DAILY_BREAKS / MACRO_EVENTS / HOLIDAYS empty, no sessions)")
        if _blackout.sessions_limited(SESSIONS):
            _log(f"trading sessions ({BLACKOUT_TZ}): "
                 + _blackout.describe_sessions(SESSIONS)
                 + " — no quotes outside them")
        if OPEN_SPECS:
            _log("market-open breaks: no quotes "
                 + ", ".join(f"{s.label} ±{s.before_s / 60:g} min" for s in OPEN_SPECS)
                 + " (Mon-Fri, each in its own clock)")
        if CALENDAR:
            soon = [e for e in CALENDAR if e.end > time.time()]
            _log(f"events calendar ({' '.join(BREAK_MARKETS) or 'no markets'}"
                 f"{', ' + BREAK_ASSET_CLASS if BREAK_ASSET_CLASS else ''}): "
                 f"{len(soon)} upcoming" + (f", next {soon[0].label}" if soon else ""))
        if HOLIDAY_SPECS:
            upcoming = [h for h in HOLIDAY_SPECS if h.end > time.time()]
            _log(f"market holidays ({BLACKOUT_TZ}): {len(upcoming)} upcoming"
                 + (f", next {upcoming[0].label}" if upcoming else ""))

    def _reopen_guard_until(self, now: Optional[float] = None) -> Optional[float]:
        """When the session-reopen guard lapses (None = not guarding). Takes
        the caller's ``now`` so one pass judges every gate on one clock."""
        if not REOPEN_BLACKOUT_S or self._session_reopen_t is None:
            return None
        until = self._session_reopen_t + REOPEN_BLACKOUT_S
        return until if until > (time.time() if now is None else now) else None

    def _refresh_blackout(self, now: float) -> None:
        """Re-evaluate the scheduled windows (slow tick). ``self.blackout``
        is the window in force and ``blackout_next`` the one after it — both
        published in the heartbeat, so a bot that is deliberately quiet never
        looks like a dead one."""
        self.blackout = _blackout.active_window(now, DAILY_SPECS, EVENT_SPECS,
                                                BLACKOUT_ZONE, sessions=SESSIONS,
                                                holidays=HOLIDAY_SPECS, opens=OPEN_SPECS)
        self.blackout_next = _blackout.next_window(now, DAILY_SPECS, EVENT_SPECS,
                                                   BLACKOUT_ZONE, sessions=SESSIONS,
                                                   holidays=HOLIDAY_SPECS, opens=OPEN_SPECS)

    def _blackout_reason(self, now: float) -> Optional[str]:
        """Why quoting is suspended right now — None when it is not.

        Checked on every pass, not only on the slow tick: the scheduled
        window is the cached one (refreshed each tick, and its start/end are
        compared here so the boundary is honoured to the pass), and the
        reopen guard is a plain timestamp."""
        w = self.blackout
        if w is not None and w.contains(now):
            return (f"{w.label} ({w.kind}, until "
                    f"{datetime.fromtimestamp(w.end, BLACKOUT_ZONE).strftime('%H:%M:%S')} "
                    f"{BLACKOUT_TZ})")
        nxt = self.blackout_next
        if nxt is not None and nxt.contains(now):
            return f"{nxt.label} ({nxt.kind})"      # just entered, before the tick
        until = self._reopen_guard_until(now)
        if until is not None:
            return (f"{SYMBOL_MT5} session reopen "
                    f"(quotes resume in {until - now:.0f}s)")
        return None

    def _session_exits_only(self, now: float) -> bool:
        """SESSION_EXITS_OUTSIDE: the blackout in force is ONLY the gap
        between trading sessions (no break, event, holiday or reopen guard),
        so the bot runs close-only instead of quiet."""
        if not SESSION_EXITS_OUTSIDE:
            return False
        w = getattr(self, "blackout", None)
        if w is None or w.kind != "session" or not w.contains(now):
            return False
        if SESSION_EXITS_RANGES is not None:
            local = datetime.fromtimestamp(now, BLACKOUT_ZONE)
            if local.weekday() >= 5:
                return False
            m = local.hour * 60 + local.minute
            if not any(a <= m < b for a, b in SESSION_EXITS_RANGES):
                return False
        return self._reopen_guard_until(now) is None

    def _quotes_blocked(self, now: float) -> bool:
        """True while a blackout suspends quoting, or while MT5 cannot take a
        hedge (a fill now would stay unhedged). The margin de-risk exit
        out-ranks the calendar — never an unfit terminal. Outside the
        sessions with SESSION_EXITS_OUTSIDE the bot is close-only, not quiet."""
        if HEDGE_ENABLED and not getattr(self, "mt5_ok", True):
            return True
        if self.derisk_active or (_EOD is not None and self._eod_closing(now)):
            return False          # getting out out-ranks the calendar
        if self.ratio_reason is not None:
            return True
        if self._session_exits_only(now):
            return False          # exits rest; the entry gate holds the entries
        return self._blackout_reason(now) is not None

    def _check_mt5_health(self, now: float, force: bool = False) -> dict:
        """Ask the terminal (MT5Client.health / the gateway's) whether it can
        take a hedge: every MT5_HEALTH_INTERVAL_S, every MT5_HEALTH_RETRY_S
        while it cannot. A channel that does not answer is re-opened every
        MT5_RECONNECT_S. Going unfit retires every quote at once."""
        ok_before = getattr(self, "mt5_ok", True)
        last = getattr(self, "_mt5_health_t", 0.0)
        every = MT5_HEALTH_INTERVAL_S if ok_before else MT5_HEALTH_RETRY_S
        if not force and now - last < every:
            return getattr(self, "mt5_health", None) or {"ok": True}
        self._mt5_health_t = now
        fn = getattr(self.mt5, "health", None)
        try:
            h = fn() if callable(fn) else {"ok": True, "reasons": []}
        except Exception as e:                          # noqa: BLE001
            h = {"ok": False, "reachable": False,
                 "reasons": [f"the terminal is not answering ({type(e).__name__}: {e})"]}
        if not h.get("reachable", True) and callable(getattr(self.mt5, "reconnect", None)) \
                and now - getattr(self, "_mt5_reconnect_t", 0.0) >= MT5_RECONNECT_S:
            self._mt5_reconnect_t = now
            try:
                self.mt5.reconnect()
                _log("MT5: terminal channel re-opened")
                h = self.mt5.health()
            except Exception as e:                      # noqa: BLE001
                self._log_once("mt5_reconnect", f"MT5: reconnect failed: {e}")
        self.mt5_health, self.mt5_ok = h, bool(h.get("ok"))
        why = "; ".join(h.get("reasons") or [])
        if ok_before and not self.mt5_ok:
            _log(f"MT5 cannot hedge: {why} — quotes down until it can")
            try:
                self._retire_all_quotes(f"MT5 cannot hedge: {why}")
            except Exception:
                pass
        elif not ok_before and self.mt5_ok:
            _log("MT5 can hedge again — quoting resumes")
            self._last_msgs.pop("mt5_reconnect", None)
        return h

    # ── quoting ──────────────────────────────────────────────────────────────
    def _maker_price(self, side: str, level: float) -> Optional[float]:
        """Spread level -> crypto limit price, clamped inside top-of-book so a
        post-only order can rest (never cross). None = no valid maker price.

        The MT5 reference is side-aware: a crypto BUY fill is hedged by an MT5
        SELL executed at the bid, a crypto SELL by an MT5 BUY at the ask — so
        each side is priced off the MT5 price its own hedge would get, and
        the MT5 symbol's own spread is priced in instead of given away.

        Clamping means an order whose level is already through the market
        fills right away at a better-than-level spread. The level's price is
        rounded to the tick on the SAFE side (:meth:`_safe_tick`): a buy at
        or below its level, a sell at or above — rounding to the nearest
        tick put a quote up to half a tick past its level, and those are the
        quotes that fill."""
        k = self.venue_ticker
        implied = (self.ref_bid if side == "buy" else self.ref_ask) + level
        px = self.venue.price_to_precision
        implied = self._safe_tick(side, implied)
        if implied is None:
            return None
        gap = self._tob_gap()
        if side == "buy":
            p = px(min(implied, k.ask - gap))
            if p > k.ask - gap + 1e-9:          # rounded up past the gap
                p = px(k.ask - gap - self.price_tick)
            return p if 0 < p < k.ask else None
        p = px(max(implied, k.bid + gap))
        if p < k.bid + gap - 1e-9:              # rounded down past the gap
            p = px(k.bid + gap + self.price_tick)
        return p if p > k.bid else None

    def _at_tob(self, key: str, side: str, price: float) -> bool:
        """QUOTE_AT_TOB_ONLY: whether a maker quote at ``price`` would be AT
        the top of the venue's book - a buy at/above the best bid or pinned
        at the MIN_TOB_SPREAD edge (best ask - the gap), a sell mirrored.
        Said once while a quote is held behind, and once when it is back."""
        k = self.venue_ticker
        half = float(self.price_tick) / 2.0
        gap = self._tob_gap()
        if side == "buy":
            ok = price >= min(float(k.bid), float(k.ask) - gap) - half
            where = f"buy {price} < best bid {k.bid}"
        else:
            ok = price <= max(float(k.ask), float(k.bid) + gap) + half
            where = f"sell {price} > best ask {k.ask}"
        tag = f"tob:{key}"
        if not ok:
            self._log_restate(tag, f"quote {key} held off the book: {where}, behind the "
                                   f"top of book (QUOTE_AT_TOB_ONLY)")
        elif tag in self._last_msgs:
            self._log_cleared(tag, f"quote {key} at the top of book again")
        return ok

    def _live_basis_now(self) -> Optional[dict]:
        """``{bid, ask}``: venue bid - ref bid and venue ask - ref ask right
        now (ref = k x the hedge's quote), or None without both quotes."""
        k = getattr(self, "venue_ticker", None)
        rb, ra = getattr(self, "ref_bid", None), getattr(self, "ref_ask", None)
        if k is None or rb is None or ra is None or k.bid is None or k.ask is None:
            return None
        return {"bid": round(float(k.bid) - float(rb), 6),
                "ask": round(float(k.ask) - float(ra), 6)}

    def _live_basis_through(self, d, release: float = 0.0) -> bool:
        """BASIS_TRIGGER_LIVE: the venue's touch hedged at market is through
        ``d``'s level right now - buy: venue bid - ref bid <= level, sell:
        venue ask - ref ask >= level (ref = k x the hedge's quote) - or, for
        an order already up (``release``), no further back than that."""
        k = getattr(self, "venue_ticker", None)
        rb, ra = getattr(self, "ref_bid", None), getattr(self, "ref_ask", None)
        if k is None or rb is None or ra is None:
            return False
        if d.side == "buy":
            return float(k.bid) - float(rb) <= d.level + release
        return float(k.ask) - float(ra) >= d.level - release

    def _tob_gap(self) -> float:
        """How far a maker quote stays from the OPPOSITE top of book (a sell
        from the best bid, a buy from the best ask): ``MIN_TOB_SPREAD``
        rounded UP to the tick, never less than one tick (None = one tick)."""
        tick = float(self.price_tick)
        if MIN_TOB_SPREAD is None or tick <= 0:
            return tick
        n = math.ceil(float(MIN_TOB_SPREAD) / tick - 1e-9)
        return max(1, n) * tick

    def _taker_allowed(self, d: DesiredOrder) -> bool:
        """Whether this order may take liquidity (``ALLOW_TAKER_ENTRY`` /
        ``ALLOW_TAKER_EXIT``). The de-risk exit is always a maker order: it is
        priced at the touch by design."""
        if d.key == RISK_FLAT_KEY:
            # the liquidation-threshold exit takes only in its chunk stage
            return bool(getattr(self, "_exit_taking", False))
        return ALLOW_TAKER_EXIT if d.purpose == "exit" else ALLOW_TAKER_ENTRY

    def _taker_price(self, side: str, level: float) -> Optional[float]:
        """Spread level -> a TAKER-allowed limit price: the level's own price
        (k × MT5 bid + level for a buy, k × MT5 ask + level for a sell), NOT
        clamped into the book — through the market it fills at once, at that
        price or better. Rounded to the tick on the SAFE side: a buy never
        above its level, a sell never below it. None = no valid price."""
        implied = (self.ref_bid if side == "buy" else self.ref_ask) + level
        return self._safe_tick(side, implied)

    def _safe_tick(self, side: str, price: float) -> Optional[float]:
        """``price`` on the venue's tick, rounded to the side's BETTER price:
        a buy DOWN, a sell UP — never past the level it was computed from.
        None when that is not a positive price."""
        px = self.venue.price_to_precision
        p = px(price)
        if side == "buy" and p > price + 1e-9:
            p = px(p - self.price_tick)
        elif side == "sell" and p < price - 1e-9:
            p = px(p + self.price_tick)
        return p if p > 0 else None

    def _quote_level(self, d: DesiredOrder, taker: bool = False) -> float:
        """The spread level an order is PRICED at: its own level — except one
        (entry or exit alike) whose side's rolling basis average is already
        through that level by more than ``OPTIMIZE_LIMIT_OFFSET``, which is
        priced the offset inside the average instead (buy: avg + offset,
        sell: avg − offset). A level through the market would only be
        maker-clamped to the touch and chase the top of the book; a quote a
        fixed offset inside the recent market fills on the next wiggle at a
        spread near the average. Never past the level itself, so a fill is
        always at/better than the strategy's level. None = off; no fresh
        average = the level. The de-risk exit is exempt: its level IS the
        touch, recomputed every pass — nudging it towards a 5 s average
        would only move it away from the book it is trying to hit. So is a
        ``taker`` order when OPTIMIZE_LIMIT_TAKER is False: it is priced at
        its level, to cross and fill there rather than wait at the average."""
        if OPTIMIZE_LIMIT_OFFSET is None or d.key == RISK_FLAT_KEY:
            return d.level
        if taker and not OPTIMIZE_LIMIT_TAKER:
            return d.level
        off = float(OPTIMIZE_LIMIT_OFFSET)
        if d.side == "buy":
            avg = self.basis_avg_bid
            return d.level if avg is None else _grid_lvl(min(d.level, avg + off))
        avg = self.basis_avg_ask
        return d.level if avg is None else _grid_lvl(max(d.level, avg - off))

    @staticmethod
    def _offset_note(t: dict) -> str:
        """Log suffix for a quote priced off the basis average rather than
        at its own level (``OPTIMIZE_LIMIT_OFFSET``)."""
        g = t.get("grid_level")
        return ("" if g is None or abs(g - t["level"]) < 1e-9
                else f", level {g:+g} priced off the basis avg")

    # ── spread unit: basis points, anchored ─────────────────────────────────
    def _bps_ref(self) -> Optional[float]:
        """The quoting mid the bps are taken of (HEDGE_RATIO x MT5 mid while
        the venue has none)."""
        mid = self.venue_ticker.mid if getattr(self, "venue_ticker", None) else None
        if not mid and getattr(self, "xau_mid", None):
            mid = float(HEDGE_RATIO) * float(self.xau_mid)
        return float(mid) if mid and mid > 0 else None

    def _bps_tick(self, now: float) -> bool:
        """SPREAD_UNIT = "bps": anchor once a price exists, then re-anchor
        once a day (after the risk day rolls, at the first break in quoting
        within BPS_REANCHOR_WAIT_S, else then) and on BPS_REANCHOR_DRIFT_PCT.
        False while no anchor exists yet (nothing may be quoted)."""
        if not BPS_ON:
            return True
        ref = self._bps_ref()
        anchor = getattr(self, "bps_anchor", None)
        reason = None
        if anchor is None:
            reason = "start"
        else:
            day = _day(now)
            if day != anchor["day"]:
                since = getattr(self, "_bps_pending_since", None)
                if since is None:
                    self._bps_pending_since = since = now
                if self._blackout_reason(now) is not None:
                    reason = "daily (in a break)"
                elif now - since >= BPS_REANCHOR_WAIT_S:
                    reason = "daily"
            if reason is None and BPS_REANCHOR_DRIFT_PCT and ref:
                if abs(ref / anchor["ref"] - 1.0) * 100.0 >= float(BPS_REANCHOR_DRIFT_PCT):
                    reason = f"price moved >= {float(BPS_REANCHOR_DRIFT_PCT):g}%"
        if reason is not None and ref:
            pts = apply_bps(ref)
            self.bps_anchor = {"ref": ref, "t": now, "day": _day(now), "points": pts,
                               "per_bp": bps_to_points(1, ref)}
            self._bps_pending_since = None
            _log(f"spread unit bps: anchored at {ref:.10g} ({reason}) — 1 bp = "
                 f"{self.bps_anchor['per_bp']:.6g}; "
                 + ", ".join(f"{n} {BPS_ORIG[n]:g} bp = {p:.6g}" for n, p in pts.items()))
        return getattr(self, "bps_anchor", None) is not None

    def _desired_orders(self) -> list[DesiredOrder]:
        if getattr(self, "_halt_reason", None) or getattr(self, "_loss_paused", None):
            return []           # HALTED / PAUSED: nothing rests, nothing is sent
        # spread unit bps: nothing is quoted before the first anchor
        if not self._bps_tick(time.time()) and not self.derisk_active:
            return []
        # margin de-risk: the strategy is off the book entirely — one
        # reduce-only maker order at the touch until flat. It bypasses every
        # gate below on purpose: those exist to hold entries back, and the
        # basis trigger would keep an exit waiting for an average that has
        # nothing to do with getting out.
        if self.derisk_active:
            return self._flatten_orders()
        now_ = time.time()
        if _EOD is not None and self._eod_window(now_) is not None:
            # end of day: close in checked rounds; no entries until reopen
            return self._eod_orders(now_)
        if not self._mt5_quote_fresh(now_):
            return []                       # priced off a stale reference: nothing rests
        desired = self._target_orders()
        # exits always survive; entries are gated by the soft risk reasons AND
        # by a known position divergence (don't open new exposure while the
        # tracked position is being resynced to the venue)
        if self.close_only_reasons or self.position_diverged:
            desired = [d for d in desired if d.purpose == "exit"]
        desired = self._spread_gate(desired)    # absolute spread window (both sides)
        desired = self._funding_gate(desired)   # the paying side, when capped
        desired = self._oracle_gate(desired)    # against the oracle's fair spread
        desired = self._exposure_gate(desired)  # the dynamic cap (ALLOCATION_PCT)
        # user rule: at most 1 buy + 1 sell order resting on the venue —
        # quote only the level nearest the market per side; the next level
        # goes up in the quote pass that follows the fill (at once, unthrottled)
        return self._order_interval_gate(self._basis_gate(
            self._quote_age_gate(one_per_side(desired), now_)))

    def mt5_quote_age(self, now: Optional[float] = None) -> Optional[float]:
        """Seconds since this bot last saw the MT5 quote change (None before
        its first LIVE tick: the quote read at the start has no known age)."""
        t = getattr(self, "_mt5_change_t", None)
        return None if t is None else (time.time() if now is None else now) - t

    def _mt5_quote_fresh(self, now: float) -> bool:
        """MT5_QUOTE_MAX_AGE_S: False while the MT5 quote is older than the
        limit — every level is priced off it, so nothing may rest; said
        while it holds and once when it clears."""
        if MT5_QUOTE_MAX_AGE_S is None:
            return True
        age = self.mt5_quote_age(now)
        if age is None or age > float(MT5_QUOTE_MAX_AGE_S):
            age = float("inf") if age is None else age
            self.mt5_quote_stale = True
            self._log_restate("mt5_quote_age",
                              f"MT5 quote {age:.1f} s old (> MT5_QUOTE_MAX_AGE_S "
                              f"{float(MT5_QUOTE_MAX_AGE_S):g} s) - no orders rest until it "
                              f"ticks again")
            return False
        if self.mt5_quote_stale:
            self.mt5_quote_stale = False
            self._log_cleared("mt5_quote_age", "MT5 quote ticking again - quoting resumes")
        return True

    #: MT5_QUOTE_MAX_AGE_S holding (for the heartbeat)
    mt5_quote_stale = False

    def _spread_window_banner(self) -> None:
        """Startup line for the spread window (``BUY_MAX_SPREAD`` /
        ``SELL_MIN_SPREAD``) plus a loud warning for an inverted one."""
        if BUY_MAX_SPREAD is None and SELL_MIN_SPREAD is None:
            return
        _log(f"spread window: new entries (both sides) only while "
             f"{BUY_MAX_SPREAD} <= spread <= {SELL_MIN_SPREAD} USD/unit; exits always")
        if (BUY_MAX_SPREAD is not None and SELL_MIN_SPREAD is not None
                and BUY_MAX_SPREAD > SELL_MIN_SPREAD):
            _log("WARNING: BUY_MAX_SPREAD > SELL_MIN_SPREAD — the window is empty, "
                 "NO entry can ever rest")

    def _spread_window_open(self) -> Optional[bool]:
        """The spread-window state (``BUY_MAX_SPREAD`` / ``SELL_MIN_SPREAD``):
        None = window off (both edges None); True = the live mid-spread sits
        inside ``[BUY_MAX_SPREAD, SELL_MIN_SPREAD]`` (an open edge is None);
        False = outside, or no live spread yet (fail-safe)."""
        if BUY_MAX_SPREAD is None and SELL_MIN_SPREAD is None:
            return None
        s = self.spread_now
        if s is None:
            return False
        if BUY_MAX_SPREAD is not None and s < BUY_MAX_SPREAD:
            return False
        if SELL_MIN_SPREAD is not None and s > SELL_MIN_SPREAD:
            return False
        return True

    def _spread_gate(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """Spread-WINDOW filter on NEW entries (``BUY_MAX_SPREAD`` /
        ``SELL_MIN_SPREAD``): entries on BOTH sides rest only while the live
        mid-spread (``self.spread_now`` = crypto mid − MT5 mid, USD/unit)
        sits inside ``BUY_MAX_SPREAD <= spread <= SELL_MIN_SPREAD`` — the
        strategy's normal regime, where it goes long AND short off the bands.
        Outside the window (basis blown out, a feed off) no new exposure is
        added on either side; exits always survive, like every other gate.
        None on an edge leaves that edge open; both None short-circuits to a
        no-op (the default). Fail-safe: no live spread yet -> entries dropped.
        Distinct from :meth:`_basis_gate` (BASIS_TRIGGER), which gates each
        order against its OWN band level via the rolling side-aware basis;
        both apply when both are on. Transitions are logged and the state is
        in the heartbeat (``spread_gate``) so a closed window never looks
        like a dead bot."""
        open_ = self._spread_window_open()
        if open_ is None:
            return desired
        if getattr(self, "_spread_window_was", None) is not open_:
            self._spread_window_was = open_
            s = self.spread_now
            shown = "n/a" if s is None else f"{s:+.2f}"
            _log(f"spread window {'OPEN' if open_ else 'CLOSED'}: spread {shown} vs "
                 f"[{BUY_MAX_SPREAD}, {SELL_MIN_SPREAD}] USD/unit — "
                 f"{'entries both sides' if open_ else 'no new entries (exits only)'}")
        if open_:
            return desired
        return [d for d in desired if d.purpose != "entry"]

    def _funding_gate(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """``FUNDING_RATE_MAX_ABS``: drop NEW entries on the side that would
        PAY funding while the relative funding rate exceeds the cap — long
        entries while rate > +cap (longs pay shorts), short entries while
        rate < −cap. Exits always survive. None = off (the default). With
        a cap set but no rate known yet, entries are dropped (fail-safe).

        PERPETUAL ONLY: spot pays no funding, so the gate is inert there
        even if a settings file leaves the cap set."""
        if FUNDING_RATE_MAX_ABS is None or not self.is_perp:
            return desired
        cap = abs(float(FUNDING_RATE_MAX_ABS))
        r = self.funding_rate
        out: list[DesiredOrder] = []
        for d in desired:
            if d.purpose != "entry":
                out.append(d)
                continue
            if r is None:
                continue
            if d.side == "buy" and r > cap:
                continue
            if d.side == "sell" and r < -cap:
                continue
            out.append(d)
        return out

    @property
    def oracle_basis(self) -> Optional[float]:
        """The venue's oracle price − the reference price (k × the MT5 mid),
        in spread points; None without both."""
        ref = self.ref_mid
        oracle = getattr(self, "oracle_px", None)
        if oracle is None or ref is None:
            return None
        return oracle - ref

    def _sample_oracle(self, now: float) -> None:
        """Keep the oracle basis samples of the last BASIS_WINDOW_S."""
        b = self.oracle_basis
        q = getattr(self, "_oracle_samples", None)
        if q is None:
            q = self._oracle_samples = deque()
        if b is not None:
            q.append((now, b))
        window = float(BASIS_WINDOW_S or 5.0)
        while q and now - q[0][0] > window:
            q.popleft()

    @property
    def oracle_basis_avg(self) -> Optional[float]:
        """The oracle basis averaged over BASIS_WINDOW_S; None without a
        sample in the window."""
        q = getattr(self, "_oracle_samples", None)
        if not q:
            return None
        return sum(b for _t, b in q) / len(q)

    def _oracle_gate_open(self) -> Optional[bool]:
        """The filter's state for the heartbeat: None = off; False = entries
        held on both sides (no oracle basis known, or beyond
        ORACLE_BASIS_MAX); True = entries judged per side."""
        if not ORACLE_BASIS_FILTER:
            return None
        avg = self.oracle_basis_avg
        if avg is None:
            return False
        if ORACLE_BASIS_MAX is not None and abs(avg) > abs(float(ORACLE_BASIS_MAX)):
            return False
        return True

    def _oracle_gate(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """``ORACLE_BASIS_FILTER`` (the atj-hyperliquid-arbitrage rule): the
        oracle basis averaged over BASIS_WINDOW_S is where the venue's own
        oracle puts the fair spread — a BUY entry rests only at a level at or
        below it, a SELL entry only at or above it. ``ORACLE_BASIS_MAX``
        (optional): no entries at all while |average| exceeds it. No oracle
        basis known: entries held (fail-safe). Exits always survive.
        Transitions of the both-sides hold are logged."""
        if not ORACLE_BASIS_FILTER:
            return desired
        open_ = self._oracle_gate_open()
        if getattr(self, "_oracle_gate_was", None) is not open_:
            self._oracle_gate_was = open_
            avg = self.oracle_basis_avg
            why = ("no oracle price" if avg is None else
                   f"average oracle basis {avg:+.6g} beyond max {ORACLE_BASIS_MAX}"
                   if not open_ else f"average oracle basis {avg:+.6g}")
            _log(f"oracle basis filter {'judging entries per side' if open_ else 'HOLDING entries'}"
                 f": {why}")
        if not open_:
            return [d for d in desired if d.purpose != "entry"]
        avg = self.oracle_basis_avg
        out = []
        for d in desired:
            if d.purpose == "entry":
                if d.side == "buy" and d.level > avg:
                    continue            # would buy above the oracle's fair spread
                if d.side == "sell" and d.level < avg:
                    continue            # would sell below it
            out.append(d)
        return out

    # ── exposure: the dynamic cap (ALLOCATION_PCT) ──────────────────────────
    def _mt5_equity_usd(self) -> Optional[float]:
        """The MT5 account's equity in USD (the reporter's account block)."""
        try:
            acct = self.reporter.mt5_account(self.mt5) or {}
        except Exception:                                   # noqa: BLE001
            return None
        eq, rate = acct.get("equity"), acct.get("usd_rate")
        return None if eq is None or not rate else float(eq) * float(rate)

    def _recompute_dyn_cap(self, now: float, force: bool = False) -> None:
        """``ALLOCATION_PCT``: the cap per side, in base units =
        min(quoting equity, hedging equity USD) × ALLOCATION_PCT/100 ×
        LEVERAGE / quoting mid; every ALLOCATION_REFRESH_S. A figure missing
        leaves the last cap (None before the first: no entries). Only with
        DYNAMIC_ALLOCATION on (:func:`_dyn_alloc_on`)."""
        if not _dyn_alloc_on():
            return
        if self._inv_pct_on():
            # spot (2026-12-01): the caps from the day's inventory split —
            # long = the quote side, short = the base held, x ALLOCATION_PCT
            inv = getattr(self, "_auto_inv_units", None)
            value = getattr(self, "_auto_inv_value", None)
            if inv is not None and value is not None:
                a = float(ALLOCATION_PCT) / 100.0
                self.dyn_cap_units = max(value - inv, 0.0) * a
                self._dyn_cap_short = inv * a
                self.dyn_cap_detail = {"base_inventory": inv, "account_base_units": value,
                                       "base_inventory_pct": BASE_INVENTORY_PCT,
                                       "allocation_pct": float(ALLOCATION_PCT)}
            return
        if not force and now - getattr(self, "_dyn_cap_t", 0.0) < ALLOCATION_REFRESH_S:
            return
        q_eq = self.venue_margin_equity
        h_eq = self._mt5_equity_usd()
        mid = self.venue_ticker.mid if self.venue_ticker is not None else None
        lev = float(LEVERAGE) if LEVERAGE else 1.0
        if q_eq is None or h_eq is None or not mid:
            return
        self._dyn_cap_t = now
        capital = max(0.0, min(float(q_eq), h_eq)) * float(ALLOCATION_PCT) / 100.0
        self.dyn_cap_units = capital * lev / float(mid)
        self.dyn_cap_detail = {"quoting_equity": q_eq, "hedging_equity_usd": h_eq,
                               "capital": capital, "leverage": lev, "mid": mid}

    def _start_transfer_watch(self) -> None:
        """A spot account: watch its balances for deposits / withdrawals
        (:mod:`atjte.engines.arb.transfers`), seeded with the fills on file
        since its last reference read."""
        self._xfer = None
        if self.is_perp or self.reporter is None:
            return
        from atjte.engines.arb.transfers import TransferWatch
        xw = TransferWatch(self.venue.base, self.venue.quote,
                           Path(self.reporter.dir) / "transfer_ref.json", log=_log)
        if xw.ref is not None:
            try:
                f = Path(self.reporter.dir) / "trades.jsonl"
                recs = []
                for ln in f.read_text(encoding="utf-8").splitlines():
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if (r.get("kind") == "fill" and r.get("symbol") in (None, "", SYMBOL_VENUE)
                            and not r.get("inferred")):
                        recs.append(r)
                xw.seed_fills(recs)
            except OSError:
                pass
        self._xfer = xw

    def _watch_transfers(self, now: float, mid) -> None:
        """One spot balance read for the transfer watch; a confirmed deposit
        or withdrawal is written to the report beside the fills."""
        xw = self.__dict__.get("_xfer")
        sv = getattr(self, "_spot_value", None) or {}
        if (xw is None or not mid or sv.get("unpriced") or sv.get("usd") is None
                or self.venue.base_balance is None or self.venue.quote_balance is None):
            return
        px = {str(a.get("code")): a.get("price") for a in sv.get("assets") or ()}
        b_usd, q_usd = px.get(self.venue.base), px.get(self.venue.quote)
        if not b_usd or not q_usd:
            return
        recs = xw.on_balances(now, self.venue.base_balance, self.venue.quote_balance,
                              base_usd=float(b_usd), quote_usd=float(q_usd),
                              nav_usd=float(sv["usd"]), mid=float(mid),
                              venue=EXCHANGE_ID, symbol=SYMBOL_VENUE)
        for r in recs:
            _log(f"TRANSFER: {'deposit' if r['amount'] > 0 else 'withdrawal'} of "
                 f"{abs(r['amount']):,.4f} {r['asset']} (~{abs(r.get('usd') or 0):,.0f} USD) "
                 f"on the {EXCHANGE_ID} account - no fill explains it; written to the "
                 f"report so the PnL replays move the position without profit or loss")
            try:
                self.reporter.record_transfer(r)
            except Exception as e:                          # noqa: BLE001
                self._log_once("transfer_write", f"warning: transfer not written ({e})")

    def _venue_value_usd(self) -> Optional[float]:
        """The Quote exchange ACCOUNT's value in USD: a spot account's valued
        holdings (None while one is unpriced), a margin account's portfolio
        value (else its margin equity)."""
        if not self.is_perp:
            sv = getattr(self, "_spot_value", None) or {}
            if sv.get("unpriced") or sv.get("usd") is None:
                return None
            return float(sv["usd"])
        v = getattr(self, "venue_portfolio_value", None)
        if v is None:
            v = getattr(self, "venue_margin_equity", None)
        return None if v is None else float(v)

    def _equity_snapshot(self, now: float) -> None:
        """One row a minute in report/EQUITY_1M_FILE (2026-12-01): the Quote
        exchange account's value and the MT5 account's equity, both in USD,
        and their total — account-wide figures, as the panel's Accounts
        table. Best-effort; the file is trimmed to EQUITY_KEEP_DAYS once a
        day."""
        minute = int(now // 60)
        if getattr(self, "_eq_minute", None) == minute:
            return
        self._eq_minute = minute
        rep_ = getattr(self, "reporter", None)
        if rep_ is None:
            return
        try:
            venue = self._venue_value_usd()
            acct = rep_.mt5_account(self.mt5) or {}
            eq, rate = acct.get("equity"), acct.get("usd_rate")
            mt5 = None if eq is None or not rate else float(eq) * float(rate)
            row = {"ts": minute * 60, "venue_usd": None if venue is None else round(venue, 4),
                   "mt5_usd": None if mt5 is None else round(mt5, 4),
                   "mt5_equity": eq, "mt5_ccy": acct.get("ccy"),
                   # 2026-12-04: the balance too, so the panel can tell an MT5
                   # deposit / withdrawal (a balance change no deal explains)
                   # from the hedge's price moves
                   "mt5_balance": acct.get("balance"),
                   "total_usd": (None if venue is None or mt5 is None
                                 else round(venue + mt5, 4)),
                   "accounts": _equity_accounts_key()}
            # 2026-12-02: a spot account's balances behind its value - each
            # asset's amount and USD price, and when they were read - so the
            # panel can tell a deposit / withdrawal (a balance change no fill
            # explains) from trading, and leave it out of the change in NAV
            sv = getattr(self, "_spot_value", None) or {}
            # only a WHOLE valuation: right after a start the first one can
            # list some assets and not others (11:33: USDC without the EUR),
            # and the panel read the EUR appearing a minute later as a deposit
            if (not self.is_perp and sv.get("assets") and venue is not None
                    and not sv.get("unpriced")):
                row["venue_assets"] = {str(a["code"]): [a.get("amount"), a.get("price")]
                                       for a in sv["assets"] if a.get("code")}
                row["venue_assets_ts"] = sv.get("ts")
            f = Path(rep_.dir) / EQUITY_1M_FILE
            f.parent.mkdir(parents=True, exist_ok=True)
            with open(f, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            day = _day(now)
            if getattr(self, "_eq_trim_day", None) != day:
                self._eq_trim_day = day
                cutoff = now - EQUITY_KEEP_DAYS * 86400
                lines = f.read_text(encoding="utf-8").splitlines()
                keep = [ln for ln in lines
                        if ln.strip() and json.loads(ln).get("ts", 0) >= cutoff]
                if len(keep) < len(lines):
                    tmp = f.with_name(f.name + ".tmp")
                    tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
                    os.replace(tmp, f)
        except Exception as e:                              # noqa: BLE001
            self._log_once("equity_1m", f"warning: equity snapshot not written "
                                        f"({type(e).__name__}: {e})")

    def _inv_pct_on(self) -> bool:
        """BASE_INVENTORY_PCT is in force: a spot market with dynamic
        allocation on and a % set."""
        return (BASE_INVENTORY_PCT is not None and _dyn_alloc_on()
                and not self.is_perp)

    def _auto_inventory(self, now: float, startup: bool = False) -> bool:
        """BASE_INVENTORY_PCT (spot, dynamic allocation): the base inventory
        = that % of the account's value in base units, V = base + quote /
        mid. Taken at EVERY START from the account as it is (2026-12-01: a
        deposit or withdrawal made with the bot stopped is picked up, and the
        startup hedge check hedges the gap once) and at each risk-day roll,
        held in between. The saved value is reused only when the start
        cannot price the account yet. True when it changed (the caller
        re-reads the position)."""
        if not self._inv_pct_on():
            return False
        day = _day(now)
        if getattr(self, "_auto_inv_day", None) == day:
            return False
        pct = float(BASE_INVENTORY_PCT)
        inv = value = None
        tk = self.feed.get_ticker() if getattr(self, "feed", None) else None
        mid = getattr(tk, "mid", None) if tk is not None else None
        base = getattr(self.venue, "base_balance", None)
        quote = getattr(self.venue, "quote_balance", None)
        if startup and (not mid or base is None or quote is None):
            # a start that cannot price the account yet: this day's saved
            # value holds until it can (the next tick re-takes it)
            try:
                saved = json.loads(INVENTORY_FILE.read_text(encoding="utf-8"))
                if (saved.get("day") == day and saved.get("symbol") == SYMBOL_VENUE
                        and float(saved.get("pct", -1)) == pct):
                    inv, value = float(saved["units"]), float(saved["value"])
                    how = "this day's saved value, until the account can be priced"
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if inv is not None:
                old = self.venue.base_inventory
                self._auto_inv_units, self._auto_inv_value = inv, value
                self.venue.base_inventory = inv
                _log(f"base inventory {pct:g} %: {inv:g} {UNIT_LABEL} ({how})")
                self._recompute_dyn_cap(now, force=True)
                return abs(old - inv) > POS_EPS
        if inv is None:
            if not mid or base is None or quote is None:
                self._log_once("auto_inv", f"base inventory {pct:g} %: waiting for the "
                                           f"balances and a {SYMBOL_VENUE} price — "
                                           f"{self.venue.base_inventory:g} {UNIT_LABEL} "
                                           f"until then")
                return False
            value = round(float(base) + float(quote) / float(mid), 6)
            inv = round(value * pct / 100.0, 6)
            how = (f"{pct:g} % of {value:g} {UNIT_LABEL} = {base:g} {self.venue.base} + "
                   f"{quote:g} {self.venue.quote} / {mid:g}")
            try:
                _atomic_write(INVENTORY_FILE, {"day": day, "symbol": SYMBOL_VENUE,
                                               "pct": pct, "units": inv, "value": value,
                                               "mid": mid, "base": base,
                                               "quote": quote, "t": now})
            except Exception:                               # noqa: BLE001
                pass
        self._last_msgs.pop("auto_inv", None)
        old = self.venue.base_inventory
        self._auto_inv_day, self._auto_inv_units, self._auto_inv_value = day, inv, value
        self.venue.base_inventory = inv
        _log(f"base inventory {pct:g} % for {day}: {inv:g} {UNIT_LABEL} ({how})"
             + (f" — was {old:g}: the position moves by {old - inv:+g}, and the "
                f"hedge follows" if abs(old - inv) > POS_EPS else ""))
        self._recompute_dyn_cap(now, force=True)
        return abs(old - inv) > POS_EPS

    def _inventory_caps(self) -> Optional[tuple]:
        """``(long cap, short cap)`` from the day's inventory split
        (BASE_INVENTORY_PCT) — they REPLACE the fixed MAX_* caps (the form
        greys those out); None when that is not in force (the strategy's own
        caps stand)."""
        if not self._inv_pct_on():
            return None
        long_cap = getattr(self, "dyn_cap_units", None)
        short_cap = getattr(self, "_dyn_cap_short", None)
        if long_cap is None or short_cap is None:
            return (0.0, 0.0)                # no inventory yet: no entries
        return long_cap, short_cap

    def _account_margin_blocked(self, key: str, units: float, price: float) -> bool:
        """``ACCOUNT_ALLOCATION_PCT``, an ENTRY gate: True = this entry is not
        sent, because the quoting account's margin in use (every strategy
        on it: the venue's own account-wide figure, so no bot needs to talk
        to another) plus this entry's margin would pass the ceiling,
        ACCOUNT_ALLOCATION_PCT % of min(quoting equity, hedging equity USD)
        — the base ALLOCATION_PCT uses. It never resizes an order or a cap:
        an entry that fits goes out whole, one that does not is not sent.
        Exits are never judged. A figure the venues do not report leaves it
        unenforced, and the bot says so."""
        if ACCOUNT_ALLOCATION_PCT is None or not LIVE_TRADING or _is_paper():
            return False
        used = getattr(self, "venue_initial_margin", None)
        q_eq = getattr(self, "venue_margin_equity", None)
        h_eq = self._mt5_equity_usd() if used is not None and q_eq is not None else None
        if used is None or q_eq is None or h_eq is None:
            missing = ("account margin in use" if used is None else
                       "margin equity" if q_eq is None else "MT5 equity")
            self._log_once("account_cap_unknown",
                           f"note: ACCOUNT_ALLOCATION_PCT {ACCOUNT_ALLOCATION_PCT:g}% is set but "
                           f"the {missing} is not known — the account-wide cap is NOT "
                           f"enforced until it is")
            return False
        self._last_msgs.pop("account_cap_unknown", None)
        lev = float(LEVERAGE) if LEVERAGE else 1.0
        need = abs(float(units)) * float(price or 0.0) / max(lev, 1e-9)
        base = max(0.0, min(float(q_eq), float(h_eq)))
        ceiling = base * float(ACCOUNT_ALLOCATION_PCT) / 100.0
        if float(used) + need <= ceiling:
            self._log_cleared("account_cap", "account cap: entries fit again")
            return False
        # keyed on the CONDITION, not the numbers: the figures move every
        # read and a key that moved with them would re-log every pass
        self._log_restate(
            "account_cap",
            f"account cap: skip {key} — the account uses {float(used):,.0f} margin and this "
            f"entry needs {need:,.0f}, past {ACCOUNT_ALLOCATION_PCT:g}% of {base:,.0f} "
            f"(the smaller account) = {ceiling:,.0f}; exits keep running",
            GATE_RESTATE_S)
        return True

    def _retry_dyn_cap(self, now: float) -> None:
        """No cap yet: retry every DYN_CAP_RETRY_S from the fast pass. The
        startup margin read comes before the first ticker (no mid), and with
        no cap every entry is gated out, so the pre-place margin read that
        would recompute it never runs — without this the cap waited a whole
        BALANCE_REFRESH_S. Each try reads the MT5 account, hence the pacing."""
        if not _dyn_alloc_on() or getattr(self, "dyn_cap_units", None) is not None:
            return
        if self.venue_margin_equity is None:
            return
        if now - getattr(self, "_dyn_cap_retry_t", 0.0) < DYN_CAP_RETRY_S:
            return
        self._dyn_cap_retry_t = now
        self._recompute_dyn_cap(now, force=True)

    def _exposure_cap(self) -> Optional[float]:
        """The cap :meth:`_exposure_gate` holds the position to: the dynamic
        cap (a strategy that sizes its own levels off it may widen it to
        what its rounding produced — the grid)."""
        return getattr(self, "dyn_cap_units", None)

    def _exposure_gate(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """The dynamic cap (ALLOCATION_PCT): an entry that would take the
        position beyond ±``dyn_cap_units`` is dropped; exits always survive.
        Off (no-op) unless DYNAMIC_ALLOCATION is on with an ALLOCATION_PCT;
        no cap computed yet: entries held."""
        if not _dyn_alloc_on():
            return desired
        cap = self._exposure_cap()
        cap_short = cap
        inv = self._inventory_caps()
        if inv is not None:
            cap, cap_short = inv          # spot: each side its own (BASE_INVENTORY_PCT)
        pos = self._position_units()
        out = []
        for d in desired:
            if d.purpose == "entry":
                if cap is None:
                    continue
                if d.side == "buy" and pos + d.size > cap + POS_EPS:
                    continue
                if d.side == "sell" and pos - d.size < -cap_short - POS_EPS:
                    continue
            out.append(d)
        return out

    def _apply_leverage(self) -> None:
        """LEVERAGE / MARGIN_MODE on the venue, once at start (perpetuals),
        through the gateway. Never fatal: a refusal (a mode switch with a
        position open, a venue without the operation) is logged."""
        if LEVERAGE is None or not self.is_perp:
            return
        if getattr(getattr(self.venue, "client", None), "broker_margin", False):
            _log(f"leverage: the broker's — {SYMBOL_VENUE} margin "
                 f"{self.venue.im_rate * 100:.2f}% of notional (LEVERAGE not used)")
            return
        fn = getattr(self.venue.client, "set_leverage", None)
        if fn is None:
            _log(f"LEVERAGE {LEVERAGE} not applied: this venue connector cannot set it")
            return
        try:
            res = fn(int(LEVERAGE), MARGIN_MODE)
            # the venue may keep another mode (OKX: an open position's own
            # mode stays until flat): log the one in force
            mode = (res or {}).get("margin_mode") if isinstance(res, dict) else None
            mode = mode or MARGIN_MODE
            note = (res or {}).get("note") if isinstance(res, dict) else None
            _log(f"leverage set: {int(LEVERAGE)}x {mode} on {SYMBOL_VENUE}"
                 + (f" — {note}" if note else ""))
        except Exception as e:                              # noqa: BLE001
            _log(f"WARNING: leverage {int(LEVERAGE)}x {MARGIN_MODE} not applied "
                 f"({type(e).__name__}: {e}) — the account's own stays in force")

    def _take_ops(self, n: float = 1.0) -> bool:
        """Token bucket for order API calls (place/cancel/amend each cost 1):
        allow bursts of ORDER_OPS_BURST, refill ORDER_OPS_PER_S. When the
        bucket is dry the quote simply lags until tokens refill (never an
        error)."""
        now = time.time()
        self._ops_tokens = min(ORDER_OPS_BURST, self._ops_tokens
                               + (now - self._ops_refill_t) * ORDER_OPS_PER_S)
        self._ops_refill_t = now
        if self._ops_tokens >= n:
            self._ops_tokens -= n
            return True
        return False

    def _sync_quotes(self) -> None:
        """Diff the desired order set against the resting book: cancel what is
        no longer wanted, amend what drifted >= REQUOTE_MIN_MOVE (price-only,
        order id preserved), cancel/replace on size changes, and place what
        is missing — all paced by the ops token bucket. Runs every fast
        pass, so quotes chase each MT5 tick as budget allows."""
        targets: dict[str, dict] = {}
        for d in sorted(self._desired_orders(),
                        key=lambda d: (0 if d.purpose == "exit" else 1, d.level_index)):
            taker = self._taker_allowed(d)
            level = self._quote_level(d, taker)
            if IOC_MODE:
                # the level's own price: the IOC takes every depth at it or
                # better, never past it (a buy never above k x hedge bid + level)
                level = d.level
                price = self._taker_price(d.side, level)
            elif MARKET_PAIR:
                k = self.venue_ticker
                price = None if k is None else (k.ask if d.side == "buy" else k.bid)
                level = d.level
            else:
                price = (self._taker_price(d.side, level) if taker
                         else self._maker_price(d.side, level))
            if price is None:
                continue
            if (QUOTE_AT_TOB_ONLY and not taker and not MARKET_PAIR
                    and d.key != RISK_FLAT_KEY and not self._at_tob(d.key, d.side, price)):
                continue                    # behind the touch: not on the book
            amount = self.venue.amount_to_precision(d.size)
            if amount < max(self.amount_min, POS_EPS):
                continue
            if self._below_min_order(d.purpose, amount):
                continue
            targets[d.key] = {"side": d.side, "purpose": d.purpose,
                              "level_index": d.level_index, "level": level,
                              "grid_level": d.level,
                              "price": price, "amount": amount, "taker": taker}
        if MARKET_PAIR:
            self.intents = targets
            if IOC_MODE and LIVE_TRADING:
                self._settle_iocs()
            # ONE pair per pass: the next level waits for the next pass, and
            # so for MIN_ORDER_INTERVAL_S after this fill when it is set
            # (2026-10-15 00:38: four levels went out inside one second)
            fired = self.__dict__.setdefault("_fired_t", {})
            for key, t in targets.items():
                before = fired.get(key)
                if not LIVE_TRADING:
                    self._paper_fire(key, t)
                elif self.hedge_ok:
                    self._fire_pair(key, t)
                if fired.get(key) != before:
                    # a market pair is one whole cycle: fired, its execution
                    # booked and checked — then the level DISARMS, so the next
                    # pair on it needs a fresh trigger (BASIS_TRIGGER_MODE's
                    # full test, after MIN_ORDER_INTERVAL_S), never the
                    # hysteresis of the one before: armed once, a multi-clip
                    # rung fired clip after clip up to BASIS_RELEASE past its
                    # level (2026-11-17, -12.51 against -12.485)
                    self._basis_armed.pop(key, None)
                    # ...and HELD: disarming alone was not enough - the next
                    # pass re-armed it on the very samples that had just fired
                    # (the window still held them), MIN_ORDER_INTERVAL_S held
                    # only the ORDER, and the pause ended with the level armed,
                    # so the next clip went out on the release slack, not the
                    # level (2026-11-17 17:26:12: -13.21 against -13.2161,
                    # 17:27:39: -13.12 against -13.2203). Not judged at all
                    # until :meth:`_basis_held` lets it go.
                    self.__dict__.setdefault("_basis_hold", {})[key] = time.time()
                    break
            return
        if not LIVE_TRADING:
            self.intents = targets
            return

        size_tol = max(self.amount_min, 0.02 * self._clip_units())
        min_move = self._requote_min_move()
        for key in list(self.orders):            # stale orders first
            if key not in targets and self._take_ops(1):
                self._settle(key, cancel_first=True, reason="signal off", defer_read=True)
        for key, t in targets.items():
            rec = self.orders.get(key)
            if rec is not None:
                # an order under the venue's minimum value rests LIFTED
                # (_place): compared at that size, or it is requoted each pass
                want = self._lift_to_min_value(t) or t["amount"]
                same_size = abs(rec.remaining - want) < size_tol
                # judged against where the order is GOING: an amend in flight
                # (AMEND_NONBLOCKING) is not re-sent while it is on its way
                if abs(rec.quoted_price - t["price"]) < min_move and same_size:
                    continue
                # a resting TAKER order that crosses the top of book is about
                # to fill: pulling it to re-price throws that fill away
                # (measured 2026-09-28, xyz:EUR: a sell at the 1.1368 bid,
                # replaced at 1.1369 three seconds later, unfilled). Price
                # drift alone does not move it; a SIZE change still does (a
                # cap or a fill must never be overrun), and a signal that
                # goes off still cancels it (above).
                if rec.taker and same_size and self._crosses_tob(rec.side, rec.price):
                    self._log_once(f"hold_{key}",
                                   f"hold {key} {rec.side} @ {rec.price}: crosses the top "
                                   f"of book — not re-priced while it does")
                    continue
                self._last_msgs.pop(f"hold_{key}", None)
                # price-only drift -> amend in place where the venue can
                # (1 call, the order id survives); otherwise fall through to
                # cancel/replace, which every venue can do. A TAKER-allowed
                # order is never amended: some transports' amends re-flag an
                # order post-only, and cancel/replace re-sends it as it is
                if same_size and self.venue.can_amend and not t.get("taker"):
                    if (self._amend_nonblocking()
                            and len(rec.amends) >= self._amend_max_inflight()):
                        continue                 # wait for a reply first
                    if self._take_ops(1):
                        t = self._fresh_target(key, t)
                        if t is None or abs(rec.quoted_price - t["price"]) < min_move:
                            continue             # the fresh tick says: leave it
                        if self._amend(rec, t) in ("amended", "settled"):
                            continue
                    if key in self.orders:       # "resting" or no budget:
                        continue                 # keep resting; retry next pass
                else:                            # size changed, or no editOrder
                    if not self._take_ops(2):
                        continue
                    self._settle(key, cancel_first=True, reason="requote",
                                 defer_read=True)
                    if key in self.orders:
                        continue  # settle failed; try again next pass
            if rec is None and not self._take_ops(1):
                continue
            self._place(key, t)          # re-priced off a fresh tick inside

    def _check_netting_hedge(self) -> None:
        """A NETTING hedge account keeps ONE position per symbol, tagged with
        the magic that opened it: if SYMBOL_MT5's position there carries
        another magic (another bot, a manual trade), this bot would read its
        hedge as missing and hedge on top of it forever. Refuses to start
        then; the gateway refuses the orders too. Hedging accounts pass, and
        so does a netting account whose gateway keeps a book per magic
        (``books: "ledger"``): each bot reads only its own book there. A
        PAPER run trades nothing there, so it passes too."""
        if _is_paper():
            _log(f"MT5 hedge account: read only (paper run) - {SYMBOL_MT5} is never "
                 f"traded by this bot, whatever else holds it")
            return
        try:
            raw = getattr(self.mt5.get_account(), "raw", None)
            mode = raw.get("margin_mode") if isinstance(raw, dict) else None
            if mode not in (0, 1):
                return
            if raw.get("books") == "ledger":
                _log(f"MT5 hedge account: NETTING, one book per magic at the gateway — "
                     f"{SYMBOL_MT5} may be shared with other strategies")
                return
            foreign = sorted({int((p.raw or {}).get("magic") or 0)
                              for p in self.mt5.get_positions(SYMBOL_MT5)
                              if isinstance(p.raw, dict)
                              and int(p.raw.get("magic") or 0) != int(MT5_MAGIC)})
        except Exception as e:                              # noqa: BLE001
            _log(f"netting check skipped: {type(e).__name__}: {e}")
            return
        if foreign:
            raise RuntimeError(
                f"the MT5 hedge account NETS positions and its {SYMBOL_MT5} position "
                f"carries magic {', '.join(map(str, foreign))}, not this bot's "
                f"({MT5_MAGIC}) — the two would hedge on top of each other. Close that "
                f"position, or hedge this strategy on a hedging account")
        _log(f"MT5 hedge account: NETTING — {SYMBOL_MT5} must be traded by this bot "
             f"alone (the gateway refuses a second trader)")

    def _other_project_magics(self) -> dict[int, str]:
        """``{magic: project}`` for the OTHER projects of this workspace's
        catalogue that hedge SYMBOL_MT5 — their tickets are their own book,
        not one this bot inherited. Read as literals, never executed."""
        from atjte import settings_io as _sio
        out: dict[int, str] = {}
        try:
            files = sorted(PROJECT_DIR.parent.glob("*/project_settings.py"))
        except OSError:
            return out
        for f in files:
            if f.parent.resolve() == PROJECT_DIR.resolve():
                continue
            v = _sio.read_values(f)
            try:
                magic = int(v.get("MT5_MAGIC"))
            except (TypeError, ValueError):
                continue
            if str(v.get("SYMBOL_MT5") or "") in ("", str(SYMBOL_MT5)):
                out[magic] = f.parent.name
        return out

    def _other_project_quote_magics(self) -> dict[int, str]:
        """``{magic: project}``: the OTHER projects of this catalogue whose
        MT5 quote leg trades SYMBOL_VENUE — their quote tickets are theirs.
        Read as literals, never executed."""
        from atjte import settings_io as _sio
        out: dict[int, str] = {}
        try:
            files = sorted(PROJECT_DIR.parent.glob("*/project_settings.py"))
        except OSError:
            return out
        for f in files:
            if f.parent.resolve() == PROJECT_DIR.resolve():
                continue
            v = _sio.read_values(f)
            opts = v.get("VENUE_CLIENT_OPTIONS")
            try:
                magic = int(opts.get("magic")) if isinstance(opts, dict) else None
            except (TypeError, ValueError):
                magic = None
            if magic is not None and str(v.get("SYMBOL_VENUE") or "") in ("", str(SYMBOL_VENUE)):
                out[magic] = f.parent.name
        return out

    def _check_foreign_quote_book(self) -> None:
        """An MT5 QUOTE leg reads its position by its own magic (and
        MT5_QUOTE_ADOPT_MAGICS): tickets under any other magic on its symbol
        are invisible, so the parity read takes the leg as flatter than it is
        and the startup hedge would "correct" a drift that is not there — on
        2026-10-27 the strategy ID had been edited to an old deployment's
        magic, the quote leg read flat, and the startup CLOSED the 0.03-lot
        hedge of the 0.03 lot it could not see. So a LIVE start is refused
        while the quote terminal holds such tickets; another project's quote
        magic on the same symbol is only named. A dry run warns; a PAPER run
        reads no account book, so it has nothing to check."""
        if _is_paper():
            return
        client = self._mt5_quote_client()
        fn = getattr(client, "foreign_positions", None)
        if fn is None:
            return
        try:
            foreign = fn(SYMBOL_VENUE)
        except Exception as e:                              # noqa: BLE001
            _log(f"foreign quote book check skipped: {type(e).__name__}: {e}")
            return
        if not foreign:
            return
        known = self._other_project_quote_magics()
        theirs = {m: q for m, q in foreign.items() if m in known}
        unknown = {m: q for m, q in foreign.items() if m not in known}
        if theirs:
            _log("note: " + ", ".join(f"quote magic {m} ({known[m]}) holds {q:+g} lot "
                                      f"{SYMBOL_VENUE}" for m, q in sorted(theirs.items()))
                 + " — another project's quote book, not counted here")
        if not unknown:
            return
        what = ", ".join(f"magic {m}{' (hand trades)' if m == 0 else ''}: {q:+g} lot"
                         for m, q in sorted(unknown.items()))
        msg = (f"{SYMBOL_VENUE} on the quote terminal holds tickets this bot cannot see "
               f"({what}); this leg reads magic {getattr(client, 'magic', '?')}"
               + (f" and adopts {', '.join(map(str, MT5_QUOTE_ADOPT_MAGICS))}"
                  if MT5_QUOTE_ADOPT_MAGICS else "")
               + f". Its position would read flatter than it is, and the startup hedge "
                 f"would trade the difference against a hedge that is right. Close those "
                 f"tickets, or adopt them: MT5_QUOTE_ADOPT_MAGICS = "
                 f"{sorted(unknown)} (and MT5_ADOPT_MAGICS for their hedge, if it is under "
                 f"another magic too)")
        if LIVE_TRADING:
            raise RuntimeError(msg + " — refusing to start LIVE")
        _log(f"WARNING: {msg} (dry run: no order is sent)")

    def _check_foreign_hedge_book(self, drift: float) -> None:
        """Refuse a LIVE start when the startup hedge would land on top of
        a hedge book this bot cannot see.

        The parity read counts only this bot's magic (and MT5_ADOPT_MAGICS).
        A book left under another magic — the project's MT5_MAGIC changed,
        tickets opened by hand — reads as "no hedge", and the startup hedge
        sends all of it again: on 2026-10-15 a 316.6-lot startup hedge for a
        book already held under another magic was stopped only because it
        exceeded the symbol's volume_max — sent, MT5 would have held twice
        the venue position (+633 lots). So: when the
        drift needs a hedge, and SYMBOL_MT5 holds positions of an UNKNOWN
        magic on the side that hedge would add to, the start is refused. A
        magic of another project in this catalogue that hedges the same
        symbol is that project's book, and is only named."""
        need = -float(drift)                     # the hedge, in venue units
        if abs(need) < HEDGE_THRESHOLD_UNITS:
            return
        try:
            positions = self.mt5.get_positions(SYMBOL_MT5)
        except Exception as e:                              # noqa: BLE001
            _log(f"foreign hedge book check skipped: {type(e).__name__}: {e}")
            return
        by_magic: dict[int, float] = {}
        for p in positions:
            m = _position_magic(p)
            if m is None or _book_position(p):
                continue
            lots = p.size if p.side is PositionSide.LONG else -p.size
            by_magic[m] = by_magic.get(m, 0.0) + lots
        same_side = {m: q for m, q in by_magic.items()
                     if abs(q) > 1e-9 and (q > 0) == (need > 0)}
        if not same_side:
            return
        known = self._other_project_magics()
        theirs = {m: q for m, q in same_side.items() if m in known}
        unknown = {m: q for m, q in same_side.items() if m not in known}
        if theirs:
            _log("note: " + ", ".join(f"magic {m} ({known[m]}) holds {q:+g} lot {SYMBOL_MT5}"
                                      for m, q in sorted(theirs.items()))
                 + " — another project's hedge book, not counted here")
        if not unknown:
            return
        lots_need = _hedge_lots(abs(need) / self.contract_size, self.volume_step,
                                self.volume_min, HEDGE_ROUND_FRACTION)
        held = ", ".join(f"magic {m}: {q:+g} lot" for m, q in sorted(unknown.items()))
        held_units = sum(unknown.values()) * self.contract_size
        msg = (f"{SYMBOL_MT5} holds positions of a magic that is not this bot's "
               f"({MT5_MAGIC}) nor another project's — {held} ({held_units:+.4f} "
               f"{UNIT_LABEL}) — on the side the startup hedge would add to "
               f"({'buy' if need > 0 else 'sell'} {lots_need:g} lot for a drift of "
               f"{drift:+.4f} {UNIT_LABEL}). That looks like this strategy's own hedge "
               f"book under an old magic: hedging now would double it. Close or re-tag "
               f"those tickets, or set MT5_ADOPT_MAGICS = "
               f"{sorted(unknown)} to count them as this bot's book")
        if LIVE_TRADING:
            raise RuntimeError(msg + " — refusing to start LIVE")
        _log(f"WARNING: {msg} (dry run: starting anyway)")

    def _check_same_platform(self) -> None:
        """An MT5 quote leg on the SAME gateway as the hedge (one account,
        two symbols): the two leases need different magics and the legs
        different symbols, or the gateway refuses the second lease / each
        leg would count the other's tickets. Refuses to start otherwise."""
        if not getattr(self.venue.client, "market_orders", False):
            return
        v_port = (VENUE_CLIENT_OPTIONS or {}).get("gateway_port")
        h_port = (MT5_CLIENT_OPTIONS or {}).get("gateway_port")
        if not v_port or str(v_port) != str(h_port):
            return
        v_magic = int((VENUE_CLIENT_OPTIONS or {}).get("magic") or 0)
        if v_magic == int(MT5_MAGIC or 0):
            raise RuntimeError(
                f"same platform (both legs on the MT5 gateway at port {v_port}): the quote "
                f"leg's VENUE_CLIENT_OPTIONS['magic'] must differ from MT5_MAGIC "
                f"({MT5_MAGIC}) — each leg is its own magic's tickets")
        if SYMBOL_VENUE == SYMBOL_MT5:
            raise RuntimeError(f"same platform: SYMBOL_VENUE and SYMBOL_MT5 are both "
                               f"{SYMBOL_MT5!r} — the two legs must be different symbols")
        _log(f"same platform: one MT5 account (gateway port {v_port}) carries both legs — "
             f"{SYMBOL_VENUE} on magic {v_magic}, {SYMBOL_MT5} on magic {MT5_MAGIC}")

    # ── EXECUTION_MODE 'market': both legs at once ──────────────────────────
    def _fire_pair(self, key: str, t: dict) -> None:
        """One MARKET PAIR: the MT5 hedge is handed to the event hedger
        FIRST (its thread sends it at once) and the venue market order goes
        out on this thread at the same time; its answer is the venue fill,
        booked here. The hedger saw a synthetic fill of the ORDERED size: if
        the venue filled a different size (or nothing), the hedger's residue
        is corrected by the difference, quotes come down and the reconciler's
        re-check fixes the real exposure — the user's rule: a refused leg is
        never chased here."""
        now = time.time()
        if IOC_MODE and key in self.orders:
            return              # its last IOC is not settled yet: never two at once
        if self._direction_blocked(key, t["side"]):
            return
        if self._pair_latched and t["purpose"] != "exit":
            # entries stay blocked until a restart; EXITS still go: they
            # close risk, and on a margin refusal they free the margin
            self._log_once("pair_latched", f"ENTRIES STOPPED: {self._pair_latched} — exits "
                                           f"still fire; restart the bot once the cause "
                                           f"is fixed")
            return
        if t["purpose"] != "exit" and getattr(self, "_anchor_uncertain", False):
            # a fill landed right by a position read, so the position the
            # strategy sized this entry from may not hold it yet: no entry
            # until a read says what the position is (2026-11-18 09:56:42:
            # rung L1 sized from +5 oz when +10 was held, filled to +15 against
            # a 10 oz target). Disarmed, so it re-arms on the strict test.
            # Exits go: they only reduce, and are clamped to the venue's own
            # figure
            self._basis_armed.pop(key, None)
            self._log_once("entry_unconfirmed", "entries wait: the last fill landed by a "
                                                "position read - the next read confirms the "
                                                "position first")
            return
        self._last_msgs.pop("entry_unconfirmed", None)
        if t["purpose"] == "exit" and LIVE_TRADING:
            if getattr(self, "_anchor_uncertain", False):
                # the same doubt stops exits: the last fill was NOT added to
                # the position (it may already be in the read), so the figure
                # an exit is sized from can be a fill behind - an exit of a
                # position already closed OPENS the opposite one (2026-11-18
                # 19:02:08, then a 40-minute flip-flop). The next read says
                self._bal_dirty = True
                self._log_once("exit_unconfirmed", "exits wait: the last fill landed by a "
                                                   "position read - the next read confirms "
                                                   "the position first")
                return
            self._last_msgs.pop("exit_unconfirmed", None)
            t = self._clamp_exit_to_venue(key, t)
            if t is None:
                return
        held = self.__dict__.setdefault("_pair_held", {})
        if now < held.get(key, 0.0):
            return              # its quote leg was refused: not again for a while
        fired = self.__dict__.setdefault("_fired_t", {})
        if now - fired.get(key, 0.0) < PAIR_REFIRE_S:
            return
        amount = self._placeable_amount(key, t)
        if amount is None or self.hedger is None:
            return
        amount = self._one_order_amount(key, t["side"], amount)
        if amount is None:
            return
        k0 = self.venue_ticker
        vpx = float(((k0.ask if t["side"] == "buy" else k0.bid) if k0 is not None else 0.0)
                    or t.get("price") or 0.0)
        if t["purpose"] == "entry" and self._vol_entry_blocked(key, amount, vpx, resting=False):
            return
        if t["purpose"] == "entry" and self._account_margin_blocked(key, amount, vpx):
            return
        vol_token = self._vol_reserve("venue", amount * vpx * self._q2usd(), t["purpose"], key)
        if vol_token is None:
            return
        fired[key] = now
        self._last_fire_t = now
        if IOC_MODE:
            self._send_ioc(key, t, amount, vpx, vol_token, now)
            return
        # an EOD round's check judges the venue against the position BEFORE
        # the order plus what it filled: the anchor after the fill is no
        # judge (a fill within POSITION_READ_SETTLE_S of a read is left out
        # of it, and the check expected +50 for a venue rightly at +49,
        # stopping the close with 49 oz left over the rollover, 2026-11-30)
        pre_units = self._position_units()
        side = t["side"]
        signed = amount if side == "buy" else -amount
        k = self.venue_ticker
        syn = Trade(exchange="pair", trade_id=f"pair-{key}-{int(now * 1000)}",
                    symbol=SYMBOL_VENUE,
                    side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                    amount=self.venue.to_contracts(amount), price=float(t["price"] or 0.0),
                    order_id=f"pair-{key}", timestamp=datetime.now(timezone.utc))
        self.hedger.submit(syn)                # the MT5 leg leaves now, on its thread
        basis_seen = None
        if k is not None and self.ref_bid is not None and self.ref_ask is not None:
            basis_seen = (k.ask - self.ref_bid) if side == "buy" else (k.bid - self.ref_ask)
        o = None
        err = ""
        try:
            o = self.venue.place_market(side, amount)
        except Exception as e:                              # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        filled = self.venue.to_units(o.filled) if o is not None and o.filled else 0.0
        # what filled is booked below (_book); the rest stays reserved until
        # a broker read can show whether it filled after all
        self._vol_settle(vol_token, filled * vpx)
        if filled <= POS_EPS:
            why = err or (((o.raw or {}) if o is not None and isinstance(o.raw, dict) else {})
                          .get("comment") or "no fill")
            self.hedger.parity_sent(-signed, f"{key}: venue leg refused")
            self.hedge_ok = False
            self._recheck_at = now + RECONCILE_RECHECK_DELAY_S
            self._bal_dirty = True
            # never straight back at it: the hedge latch clears as soon as
            # the hedge is booked, and each retry costs a hedge and its unwind
            # (2026-10-14: 130 refused 'No money' pairs in 19 minutes)
            held[key] = now + (EOD_REFUSED_HOLD_S if key == EOD_KEY else PAIR_REFUSED_HOLD_S)
            low = why.lower()
            if any(w in low for w in ("no money", "10019", "insufficient", "margin")):
                self._pause_entries(t)
            self._pair_refusals += 1
            if self._pair_refusals >= PAIR_REFUSED_LATCH:
                self._pair_latched = (f"{self._pair_refusals} quote legs refused in a row "
                                      f"(last: {why})")
            _log(f"ERROR: PAIR {key}: the {SYMBOL_VENUE} {side} {amount:g} market order was "
                 f"refused ({why}) while the {SYMBOL_MT5} leg went out — quotes down; the "
                 f"reconciler re-checks in {RECONCILE_RECHECK_DELAY_S:g}s and fixes the "
                 f"exposure")
            return
        self._pair_refusals = 0
        f_signed = filled if side == "buy" else -filled
        if abs(f_signed - signed) > POS_EPS:
            self.hedger.parity_sent(f_signed - signed, f"{key}: venue filled {filled:g} of "
                                                       f"{amount:g}")
            self._recheck_at = now + RECONCILE_RECHECK_DELAY_S
        px = float(o.price) if o.price else float(t["price"] or 0.0)
        self._last_fire_t = time.time()
        rec = OrderRec(key=key, side=side, purpose=t["purpose"],
                       level_index=t["level_index"], level=t["level"],
                       grid_level=t.get("grid_level"), order_id=o.order_id, price=px,
                       amount=filled, placed_t=now, taker=True)
        rec.rest_cum = filled
        self.orders[key] = rec
        self.counters["quotes_placed"] += 1
        nd = _price_nd(px)
        _log(f"PAIR {key}: {SYMBOL_VENUE} {side} {filled:g} {UNIT_LABEL} @ {px} "
             f"({(time.time() - now) * 1000:.0f} ms), {SYMBOL_MT5} "
             f"{'sell' if side == 'buy' else 'buy'} sent alongside — basis seen "
             + (f"{basis_seen:+.{nd}f}" if basis_seen is not None else "n/a")
             + f" vs level {t['level']:+g}")
        self._book(rec, source="place")
        self._retire_rec(rec)
        if key == EOD_KEY:
            self._eod_round_sent(now, pre_units + f_signed)

    # ── the end-of-day close (EOD_CLOSE_AT) ─────────────────────────────────
    def _eod_window(self, now: float) -> Optional[float]:
        """The close time of the EOD window ``now`` is in, else None. The
        window runs from the close time until the MT5 symbol reopens after
        its daily break (the first session reopen seen after the close), or
        EOD_RESUME_MAX_H at the latest — so a bot restarted the next morning
        is not held."""
        start = _eod_start(now)
        if start is None or now - start > EOD_RESUME_MAX_H * 3600.0:
            return None
        reopen = getattr(self, "_session_reopen_t", None)
        saved = self.__dict__.get("_eod_saved_reopen")
        if saved is None:
            try:
                saved = float(json.loads(EOD_FILE.read_text(encoding="utf-8")).get("reopen_t") or 0.0)
            except (OSError, ValueError, TypeError):
                saved = 0.0
            self._eod_saved_reopen = saved
        if max(reopen or 0.0, saved) > start:
            return None
        # the hedge symbol ticked after the rollover: its break is over (a
        # freshly started bot sees it on its first live tick)
        if self.__dict__.get("_mt5_tick_t", 0.0) > _eod_rollover(start):
            return None
        if self._eod_day != start:             # a new close: fresh round state
            self._eod_day, self._eod_rounds = start, 0
            self._eod_pending, self._eod_failed = None, None
            self._eod_last_t = None
        return start

    def _eod_closing(self, now: float) -> bool:
        """In the EOD window with a position left to close (and no failed
        check): the close bypasses the calendar blackouts and every gate."""
        start = self._eod_window(now)
        return (start is not None and self._eod_failed is None
                and now < _eod_rollover(start)
                and abs(self._position_units()) >= max(self.amount_min, POS_EPS))

    def _eod_orders(self, now: float) -> list[DesiredOrder]:
        """The EOD close's next round: ONE exit of the order size against
        the position — only once the previous round has checked out."""
        # the last round is checked too: "flat" in the books is not flat on
        # both legs until the check says so
        if self._eod_failed is not None or not self._eod_round_checked(now):
            return []
        start = self._eod_day or now
        if now >= _eod_rollover(start) and self._eod_pending is None:
            # past the rollover: the close has nothing left to avoid -
            # nothing is closed; entries wait for the market to tick again
            self._log_once("eod_late", f"EOD window ({EOD_CLOSE_AT}) but past the rollover "
                                       f"- nothing is closed; no new entries until "
                                       f"{SYMBOL_MT5} trades again")
            return []
        pos = self._position_units()
        if abs(pos) < max(self.amount_min, POS_EPS):
            self._log_once("eod_flat", "EOD CLOSE: flat — no new entries until "
                                       f"{SYMBOL_MT5} reopens after its daily break")
            return []
        # EOD_ROUND_DELAY_S between two rounds' orders (the check above runs
        # as soon as it can; only the NEXT order waits)
        last = getattr(self, "_eod_last_t", None)
        if last is not None and now - last < EOD_ROUND_DELAY_S:
            return []
        size = min(abs(pos), self._clip_units() or abs(pos))
        if self._eod_rounds == 0 and self._eod_pending is None:
            _log(f"EOD CLOSE: {EOD_CLOSE_AT} — closing {pos:+g} {UNIT_LABEL} in rounds of "
                 f"{size:g} at least {EOD_ROUND_DELAY_S:g}s apart, each checked on both "
                 f"legs before the next; no new entries "
                 f"until {SYMBOL_MT5} reopens")
        return [DesiredOrder(key=EOD_KEY, side="buy" if pos < 0 else "sell", purpose="exit",
                             level_index=0, level=0.0, size=round(size, 8))]

    def _eod_round_checked(self, now: float) -> bool:
        """True when the last round (if any) has checked out on BOTH legs:
        the venue position is where the round left it, and the MT5 net
        matches it (parity within RECONCILE_TOLERANCE_UNITS). Re-read, not
        trusted from the books; a round that does not check out within
        EOD_ROUND_TIMEOUT_S stops the close."""
        p = self._eod_pending
        if p is None:
            return True
        if now - p["t"] < 1.0:
            return False                       # give both terminals a moment
        if not LIVE_TRADING:
            venue, mt5 = self.paper_pos_units, -self.paper_pos_units
        else:
            try:
                self.venue.read_position()
                venue = float(self.venue.position_units or 0.0)
                mt5 = self._read_mt5_net_units()
            except Exception as e:                          # noqa: BLE001
                venue = mt5 = None
                self._log_once("eod_read", f"EOD CLOSE: round check read failed: {e}")
        if venue is not None and abs(venue - p["expected"]) <= max(self.amount_min, POS_EPS) / 2 \
                and abs(venue + mt5) < RECONCILE_TOLERANCE_UNITS:
            self._eod_pending = None
            self.venue_pos_units = venue
            _log(f"EOD CLOSE: round {self._eod_rounds} checked — {SYMBOL_VENUE} {venue:+g}, "
                 f"{SYMBOL_MT5} hedge {mt5:+g} {UNIT_LABEL}")
            return True
        if now - p["t"] > EOD_ROUND_TIMEOUT_S:
            self._eod_failed = (f"round {self._eod_rounds} did not check out in "
                                f"{EOD_ROUND_TIMEOUT_S:g}s (venue {venue}, expected "
                                f"{p['expected']:+g}; MT5 {mt5})")
            self._recheck_at = now
            _log(f"ERROR: EOD CLOSE stopped: {self._eod_failed} — the reconciler re-checks "
                 f"the hedge now; no new entries until {SYMBOL_MT5} reopens")
        return False

    def _eod_round_sent(self, now: float, expected: Optional[float] = None) -> None:
        """A round filled: its check is due before the next one. ``expected``:
        where the venue should now be (the position before the round plus
        its fill); None = the books' position (a paper round moves it)."""
        self._eod_rounds += 1
        self._eod_last_t = now
        self._eod_pending = {"t": now, "expected": (self._position_units() if expected is None
                                                    else round(expected, 8))}

    def _load_paper(self) -> None:
        """The paper book of a market-mode dry run survives restarts."""
        try:
            d = json.loads(PAPER_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        self.paper_pos_units = float(d.get("pos_units") or 0.0)
        self.paper_realized_usd = float(d.get("realized_usd") or 0.0)
        self.paper_pairs = int(d.get("pairs") or 0)
        self._paper_vl = Ledger.from_dict(d.get("venue_ledger"))
        self._paper_hl = Ledger.from_dict(d.get("mt5_ledger"))

    def _check_paper_book(self) -> None:
        """Warn when the persisted paper position no longer fits the order
        size: paper_state.json outlives a size change (63 units left by a
        GRID_LEVEL_UNITS change, 2026-10-27), and the grid then walks from a
        position its levels cannot have made. Never changes the book."""
        pos = self.paper_pos_units
        try:
            clip = float(self._clip_units() or 0.0)
        except Exception:                                   # noqa: BLE001
            return
        if abs(pos) < POS_EPS or clip <= POS_EPS:
            return
        steps = abs(pos) / clip
        if abs(steps - round(steps)) > 1e-6:
            _log(f"WARNING: the paper position {pos:+g} units ({PAPER_FILE.name}) is not a "
                 f"whole number of orders of {clip:g} — left by an earlier size setting? "
                 f"Delete {PAPER_FILE} with the bot stopped to start the paper book flat")

    def _send_ioc(self, key: str, t: dict, amount: float, vpx: float,
                  vol_token: Optional[str], now: float) -> None:
        """EXECUTION_MODE 'ioc': one IOC limit at the level's price for
        ``amount``. Nothing is hedged here — every fill reaches the event
        hedger from the fills stream, like a resting order's — and nothing
        is booked from the reply (a venue may not say what filled): the
        record is tracked like an order, its fills booked as they arrive and
        settled by :meth:`_settle_iocs`. No fill is no refusal: the book
        moved, the level re-arms on the strict test."""
        side, price = t["side"], t["price"]
        held = self.__dict__.setdefault("_pair_held", {})
        try:
            o = self.venue.place_ioc(side, amount, price,
                                     reduce_only=t["purpose"] == "exit" and REDUCE_ONLY_EXITS)
        except Exception as e:                              # noqa: BLE001
            self._vol_settle(vol_token, 0.0)
            cls = _classify_order_error(e)
            held[key] = now + PAIR_REFUSED_HOLD_S
            low = str(e).lower()
            if any(w in low for w in ("insufficient", "margin")):
                self._pause_entries(t)
            self._order_event_once(f"ioc_{key}", "place", key=key, side=side,
                                   purpose=t["purpose"], price=price, amount=amount,
                                   level=t["level"], result="failed" if cls == "other"
                                   else cls, msg=str(e)[:300], ioc=True)
            self._log_once(f"ioc_{key}:{cls}", f"IOC {key} {side} {amount:g} @ {price} "
                                               f"refused ({cls}): {e}")
            return
        # the fills book their own volume; the reservation is released whole
        self._vol_settle(vol_token, amount * vpx)
        rec = OrderRec(key=key, side=side, purpose=t["purpose"],
                       level_index=t["level_index"], level=t["level"],
                       grid_level=t.get("grid_level"), order_id=o.order_id, price=price,
                       amount=amount, placed_t=now, taker=True, ioc=True)
        self.orders[key] = rec
        self.counters["quotes_placed"] += 1
        self._order_event_clear(f"ioc_{key}")
        self._order_event("place", key=key, side=side, purpose=t["purpose"],
                          order_id=o.order_id, price=price, amount=amount,
                          level=t["level"], ms=round((time.time() - now) * 1000, 1),
                          result="ok", ioc=True)
        _log(f"IOC {key}: {SYMBOL_VENUE} {side} up to {amount:g} {UNIT_LABEL} @ {price} "
             f"(spread level {t['level']:+g}; {(time.time() - now) * 1000:.0f} ms) — "
             f"fills hedged as they arrive")
        self._persist_position()

    def _settle_iocs(self) -> None:
        """Settle every IOC record IOC_SETTLE_S after it went out: the final
        state read books what the fills stream has not, and frees the key
        for the level's next IOC. A read that fails leaves it for the next
        pass (_settle keeps a record on a transient error)."""
        now = time.time()
        for key, rec in list(self.orders.items()):
            if rec.ioc and now - rec.placed_t >= IOC_SETTLE_S:
                self._settle(key, cancel_first=False, reason="IOC done")

    def _paper_fire(self, key: str, t: dict) -> None:
        """A market pair on paper: the venue at its touch, MT5 at its touch
        (the opposite side), both ledgers booked, the paper position moved —
        so the grid walks exactly as it would live."""
        now = time.time()
        fired = self.__dict__.setdefault("_fired_t", {})
        if now - fired.get(key, 0.0) < PAIR_REFIRE_S:
            return
        k = self.venue_ticker
        if k is None or self.xau_bid is None or self.xau_ask is None:
            return
        fired[key] = now
        if not hasattr(self, "_paper_vl"):
            self._load_paper()
        side, units = t["side"], float(t["amount"])
        hedge_side = "sell" if side == "buy" else "buy"
        v_px = float(k.ask if side == "buy" else k.bid)
        if IOC_MODE:
            got = self._paper_ioc_fill(side, units, float(t["price"]))
            if got is None:
                del fired[key]          # nothing at the level: not a fire
                return
            units, v_px = got
        h_px = float(self.xau_bid if side == "buy" else self.xau_ask)
        basis = v_px - HEDGE_RATIO * h_px
        realized = (self._paper_vl.apply(side, units, v_px)
                    + self._paper_hl.apply(hedge_side, units * HEDGE_RATIO, h_px))
        self.paper_realized_usd += realized
        self.paper_pairs += 1
        self._last_fill_t = now           # MIN_ORDER_INTERVAL_S paces paper pairs too
        self.paper_pos_units = round(self.paper_pos_units + (units if side == "buy" else -units), 8)
        # the tracked position follows: a read of the paper book must never
        # look like a divergence, which would hold the next pair back
        self.pos_units = self.paper_pos_units
        if key == EOD_KEY:
            self._eod_round_sent(now)
        edge = (t["level"] - basis) if side == "buy" else (basis - t["level"])
        nd = _price_nd(v_px)
        _log(f"PAPER PAIR {key}: {SYMBOL_VENUE} {side} {units:g} @ {v_px} | {SYMBOL_MT5} "
             f"{hedge_side} @ {h_px} -> basis {basis:+.{nd}f} vs level {t['level']:+g} "
             f"({edge:+.{nd}f} through) | paper pos {self.paper_pos_units:+g}, realized "
             f"{realized:+.2f} (total {self.paper_realized_usd:+.2f} USD, "
             f"{self.paper_pairs} pairs)")
        row = {"ts": now, "key": key, "purpose": t["purpose"], "side": side, "units": units,
               "venue_px": v_px, "mt5_side": hedge_side, "mt5_px": h_px,
               "basis": round(basis, 6), "level": t["level"], "edge": round(edge, 6),
               "realized_usd": round(realized, 4), "paper_pos": self.paper_pos_units,
               "paper_realized_usd": round(self.paper_realized_usd, 4)}
        try:
            REPORT_DIR_PAPER = STRATEGY_DIR / "report"
            REPORT_DIR_PAPER.mkdir(exist_ok=True)
            with (REPORT_DIR_PAPER / "paper_trades.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            _atomic_write(PAPER_FILE, {"pos_units": self.paper_pos_units,
                                       "realized_usd": self.paper_realized_usd,
                                       "pairs": self.paper_pairs, "updated_utc": _utcnow(),
                                       "venue_ledger": self._paper_vl.to_dict(),
                                       "mt5_ledger": self._paper_hl.to_dict()})
        except OSError as e:
            self._log_once("paper_io", f"warning: paper book not written: {e}")

    def _paper_ioc_fill(self, side: str, units: float,
                        limit: float) -> Optional[tuple[float, float]]:
        """What an IOC buy (sell) of ``units`` at ``limit`` would take from
        the venue's last order book: every ask (bid) at the limit or better,
        up to ``units`` -> (units filled, average price), or None when the
        book holds nothing there. No book: the touch alone."""
        get_book = getattr(self.feed, "get_book", None) if getattr(self, "feed", None) else None
        book = None
        try:
            book = get_book() if get_book else None
        except Exception:                                   # noqa: BLE001
            book = None
        rows = (book or {}).get("asks" if side == "buy" else "bids") or []
        if not rows:
            k = self.venue_ticker
            px = None if k is None else (k.ask if side == "buy" else k.bid)
            ok = px is not None and (px <= limit + 1e-9 if side == "buy"
                                     else px >= limit - 1e-9)
            return (units, float(px)) if ok else None
        got = cost = 0.0
        for px, size in rows:
            px = float(px)
            if (px > limit + 1e-9) if side == "buy" else (px < limit - 1e-9):
                break
            take = min(self.venue.to_units(float(size)), units - got)
            got += take
            cost += take * px
            if got >= units - POS_EPS:
                break
        got = self.venue.amount_to_precision(got) if got > 0 else 0.0
        if got < max(self.amount_min, POS_EPS):
            return None
        return got, cost / got if got else 0.0

    def _fresh_target(self, key: str, t: dict) -> Optional[dict]:
        """Re-price ``t`` off the MT5 tick and venue book as they are NOW,
        just before the order call. The pass priced every target up front,
        and the order calls before this one (a cancel, an earlier key's
        replace) can take seconds; an order sent at a price that old rests
        on the wrong side of a moved market and is picked off (2026-10-08,
        XAU perp: a sell priced off a 2 s old ask landed 0.06 below the live
        one and filled at once). The level stays the one the pass chose;
        only the reference moves. None = no valid price now (or no MT5
        tick): place nothing this pass. The de-risk exit is exempt: its
        level is the touch itself, recomputed every pass."""
        if key == RISK_FLAT_KEY:
            return t
        mt5 = getattr(self, "mt5", None)
        if mt5 is not None:
            try:
                xau = mt5.get_ticker(SYMBOL_MT5)
            except Exception as e:
                self._log_once("fresh_tick", f"{key}: no fresh {SYMBOL_MT5} tick to "
                                             f"price against ({e}) — not sent this pass")
                return None
            self._last_msgs.pop("fresh_tick", None)
            if xau.bid and xau.ask:
                self.xau_bid, self.xau_ask, self.xau_mid = xau.bid, xau.ask, xau.mid
        if PRICE_REFERENCE != "mt5":
            self._update_ref(time.time(), sample=False)
        feed = getattr(self, "feed", None)
        if feed is not None:
            tk = feed.get_ticker()
            if tk is not None and feed.ticker_age_s <= VENUE_TICKER_STALE_S:
                self.venue_ticker = tk
        if self.ref_bid is None or self.ref_ask is None or self.venue_ticker is None:
            return t                 # nothing to re-price against: the pass's price
        price = (self._taker_price(t["side"], t["level"]) if t.get("taker")
                 else self._maker_price(t["side"], t["level"]))
        if price is None:
            return None
        if abs(price - t["price"]) > 1e-9:
            self.counters["requotes_refreshed"] = self.counters.get("requotes_refreshed", 0) + 1
            return {**t, "price": price, "planned_price": t["price"]}
        return t

    def _crosses_tob(self, side: str, price: float) -> bool:
        """True when a ``side`` limit at ``price`` is marketable against the
        bot's latest venue top of book (``venue_ticker``, refreshed from the
        feed in the same fast pass): a sell at or below the best bid, a buy
        at or above the best ask. No book: False (re-pricing goes on)."""
        k = self.venue_ticker
        bid, ask = getattr(k, "bid", None), getattr(k, "ask", None)
        if bid is None or ask is None:
            return False
        return price <= bid if side == "sell" else price >= ask

    def _requote_min_move(self) -> float:
        """How far the target must drift before a resting quote is moved.
        ``REQUOTE_MIN_MOVE`` when set; ``0`` means EVERY change -- which on a
        venue is every change of at least one price tick, since targets are
        rounded to the tick: half a tick is the threshold, so an unchanged
        price (difference exactly 0) is never re-sent."""
        if REQUOTE_MIN_MOVE and REQUOTE_MIN_MOVE > 0:
            return float(REQUOTE_MIN_MOVE)
        tick = float(getattr(self.venue, "price_tick", 0.0) or 0.0)
        return max(tick * 0.5, 1e-9)

    def _amend(self, rec: OrderRec, t: dict) -> str:
        if getattr(self, "_halt_reason", None) or getattr(self, "_loss_paused", None):
            return "resting"    # HALTED / PAUSED: nothing is amended (the sync cancels it)
        if self._amend_nonblocking():
            return self._amend_async(rec, t)
        return self._amend_now(rec, t)

    # ── AMEND_NONBLOCKING: amends that do not wait for their reply ───────────
    def _amend_nonblocking(self) -> bool:
        """AMEND_NONBLOCKING is on. A venue whose amend REPLACES the order
        (Hyperliquid: a new id, the unfilled size re-rested) takes it too,
        one amend per order in flight (:meth:`_amend_max_inflight`)."""
        return bool(AMEND_NONBLOCKING)

    def _amend_max_inflight(self) -> int:
        """How many amends of one order may wait for a reply at once. ONE
        where the amend replaces the order: a second would name an id the
        first has already replaced, and size a replacement off a fill
        count the first may still change."""
        if getattr(self.venue, "amend_replaces", False):
            return 1
        return AMEND_MAX_INFLIGHT

    def _amend_async(self, rec: OrderRec, t: dict) -> str:
        """Send the amend on a worker thread and return at once. The reply is
        applied on the loop thread by :meth:`_drain_amends`; until then the
        order's confirmed ``price`` stays put and ``quoted_price`` is this
        one. Returns ``"amended"`` (sent: nothing to retry this pass)."""
        if len(rec.amends) >= self._amend_max_inflight():
            # never a second amend of an order past the cap — on a venue whose
            # amend REPLACES the order it would name an id already replaced.
            # _sync_quotes checks first; this holds for any other caller
            return "resting"
        pool = self.__dict__.get("_amend_pool")
        if pool is None:
            pool = self._amend_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="amend")
            self._amend_replies = queue.SimpleQueue()
            _log(f"amends: NON-BLOCKING (AMEND_NONBLOCKING) — up to "
                 f"{self._amend_max_inflight()} per order in flight, each applied "
                 f"when the venue answers"
                 + (" (the amend REPLACES the order: a fill under the new id is held "
                    "until the reply names it)" if self.venue.amend_replaces else ""))
        units = rec.amount
        replaces = bool(self.venue.amend_replaces)
        if replaces:
            # as the blocking path: the replacement carries only what is
            # still unfilled, or the filled part is bought a second time
            units = rec.unfilled
            if units <= POS_EPS:
                self._log_once(f"amend_{rec.key}:done",
                               f"amend {rec.key}: nothing left unfilled — settling")
                self._settle(rec.key, cancel_first=False,
                             reason="amend: nothing left to rest")
                return "settled" if rec.key not in self.orders else "resting"
            self._replace_pending = self.__dict__.get("_replace_pending", 0) + 1
        rec.amend_seq += 1
        p = {"seq": rec.amend_seq, "key": rec.key, "order_id": rec.order_id,
             "side": rec.side, "price": t["price"], "level": t["level"],
             "grid_level": t.get("grid_level"), "units": units, "replaces": replaces,
             "from_price": rec.quoted_price, "purpose": rec.purpose,
             "t0": time.perf_counter(), "offset_note": self._offset_note(t)}
        rec.amends.append(p)
        replies = self._amend_replies

        def work() -> None:
            try:
                res, err = self.venue.edit_limit(p["order_id"], p["side"], p["price"],
                                                 units=p["units"]), None
            except Exception as e:                          # noqa: BLE001
                res, err = None, e
            replies.put((p, res, err))
        pool.submit(work)
        return "amended"

    def _drain_amends(self) -> None:
        """Apply every amend reply that has come back (loop thread only)."""
        replies = self.__dict__.get("_amend_replies")
        if replies is None:
            return
        while True:
            try:
                p, res, err = replies.get_nowait()
            except queue.Empty:
                break
            try:
                if p.get("replaces"):
                    self._replace_pending = max(
                        self.__dict__.get("_replace_pending", 0) - 1, 0)
                self._amend_reply(p, res, err)
            except Exception as e:                          # noqa: BLE001
                _log(f"amend {p.get('key')}: reply not applied ({type(e).__name__}: {e})")
        self._release_held_fills()

    #: a fill held for a replacing amend's reply is let go after this long
    #: whatever happened (a reply that never comes must not hide a fill)
    HELD_FILL_MAX_S = 15.0

    def _hold_fill(self, tr) -> bool:
        """A fill for an order id this bot does not know, while an amend
        that REPLACES an order is in flight: most likely the replacement,
        filled before its reply named it. Held (True) until the reply comes;
        the hedger has it already, so the hedge does not wait."""
        if not self.__dict__.get("_replace_pending", 0):
            return False
        if tr.order_id in self._retired:
            return False
        held = self.__dict__.setdefault("_held_fills", [])
        held.append((time.time(), tr))
        self.counters["fills_held"] = self.counters.get("fills_held", 0) + 1
        return True

    def _release_held_fills(self) -> None:
        """Back onto the fill queue once no replacing amend is in flight
        (the replies have named every new id), or after HELD_FILL_MAX_S."""
        held = self.__dict__.get("_held_fills")
        if not held:
            return
        now = time.time()
        if self.__dict__.get("_replace_pending", 0) and now - held[0][0] < self.HELD_FILL_MAX_S:
            return
        self._held_fills = []
        for _t, tr in held:
            self.fill_q.put(tr)
        self._wake.set()

    def _cancel_orphan(self, order_id: str, p: dict) -> None:
        """Cancel a replacement the bot no longer tracks; a failure is left
        to the stray sweep / order poll, which find it."""
        t0 = time.perf_counter()
        try:
            self.venue.cancel(order_id)
            res, msg = "ok", None
        except Exception as e:                              # noqa: BLE001
            res, msg = _classify_order_error(e), str(e)[:300]
        self._order_event("cancel", key=p["key"], side=p["side"], purpose=p["purpose"],
                          order_id=order_id, price=p["price"], amount=p["units"],
                          ms=self._ms_since(t0), result=res, msg=msg,
                          reason="replacement of an order settled while its amend "
                                 "was in flight")
        _log(f"amend {p['key']}: the venue replaced {p['order_id']} -> {order_id} after "
             f"the bot had settled it — cancelling the replacement ({res})")

    def _amend_reply(self, p: dict, res, err: Optional[Exception]) -> None:
        """One amend's reply. A reply for an order that is no longer this
        key's (settled, replaced) is logged and dropped. OK: the confirmed
        price moves, unless a NEWER amend was confirmed already (replies can
        cross). Gone / filled: settled as the blocking path does. Anything
        else: the order rests where it was last confirmed."""
        key = p["key"]
        ev = {"key": key, "side": p["side"], "purpose": p["purpose"],
              "order_id": p["order_id"], "from_price": p["from_price"],
              "price": p["price"], "amount": p["units"], "level": p["level"],
              "async": True}
        ms = self._ms_since(p["t0"])
        rec = self.orders.get(key)
        if rec is not None:
            rec.amends = [a for a in rec.amends if a["seq"] != p["seq"]]
        if rec is None or (rec.order_id != p["order_id"]
                           and p["order_id"] not in rec.prior_ids):
            new_id = str((res or {}).get("id") or "") if err is None else ""
            self._order_event("amend", **ev, ms=ms,
                              result="late" if err is None else _classify_order_error(err),
                              msg=None if err is None else str(err)[:300],
                              new_order_id=new_id or None)
            if new_id and new_id != p["order_id"] and self._rec_by_order_id(new_id) is None:
                # the venue REPLACED an order this bot had settled meanwhile
                # (a cancel of the old id raced the amend): the replacement
                # rests on the book and nothing here tracks it — pull it
                self._cancel_orphan(new_id, p)
            return
        if err is not None:
            cls = _classify_order_error(err)
            self._order_event_once(f"amend_{key}", "amend", **ev, ms=ms,
                                   result="failed" if cls == "other" else cls,
                                   msg=str(err)[:300])
            self._log_once(f"amend_{key}:{cls}", f"amend {key} failed ({cls}): {err}")
            if cls == "gone":
                # cancel FIRST: with amends in flight together a "gone" may
                # be the venue refusing a second pending amend on a LIVE
                # order — dropped uncancelled, it would rest untracked beside
                # its replacement. A truly gone order's cancel just fails.
                self._settle(key, cancel_first=True, reason="amend: order gone")
            return
        status = str((((res or {}).get("info") or {}).get("editStatus") or {})
                     .get("status") or "").lower()
        filled = status == "filled" or (res or {}).get("status") == "closed"
        self._order_event_clear(f"amend_{key}")
        self._order_event("amend", **ev, ms=ms, result="filled" if filled else "ok",
                          new_order_id=str((res or {}).get("id") or "") or None)
        if filled:
            self._log_once(f"amend_{key}:gone", f"amend {key}: order already filled — settling")
            self._settle(key, cancel_first=False, reason="amend: order filled")
            return
        for c in ("gone", "post_only", "other"):
            self._last_msgs.pop(f"amend_{key}:{c}", None)
        new_id = str((res or {}).get("id") or "")
        if new_id and new_id != rec.order_id:
            rec.prior_ids.add(rec.order_id)
            _log(f"amend {key}: the venue re-issued the order {rec.order_id} -> {new_id}")
            rec.order_id = new_id
        if p["seq"] <= rec.amend_ok_seq:
            return                      # a newer amend was confirmed first
        rec.amend_ok_seq = p["seq"]
        old = rec.price
        rec.price = p["price"]
        rec.level = p["level"]
        rec.grid_level = p["grid_level"]
        self.counters["quotes_amended"] += 1
        _log(f"AMEND {key} {old} -> {p['price']} (spread level {p['level']:+g}"
             f"{p['offset_note']}; {ms:.0f} ms)")
        self._persist_position()

    def _amend_now(self, rec: OrderRec, t: dict) -> str:
        """Amend a resting order's price in place (the venue's ``editOrder``
        via ccxt ``edit_order``): one API call, the order id — and with it
        the fill accounting — survives, and the post-only flag keeps it
        maker-only. Venues that do not implement ``editOrder`` never reach
        here: :meth:`_sync_quotes` re-prices them by cancel/replace instead
        (``Venue.can_amend``), which costs two calls and a new order id but
        is otherwise identical.

        Returns the outcome so the caller stops retrying a dead order:

        - ``"amended"``  — price moved; keep resting at the new price.
        - ``"settled"``  — the order was GONE (filled / already cancelled).
          Venues report this two ways: an ``orderForEditNotFound`` /
          ``notFound`` status (ccxt raises ``OrderNotFound``) or a
          ``filled`` edit status, which ccxt RETURNS as a closed order rather
          than raising. Both are settled through the normal path
          (:meth:`_settle`, ``cancel_first=False``) — read the order's final
          state and book any fill delta, then drop it — so a filled order is
          NEVER assumed unfilled and the fill is booked exactly once. If that
          settle read itself fails, the record stays and we report
          ``"resting"`` to retry.
        - ``"resting"``  — a would-cross (``postWouldExecute``) rejection
          leaves the order untouched at its old price, and any
          other/transient error is retried conservatively; either way keep
          the record and try again next pass.

        Failure logging is throttled per ``(key, error class)`` — the target
        price is left OUT of the message — so a repeated failure logs once,
        not once per price tick."""
        units = rec.amount
        if self.venue.amend_replaces:
            # the venue cancels and re-rests: the replacement carries only
            # what is still unfilled, or the filled part is bought a second
            # time (Hyperliquid; see OrderRec.unfilled)
            units = rec.unfilled
            if units <= POS_EPS:
                # it filled while we were deciding to re-price it: there is
                # nothing to rest, and a 0-size amend is a rejection
                self._log_once(f"amend_{rec.key}:done",
                               f"amend {rec.key}: nothing left unfilled — settling")
                self._settle(rec.key, cancel_first=False,
                             reason="amend: nothing left to rest")
                return "settled" if rec.key not in self.orders else "resting"
        ev = {"key": rec.key, "side": rec.side, "purpose": rec.purpose,
              "order_id": rec.order_id, "from_price": rec.price, "price": t["price"],
              "amount": units, "level": t.get("level")}
        t0 = time.perf_counter()
        try:
            res = self.venue.edit_limit(rec.order_id, rec.side, t["price"],
                                        units=units)
        except Exception as e:
            cls = _classify_order_error(e)
            self._order_event_once(f"amend_{rec.key}", "amend", **ev, ms=self._ms_since(t0),
                                   result="failed" if cls == "other" else cls,
                                   msg=str(e)[:300])
            self._log_once(f"amend_{rec.key}:{cls}",
                           f"amend {rec.key} failed ({cls}): {e}")
            if cls == "gone":
                # book whatever filled and drop the record — do NOT retry a
                # dead order id (this is the retry storm)
                self._settle(rec.key, cancel_first=False, reason="amend: order gone")
                return "settled" if rec.key not in self.orders else "resting"
            return "resting"
        status = str((((res or {}).get("info") or {}).get("editStatus") or {})
                     .get("status") or "").lower()
        self._order_event_clear(f"amend_{rec.key}")
        self._order_event("amend", **ev, ms=self._ms_since(t0),
                          result=("filled" if status == "filled"
                                  or (res or {}).get("status") == "closed" else "ok"),
                          new_order_id=str((res or {}).get("id") or "") or None)
        if status == "filled" or (res or {}).get("status") == "closed":
            self._log_once(f"amend_{rec.key}:gone",
                           f"amend {rec.key}: order already filled — settling")
            self._settle(rec.key, cancel_first=False, reason="amend: order filled")
            return "settled" if rec.key not in self.orders else "resting"
        for c in ("gone", "post_only", "other"):
            self._last_msgs.pop(f"amend_{rec.key}:{c}", None)
        # A venue whose amend REPLACES the order answers with a NEW id —
        # Hyperliquid's modify does (measured 2026-09-25: the old oid is gone,
        # "never placed, already canceled, or filled", and the amended order
        # rests under a new one). Keeping the old id left the live order
        # untracked: cancels missed it and the stray sweep had to find it.
        new_id = str((res or {}).get("id") or "")
        if new_id and new_id != rec.order_id:
            rec.prior_ids.add(rec.order_id)
            _log(f"amend {rec.key}: the venue re-issued the order "
                 f"{rec.order_id} -> {new_id}")
            rec.order_id = new_id
        old = rec.price
        rec.price = t["price"]
        rec.level = t["level"]      # the level it works NOW (fill marks, heartbeat)
        rec.grid_level = t.get("grid_level")
        self.counters["quotes_amended"] += 1
        _log(f"AMEND {rec.key} {old} -> {t['price']} "
             f"(spread level {t['level']:+g}{self._offset_note(t)})")
        self._persist_position()
        return "amended"

    def _entry_margin(self, units: float, price: float) -> Optional[float]:
        """The margin a perpetual ENTRY needs: notional / leverage x
        ``PLACE_MARGIN_SAFETY`` — the strategy's ``LEVERAGE``, else the
        market's initial-margin rate (1 / its max leverage). None when
        neither is known. A venue whose margin is the BROKER's (an MT5 quote
        leg: the bot cannot set it, and a fixed-rate CFD ignores even the
        account's) is judged on the market's rate alone — LEVERAGE (default
        1 = the whole notional) would refuse every entry."""
        if getattr(getattr(self.venue, "client", None), "broker_margin", False) and getattr(
                self.venue, "im_rate", None):
            per_notional = float(self.venue.im_rate)
        elif LEVERAGE:
            per_notional = 1.0 / float(LEVERAGE)
        elif getattr(self.venue, "im_rate", None):
            per_notional = float(self.venue.im_rate)
        else:
            return None
        return abs(units) * price * per_notional * PLACE_MARGIN_SAFETY

    def _one_order_amount(self, key: str, side: str, amount: float) -> Optional[float]:
        """A pair that REDUCES the position is sized so its quote leg is ONE
        broker order: on a hedging MT5 quote leg at most the oldest ticket it
        closes (:meth:`Venue.single_close_units`) - larger, the gateway
        closes ticket after ticket, a fill and then another order ~0.2 s
        later at a worse price, inside what MIN_ORDER_INTERVAL_S is meant to
        keep quiet after every fill (2026-11-17 20:24-20:25). The hedge is
        the same size, so both legs stay one order each. Any other order,
        or a ticket under the venue minimum, goes as it is.

        None = NOT sent: the position says this order reduces, but the quote
        leg holds no opposite ticket for it to close, so it would OPEN one
        (2026-11-18 19:02: the forced exit sold +1 that was already gone,
        opened -1, bought it back to +1, and looped for 40 minutes)."""
        pos = self._position_units()
        reducing = (pos > POS_EPS and side == "sell") or (pos < -POS_EPS and side == "buy")
        if not reducing:
            return amount
        try:
            cap = self.venue.single_close_units(side)
        except Exception:                                   # noqa: BLE001
            cap = 0.0
        if cap is not None and cap <= POS_EPS:
            self._bal_dirty = True                 # read the position again
            self._log_once(f"no_ticket_{key}_{side}",
                           f"skip {key}: a {side} {amount:g} {UNIT_LABEL} would reduce the "
                           f"{pos:+g} {UNIT_LABEL} this bot counts, but {SYMBOL_VENUE} holds no "
                           f"opposite ticket of magic for it to close - it would OPEN a "
                           f"position, so it is not sent until a read says what is held")
            return None
        self._last_msgs.pop(f"no_ticket_{key}_{side}", None)
        if cap is None or cap >= amount - POS_EPS:
            return amount
        cap = self.venue.amount_to_precision(cap)
        if cap < max(self.amount_min, POS_EPS):
            return amount
        _log(f"one order per pair: {side} {cap:g} {UNIT_LABEL} (the oldest ticket), not "
             f"{amount:g} - the rest goes in the next pair")
        return cap

    def _below_min_order(self, purpose: str, amount: float) -> bool:
        """MIN_ORDER_UNITS: True = this order is smaller than the strategy's
        minimum and is not sent. An exit that closes the whole position (a
        residue below the minimum) and the de-risk exit pass."""
        if not MIN_ORDER_UNITS or amount >= float(MIN_ORDER_UNITS) - POS_EPS:
            return False
        if purpose == "exit":
            if self.derisk_active:
                return False
            if amount >= abs(self._position_units()) - max(self.amount_min, POS_EPS):
                return False
        return True

    def _placeable_amount(self, key: str, t: dict) -> Optional[float]:
        """Pre-place funding check for ENTRIES, against the ACCOUNT the
        strategy shares with every other strategy on it:

        - perpetual: BLOCKED (not shrunk) when notional / leverage x
          ``PLACE_MARGIN_SAFETY`` (default 1) exceeds the account's available
          margin — the sample project's rule. The available margin is the
          venue's own account-wide figure, which nets out the open positions
          (and, where the venue does, the resting orders) of every strategy
          on the account: Kraken Futures ``availableMargin``, Hyperliquid's
          USDC total - hold, Lighter's ``available_balance``. One strategy
          using the margin up blocks the others' entries.
        - spot: a buy is bounded by the free quote balance (÷
          ``SPOT_FUNDS_SAFETY``, so fees and a moving price cannot make it
          unaffordable), a sell by the free base balance — spot cannot sell
          coin it does not hold; the order is shrunk to fit.

        Figures older than ``PLACE_MARGIN_MAX_AGE_S`` (or marked dirty by a
        fill) are refetched first. Exits need no new funding — they reduce —
        and pass through. Returns a possibly-shrunk amount, or None when
        nothing is placeable."""
        amount = t["amount"]
        if not LIVE_TRADING or t["purpose"] == "exit":
            return amount
        if time.time() < self._entry_pause_until:
            return None     # the venue just refused an entry for margin
        if self._last_msgs.pop("entry_pause", None):
            _log("entries resumed after the insufficient-margin pause")
        # The figure is the cached one: a REST read here sat between pricing
        # an entry and sending it (~1 s on Kraken Futures) and the order went
        # out stale. A stale figure is re-read on the slow tick instead
        # (_refresh_place_margin); between reads, placements debit it and
        # cancels credit it back, and a fill marks it for re-reading. If the
        # figure is still wrong, the venue rejects and entries pause.
        if self._margin_read_error is not None:
            self._log_once("preplace_margin", f"pre-place funding check failed: "
                                              f"{self._margin_read_error}")
            return None         # cannot verify head-room -> do not place
        self._last_msgs.pop("preplace_margin", None)
        if time.time() - self._venue_margin_t > PLACE_MARGIN_MAX_AGE_S or self._bal_dirty:
            self._margin_want = True
        if self.is_perp:
            need = self._entry_margin(amount, t["price"])
            avail = self.venue.available_margin
            if need is None or avail is None:
                return amount          # cannot judge: the venue is the judge
            if need > avail:
                # restated while it holds: the figures move with every tick,
                # so the wording rounds them to keep it quiet (a line per
                # pass flooded the log, 2026-11-02) while a material change
                # — and the fact that it is STILL blocked — still shows
                self._log_restate(
                    f"margin_{key}",
                    f"skip {key}: {amount:g} {UNIT_LABEL} needs {need:.2f} "
                    f"{self.venue.quote} margin ("
                    + ("notional x the market's initial margin"
                       if getattr(getattr(self.venue, "client", None),
                                  "broker_margin", False)
                       else "notional / leverage")
                    + (f" x {PLACE_MARGIN_SAFETY:g}"
                       if PLACE_MARGIN_SAFETY != 1 else "")
                    + f") but the account has {avail:.2f} available "
                    f"— skipped until it fits")
                return None
            self._log_cleared(f"margin_{key}",
                              f"{key}: margin fits again — entries resume")
            return amount
        capacity = self.venue.entry_capacity(t["side"], t["price"], SPOT_FUNDS_SAFETY)
        fit = amount if capacity is None else max(min(amount, capacity), 0.0)
        fit = self.venue.amount_to_precision(fit)
        if fit < max(self.amount_min, POS_EPS, float(MIN_ORDER_UNITS or 0.0) - POS_EPS):
            have = (f"free {self.venue.quote} {(self.venue.free_quote or 0.0):.2f}"
                    if t["side"] == "buy" else
                    f"free {self.venue.base} {(self.venue.free_base or 0.0):g}")
            self._log_once(f"margin_{key}",
                           f"skip {key}: wants {amount:g} {UNIT_LABEL} but {have} "
                           f"only covers {fit:g}")
            return None
        self._last_msgs.pop(f"margin_{key}", None)
        return fit

    # ── the pre-place check: can the hedge follow this order? ─────────────────
    def _preplace_block(self, t: dict) -> Optional[str]:
        """Why this order must not go out, else None. Every fill is hedged
        on MT5 the moment it lands, so the order is checked against the
        HEDGE before the venue sees it (atjte.engines.common.hedge_capacity):

        - every order: MT5 can take a hedge NOW — the terminal's health
          verdict, refreshed when older than PREPLACE_HEALTH_MAX_AGE_S (the
          slow tick reads it only every MT5_HEALTH_INTERVAL_S);
        - an entry: its size within the venue market's maximum order, and
          the MT5 position it would leave — with every entry already resting
          on the same side filled too — within the symbol's volume_limit,
          counted with the account's other magics. Exits reduce both legs
          and pass."""
        now = time.time()
        if not HEDGE_ENABLED:
            if (t["purpose"] == "entry" and LIVE_TRADING
                    and venue_amount_breach(t["amount"], self.venue.amount_max)):
                return (f"above {SYMBOL_VENUE}'s max order {self.venue.amount_max:g} "
                        f"{UNIT_LABEL}")
            return None                 # no hedge to follow the order
        if now - getattr(self, "_mt5_health_t", 0.0) > PREPLACE_HEALTH_MAX_AGE_S:
            self._check_mt5_health(now, force=True)
        if not getattr(self, "mt5_ok", True):
            why = "; ".join((getattr(self, "mt5_health", None) or {}).get("reasons") or [])
            return f"MT5 cannot hedge ({why or 'unhealthy'})"
        if t["purpose"] != "entry" or not LIVE_TRADING:
            return None
        if venue_amount_breach(t["amount"], self.venue.amount_max):
            return (f"above {SYMBOL_VENUE}'s max order {self.venue.amount_max:g} "
                    f"{UNIT_LABEL}")
        if self.volume_limit <= 0:
            return None
        if self._mt5_foreign_err is not None or self.mt5_foreign is None:
            return (f"cannot check {SYMBOL_MT5}'s volume limit: the MT5 positions "
                    f"read failed ({self._mt5_foreign_err or 'not read yet'})")
        if now - self._mt5_foreign_t > 3 * MT5_VOLUME_READ_S:
            return (f"cannot check {SYMBOL_MT5}'s volume limit: the MT5 positions "
                    f"read is {now - self._mt5_foreign_t:.0f}s old")
        resting = self._resting_entry_units(t["side"])
        breach = self._mt5_volume_breach(t["side"], resting + t["amount"])
        if breach is None:
            return None
        after, limit = breach
        return (f"its hedge would take {SYMBOL_MT5} to {after:g} lot, past the broker's "
                f"volume limit of {limit:g} lot per direction"
                + (f" ({resting:g} {UNIT_LABEL} of entries already resting on this side)"
                   if resting > POS_EPS else "")
                + " — an unhedgeable fill is never risked")

    def _resting_entry_units(self, side: str) -> float:
        """What the entries resting on ``side`` would still add if they filled."""
        return sum(max(r.amount - r.booked, 0.0) for r in self.orders.values()
                   if r.purpose == "entry" and r.side == side)

    def _mt5_volume_breach(self, side: str, units: float) -> Optional[tuple[float, float]]:
        """``(lots after, limit)`` when ``units`` more filled on ``side`` would
        take the hedge past the symbol's volume_limit, else None. The bot's
        hedge book is its parity target, -(venue exposure), in lots."""
        sign = 1.0 if side == "buy" else -1.0
        exposure = self._venue_exposure_units()
        own_now = -exposure / self.contract_size
        own_after = -(exposure + sign * units) / self.contract_size
        return mt5_limit_breach(self.volume_limit, own_now, own_after,
                                self.mt5_foreign, self.mt5_netting)

    def _retire_unhedgeable_entries(self) -> None:
        """After each read: the entries ALREADY resting on a side whose fills
        together would now pass the volume limit (another strategy took the
        room since they were placed) are cancelled; _place re-admits as many
        as fit, one at a time."""
        if not LIVE_TRADING or not HEDGE_ENABLED:
            return
        for side in ("buy", "sell"):
            resting = self._resting_entry_units(side)
            if resting <= POS_EPS:
                continue
            breach = self._mt5_volume_breach(side, resting)
            if breach is None:
                continue
            keys = [k for k, r in self.orders.items() if r.purpose == "entry" and r.side == side]
            _log(f"{side} entries ({resting:g} {UNIT_LABEL} resting) would take {SYMBOL_MT5} "
                 f"to {breach[0]:g} lot, past the broker's volume limit of {breach[1]:g} — "
                 f"cancelled: {', '.join(keys)}")
            for k in keys:
                self._settle(k, cancel_first=True, reason="volume limit", defer_read=True)

    def _refresh_mt5_foreign(self, now: float, force: bool = False) -> None:
        """Every MT5_VOLUME_READ_S, when the symbol has a volume limit: the
        lots the account's OTHER magics hold on SYMBOL_MT5, per direction —
        what this bot's hedge shares the broker's limit with. A failed read
        is kept as the reason entries wait (_preplace_block)."""
        if self.volume_limit <= 0 or (not force and now - self._mt5_foreign_t < MT5_VOLUME_READ_S):
            return
        try:
            book = Mt5Book()
            for p in self.mt5.get_positions(SYMBOL_MT5) or ():
                if _book_position(p):
                    continue
                if p.side is PositionSide.LONG:
                    book.foreign_long += float(p.size)
                else:
                    book.foreign_short += float(p.size)
        except Exception as e:                              # noqa: BLE001
            self._mt5_foreign_err = f"{type(e).__name__}: {e}"
            self._log_once("mt5_foreign", f"warning: MT5 positions read for the volume "
                                          f"limit failed: {self._mt5_foreign_err} — "
                                          f"entries wait")
            return
        self.mt5_foreign, self._mt5_foreign_t, self._mt5_foreign_err = book, now, None
        self._last_msgs.pop("mt5_foreign", None)
        self._retire_unhedgeable_entries()

    def _pause_entries(self, t: dict) -> None:
        """The venue refused an entry for insufficient margin: place no new
        entries for MARGIN_REJECT_PAUSE_S. Exits reduce and keep going."""
        if t["purpose"] != "entry" or MARGIN_REJECT_PAUSE_S <= 0:
            return
        self._entry_pause_until = time.time() + MARGIN_REJECT_PAUSE_S
        self._log_once("entry_pause",
                       f"entries paused {MARGIN_REJECT_PAUSE_S:g} s: "
                       f"{EXCHANGE_ID} reports insufficient margin")

    def _place(self, key: str, t: dict) -> None:
        if self._direction_blocked(key, t["side"]):
            return
        if (t["purpose"] == "entry" and LIVE_TRADING
                and self._vol_entry_blocked(key, t["amount"], t.get("price") or 0.0,
                                            resting=True)):
            return
        if t["purpose"] == "entry" and self._account_margin_blocked(
                key, t["amount"], t.get("price") or 0.0):
            return
        amount = self._placeable_amount(key, t)   # may be a REST margin read
        if amount is None:
            return
        t = self._fresh_target(key, {**t, "amount": amount})   # priced as of NOW
        if t is None:
            return
        if t["purpose"] == "exit":
            t = self._clamp_exit_to_venue(key, t)
            if t is None:
                return
        reduce_only = bool(REDUCE_ONLY_EXITS and t["purpose"] == "exit"
                           and self.venue.supports_reduce_only)
        lifted = self._lift_to_min_value(t)
        if lifted is not None:
            capped = ""
            if t["purpose"] == "exit":
                # An exit lifted past the position it closes must never open
                # the other side: what it leaves is itself under the minimum,
                # its exit is lifted back, and the position flips for ever
                # (2026-12-09, USDJPY on Hyperliquid: +0.01 -> 0.07 sell ->
                # -0.06 -> 0.07 buy -> +0.01 ..., none of it hedgeable). It
                # goes only reduce-only on a venue that fills such an order
                # up to the position and no further; anywhere else it waits.
                pos = self._position_units()
                closes = pos if t["side"] == "sell" else -pos
                if lifted > closes + POS_EPS:
                    if not (reduce_only and self.venue.reduce_only_clamps):
                        self._log_once(
                            f"minvalue_{key}",
                            f"skip {key}: {t['amount']:g} {UNIT_LABEL} @ {t['price']} is "
                            f"under the venue's minimum order value "
                            f"{self.venue.cost_min:g}, and sized up to {lifted:g} it would "
                            f"pass the {pos:+g} {UNIT_LABEL} position and open the other "
                            f"side" + ("" if reduce_only else " (no reduce-only)")
                            + " — not sent; the remainder waits for the next fill")
                        return
                    capped = (f", reduce-only: {EXCHANGE_ID} fills it up to the "
                              f"{pos:+g} {UNIT_LABEL} position and no further")
            self._log_once(f"minvalue_{key}",
                           f"{key} {t['amount']:g} {UNIT_LABEL} @ {t['price']} is under the "
                           f"venue's minimum order value {self.venue.cost_min:g} — sent as "
                           f"{lifted:g} {UNIT_LABEL}{capped}")
            t = {**t, "amount": lifted}
        why = self._preplace_block(t)
        if why is not None:
            self._log_once(f"preplace_{key}", f"skip {key} {t['amount']:g} {UNIT_LABEL}: {why}")
            return
        self._last_msgs.pop(f"preplace_{key}", None)
        ev = {"key": key, "side": t["side"], "purpose": t["purpose"], "amount": t["amount"],
              "price": t["price"], "level": t.get("level"),
              "post_only": not t.get("taker"), "reduce_only": reduce_only}
        t0 = time.perf_counter()
        try:
            o = self.venue.place_limit(t["side"], t["amount"], t["price"],
                                       post_only=not t.get("taker"),
                                       reduce_only=reduce_only)
        except Exception as e:
            msg = str(e).lower()
            self._order_event_once(f"place_{key}", "place", **ev, ms=self._ms_since(t0),
                                   result="paused" if "paused until" in msg else "failed",
                                   msg=str(e)[:300])
            if "paused until" in msg:
                # the gateway holds orders after a venue rejection (IBKR):
                # once per pause, not once per re-priced order
                self._log_once("orders_paused", f"place {key} refused: {e}")
                return
            if "insufficient" in msg or "margin" in msg or "balance" in msg:
                self._bal_dirty = True   # cached head-room is wrong — refetch
            self._log_once(f"place_{key}",
                           f"place {key} {t['amount']:g}@{t['price']} failed: {e}")
            if "insufficient" in msg:
                self._pause_entries(t)
            return
        place_ms = self._ms_since(t0)
        self._order_event_clear(f"place_{key}")
        if o.status is OrderStatus.REJECTED:
            why = ((o.raw or {}).get('info') or {}).get('sendStatus') or o.raw
            self._order_event_once(f"place_{key}", "place", **ev, ms=place_ms,
                                   result="rejected", msg=str(why)[:300])
            self._log_once(f"place_{key}",
                           f"place {key} {t['amount']:g}@{t['price']} rejected by the venue: "
                           f"{why}")
            if "insufficient" in str(why).lower():
                self._bal_dirty = True
                self._pause_entries(t)
            return
        self._order_event("place", **ev, ms=place_ms, order_id=str(o.order_id or ""),
                          result="ok" if not _no_order_id(o.order_id) else "no order id",
                          status=getattr(o.status, "value", str(o.status)),
                          filled=float(o.filled or 0.0))
        if _no_order_id(o.order_id):
            # the venue's answer names no order (Hyperliquid's ws post with
            # no status — reported with the request quota at its cap): nothing
            # to track. Were it placed after all, the order poll finds it
            # untracked and cancels it, and the reconciler's parity check
            # hedges anything it filled
            self._bal_dirty = True
            self._log_once(f"place_{key}",
                           f"WARNING: place {key} {t['amount']:g}@{t['price']}: the venue's "
                           f"answer names no order (status {o.status.value}) — not "
                           f"tracked; the order poll cancels it if it rests")
            return
        # keep the cached head-room honest until the next refetch
        if t["purpose"] == "entry":
            self.venue.note_entry_placed(
                t["amount"], t["price"],
                margin=self._entry_margin(t["amount"], t["price"]) if self.is_perp else None,
                side=t["side"])
            self.venue_available_margin = self.venue.available_margin
        rec = OrderRec(key=key, side=t["side"], purpose=t["purpose"],
                       level_index=t["level_index"], level=t["level"],
                       grid_level=t.get("grid_level"),
                       order_id=o.order_id, price=t["price"], amount=t["amount"],
                       placed_t=time.time(), taker=bool(t.get("taker")))
        if o.filled:
            rec.rest_cum = self.venue.to_units(o.filled)
        self.orders[key] = rec
        self.counters["quotes_placed"] += 1
        self._last_msgs.pop(f"place_{key}", None)
        _log(f"QUOTE {key} {t['amount']:g} {UNIT_LABEL} @ {t['price']} "
             f"(spread level {t['level']:+g}{self._offset_note(t)}"
             f"{', fresh tick (pass priced ' + str(t['planned_price']) + ')' if 'planned_price' in t else ''}"
             f"{', reduce-only' if reduce_only else ''}"
             f"{', TAKER-allowed' if rec.taker else ''})")
        if rec.rest_cum > POS_EPS:
            self._book(rec, source="place")
        self._persist_position()

    def _clamp_exit_to_venue(self, key: str, t: dict) -> Optional[dict]:
        """An exit, sized against the venue's latest position read: never
        bigger than what that read holds on the side it closes, and not sent
        at all when the read holds nothing there — the tracked figure is then
        the wrong side of the venue's.

        Only a read taken AFTER the last booked fill judges: an older one has
        not seen that fill (an entry that just filled is exited at once, and
        the read that shows it is still coming). Until then the exit goes as
        the strategy sized it.

        2026-11-09, XYZ-JP225: with the tracked position wrong, exits went
        out bigger than the position (Hyperliquid shrank them, which read as
        fills), and later, the tracked figure long while the account was
        short, a sell-long-exit every second, every one refused "Reduce only
        order would increase position", while the real short had no exit."""
        read = self._venue_read_units
        if (not LIVE_TRADING or read is None
                or self._venue_read_t <= self._last_fill_t):
            return t
        closes = read if t["side"] == "sell" else -read
        if closes <= POS_EPS:
            self._log_once(f"exit_contra_{key}:{read:+.6f}",
                           f"skip {key}: {EXCHANGE_ID} reads {read:+g} {UNIT_LABEL}, so a "
                           f"{t['side']} exit closes nothing there (this bot's fills say "
                           f"{self._position_units():+g}) — not sent until the figures agree")
            return None
        if t["amount"] <= closes + POS_EPS:
            return t
        amt = self.venue.amount_to_precision(closes)
        if amt <= POS_EPS or (self.amount_min and amt < self.amount_min - POS_EPS):
            self._log_once(f"exit_clamp_min_{key}:{read:+.6f}",
                           f"skip {key}: {EXCHANGE_ID} reads {read:+g} {UNIT_LABEL}, under "
                           f"the venue's minimum order — the {t['amount']:g} exit is not sent")
            return None
        self._log_once(f"exit_clamp_{key}:{read:+.6f}:{t['amount']:.6f}",
                       f"{key}: exit of {t['amount']:g} {UNIT_LABEL} sent as {amt:g} — "
                       f"{EXCHANGE_ID} reads {read:+g}, and an exit never exceeds the "
                       f"position it closes")
        return {**t, "amount": amt}

    def _lift_to_min_value(self, t: dict) -> Optional[float]:
        """The size an order under the venue's minimum order VALUE
        (``Venue.cost_min``, Hyperliquid's $10) is sent at instead of being
        refused: the smallest multiple of the size step worth at least the
        minimum at the order's price. None when the order is worth enough
        (or the venue publishes no minimum). An ENTRY's overshoot is accepted
        on purpose: a remainder the venue will never take otherwise leaves the
        exposure stuck, and every fill is hedged as usual. An EXIT is never
        lifted past the position it closes except reduce-only on a venue that
        caps it there (:meth:`_place`, ``Venue.reduce_only_clamps``)."""
        cost_min = getattr(self.venue, "cost_min", None)
        try:
            amount, price = float(t["amount"]), float(t["price"])
        except (KeyError, TypeError, ValueError):
            return None
        if not cost_min or price <= 0 or amount * price >= cost_min:
            return None
        step = float(getattr(self.venue, "amount_step", 0.0) or 0.0)
        need = cost_min / price
        if step > 0:
            need = math.ceil(need / step - 1e-9) * step
        need = round(max(need, float(getattr(self.venue, "amount_min", 0.0) or 0.0)), 8)
        return need if need > amount else None

    # ── websocket gate: no live feed, no quotes ──────────────────────────────
    def _ws_gate(self) -> Optional[str]:
        """Why the feed is unfit to quote on — None when it is fit. The
        strategy is real-time by design: a stale BBO, a silent public
        connection (the heartbeat feed pushes every 10 s, so silence is a
        dead connection, not a quiet market) or a private fill stream that
        is not confirmed up all mean SLEEP — quotes come down and nothing is
        priced off REST snapshots. The reason strings are stable while a
        condition lasts (they are logged once per change)."""
        if self.feed.get_ticker() is None:
            return ("no ws ticker yet"
                    + (f" ({self.feed.ticker_error})" if self.feed.ticker_error else ""))
        if not self.feed.public_ok:
            # the feed judges its own connection under THIS venue's rule
            # (heartbeat clock where there is one, connection state where
            # there is not) — see VenueFeed._conn_health
            return (f"{self.feed.public_reason}"
                    + (f" ({self.feed.ticker_error})" if self.feed.ticker_error else ""))
        if self.feed.ticker_age_s > VENUE_TICKER_STALE_S:
            # a pricing judgement, not a feed failure: the connection above
            # is alive, the ticker simply has not changed (change-triggered)
            return (f"ticker unchanged for >{VENUE_TICKER_STALE_S:g}s — not quoting against "
                    f"a stale price (feed is live; VENUE_TICKER_STALE_S)")
        if self.feed.private_enabled and not self.feed.private_ok and not _is_paper():
            # (a PAPER run fills nothing: its read-only lease has no fills)
            return f"private fill stream down — {self.feed.private_reason}"
        if PRICE_REFERENCE != "mt5":
            why = self._ref_gate()
            if why:
                return why
        if not _is_paper() and not self.venue.order_transport_ready:
            # (a PAPER run sends no order: its read-only lease has none)
            # The price feed being fine says nothing about whether an order
            # can reach the venue. On FIX this is the dangerous direction:
            # cancel-on-disconnect has already emptied the book, so quoting on
            # would leave the bot believing it rests two orders it does not,
            # and _desired_orders would not replace them.
            return (f"order transport ({self.venue.order_ops}) down — "
                    f"{self.venue.order_transport_reason or 'no reason given'}")
        return None

    # ── the HEDGE_RATIO guard (atjte.engines.common.ratio) ───────────────────
    #: while a leg has no price at startup (a market's daily break, a
    #: weekend), how often the check re-reads both, and how often it says so
    RATIO_WAIT_POLL_S = 5.0
    RATIO_WAIT_LOG_EVERY_S = 300.0

    def _ratio_prices(self, said: set) -> tuple:
        """(venue mid, MT5 mid) for the ratio check, either None when it
        cannot be read. The venue price is the ws ticker the feed delivered,
        else one REST ticker read (a read, not pricing). A failure is logged
        once per distinct message (*said*), not on every poll."""
        venue_px = mt5_px = None
        tk = self.feed.get_ticker()
        if tk is not None:
            venue_px = tk.mid
        else:
            try:
                t = self.venue.exchange.fetch_ticker(SYMBOL_VENUE)
                bid, ask = t.get("bid"), t.get("ask")
                venue_px = (bid + ask) / 2.0 if bid and ask else t.get("last")
            except Exception as e:                           # noqa: BLE001
                msg = (f"hedge ratio check: {SYMBOL_VENUE} REST ticker failed: "
                       f"{type(e).__name__}: {e}")
                if msg not in said:
                    said.add(msg)
                    _log(msg)
        try:
            mt5_px = self.mt5.get_ticker(SYMBOL_MT5).mid
        except Exception as e:                               # noqa: BLE001
            msg = f"hedge ratio check: {SYMBOL_MT5} tick failed: {type(e).__name__}: {e}"
            if msg not in said:
                said.add(msg)
                _log(msg)
        return venue_px, mt5_px

    def _startup_stop_reason(self) -> Optional[str]:
        """Why a startup wait must end now — the stop signal (consumed) or a
        lapsed panel lease — else None."""
        if STOP_FILE.exists():
            try:
                STOP_FILE.unlink()
            except OSError:
                pass
            return f"stop signal ({STOP_FILE.name})"
        lapsed = self._panel_lease_lapsed(time.time())
        if lapsed is not None:
            return f"no heartbeat from the control panel (ACP) for {lapsed:.0f}s"
        return None

    def _wait_for_ratio_prices(self, said: set) -> tuple:
        """Startup with a leg unpriced (e.g. CME's daily 17:00–18:00 ET
        break): wait for both prices instead of refusing to start. Nothing
        is quoted or hedged while waiting — the position and its hedge stay
        as they are — and the gateway lease is kept by the client's own
        thread. A stop signal or a lapsed panel lease ends the wait (the run
        then tears down as on any stop). Returns the first (venue, MT5) pair
        that yields a ratio."""
        t0 = last_log = time.time()
        venue_px, mt5_px = self._ratio_prices(said)
        _log(f"hedge ratio check: waiting for prices "
             f"({SYMBOL_VENUE}: {venue_px if venue_px else 'no price'}, "
             f"{SYMBOL_MT5}: {mt5_px if mt5_px else 'no price'}) — a market closed "
             f"for its break? Nothing is quoted or hedged until both are priced; "
             f"re-checking every {self.RATIO_WAIT_POLL_S:g}s")
        while _ratio.implied(venue_px, mt5_px) is None:
            if STOP_FILE.exists():
                _log(f"stop signal ({STOP_FILE.name}) while waiting for prices — "
                     f"shutting down cleanly")
                try:
                    STOP_FILE.unlink()
                except OSError:
                    pass
                raise _StartupStopped()
            now = time.time()
            lapsed = self._panel_lease_lapsed(now)
            if lapsed is not None:
                _log(f"no heartbeat from the control panel (ACP) for {lapsed:.0f}s "
                     f"while waiting for prices — shutting down cleanly")
                raise _StartupStopped()
            if now - last_log >= self.RATIO_WAIT_LOG_EVERY_S:
                last_log = now
                _log(f"hedge ratio check: still waiting for prices after "
                     f"{(now - t0) / 60:.0f} min "
                     f"({SYMBOL_VENUE}: {venue_px if venue_px else 'no price'}, "
                     f"{SYMBOL_MT5}: {mt5_px if mt5_px else 'no price'})")
            time.sleep(self.RATIO_WAIT_POLL_S)
            venue_px, mt5_px = self._ratio_prices(said)
        _log(f"hedge ratio check: both legs priced after {time.time() - t0:.0f}s")
        return venue_px, mt5_px

    def _verify_hedge_ratio(self) -> None:
        """Startup, before the first hedge: k must match venue mid ÷ MT5
        mid within ``HEDGE_RATIO_TOLERANCE``. A mismatch REFUSES TO START
        (RuntimeError), because every hedge would be sized at k. A leg with
        no price yet is not a mismatch: the check waits for it
        (:meth:`_wait_for_ratio_prices`) — unless k is acknowledged by the
        override, which starts at once as before."""
        if HEDGE_RATIO_TOLERANCE is None:
            _log(f"hedge ratio check: OFF (HEDGE_RATIO_TOLERANCE = None) — k "
                 f"{HEDGE_RATIO:g} is trusted as configured")
            return
        said: set = set()
        venue_px, mt5_px = self._ratio_prices(said)
        if HEDGE_RATIO_OVERRIDE is not None and not RATIO_OVERRIDDEN:
            _log(f"note: HEDGE_RATIO_OVERRIDE = {HEDGE_RATIO_OVERRIDE!r} acknowledged "
                 f"another k, not {HEDGE_RATIO:g} — it does not apply")
        if _ratio.implied(venue_px, mt5_px) is None and not RATIO_OVERRIDDEN:
            venue_px, mt5_px = self._wait_for_ratio_prices(said)
        implied = _ratio.implied(venue_px, mt5_px)
        if implied is None:
            err = (f"cannot verify HEDGE_RATIO {HEDGE_RATIO:g} against the prices "
                   f"({SYMBOL_VENUE}: {venue_px if venue_px else 'no price'}, "
                   f"{SYMBOL_MT5}: {mt5_px if mt5_px else 'no price'})")
        else:
            err = _ratio.mismatch(HEDGE_RATIO, implied, HEDGE_RATIO_TOLERANCE,
                                  prices=f"{SYMBOL_VENUE} {venue_px:,.6g} / "
                                         f"{SYMBOL_MT5} {mt5_px:,.6g}")
        if err and RATIO_OVERRIDDEN:
            # the operator ticked "start anyway" for exactly this k
            self.ratio_implied, self.ratio_mismatch = implied, err
            _log(f"WARNING — RATIO OVERRIDE: {err}. Starting ANYWAY because "
                 f"HEDGE_RATIO_OVERRIDE = {HEDGE_RATIO:g} acknowledges it: every hedge "
                 f"is sized at k {HEDGE_RATIO:g} and every quote priced off it. "
                 f"Stop the bot unless you are certain.")
            return
        if err:
            raise RuntimeError(
                f"{err} — refusing to start: every hedge would be sized at the "
                f"wrong ratio. Fix HEDGE_RATIO in {PROJECT_SETTINGS_FILE.name} (or "
                f"the panel's ⚙ dialog). Only if you are CERTAIN the ratio is right: "
                f"the panel's 'start anyway' box writes HEDGE_RATIO_OVERRIDE = "
                f"{HEDGE_RATIO:g}, which lets this k start")
        self.ratio_implied = implied
        _log(f"hedge ratio verified: {_ratio.describe(HEDGE_RATIO, implied)} "
             f"— within ±{HEDGE_RATIO_TOLERANCE * 100:g}%")

    def _check_ratio_live(self) -> None:
        """Every fast pass (cheap): the live prices against k. Sets
        ``ratio_reason`` — which blocks the quotes (:meth:`_quotes_blocked`)
        and has the slow tick retire them — while they disagree."""
        if HEDGE_RATIO_TOLERANCE is None:
            self.ratio_reason = None
            return
        implied = _ratio.implied(self.venue_ticker.mid, self.xau_mid)
        if implied is None:
            return                  # no reading: keep the last verdict
        self.ratio_implied = implied
        self.ratio_mismatch = _ratio.mismatch(HEDGE_RATIO, implied, HEDGE_RATIO_TOLERANCE)
        # an acknowledged k is not gated — the operator chose it; the
        # mismatch is still published (heartbeat → the panel's red chip)
        self.ratio_reason = None if RATIO_OVERRIDDEN else self.ratio_mismatch

    # ── 1 s spread samples (every strategy; persisted for the dashboard) ────
    def _load_samples(self) -> None:
        """Reload the persisted 1 s samples so a restart keeps the series
        (and the Bollinger strategy its band window) instead of starting
        empty. Samples older than ``SAMPLES_KEEP_S`` are dropped, and so is
        a file written at another ``HEDGE_RATIO`` (a file with no ratio was
        written at 1): its spreads are on another scale, and bands computed
        across the change would be meaningless. Best-effort: no file, no
        samples."""
        try:
            data = json.loads(SAMPLES_FILE.read_text(encoding="utf-8"))
            ratio = float(data.get("hedge_ratio") or 1.0)
            # a FITTED k moves a little every day: samples of the last fit
            # are on the same scale to within HEDGE_RATIO_FIT_MAX_CHANGE
            tol = (float(HEDGE_RATIO_FIT_MAX_CHANGE or 0.02) if HEDGE_RATIO_FIT_SYMBOL
                   else 1e-12)
            if abs(ratio - HEDGE_RATIO) > tol * max(ratio, HEDGE_RATIO):
                _log(f"1 s spread samples: {SAMPLES_FILE.name} was written at "
                     f"HEDGE_RATIO {ratio:g}, this run uses {HEDGE_RATIO:g} — "
                     f"not reloaded (the series restarts)")
                return
            rows = sorted((float(ts), float(v)) for ts, v in (data.get("samples") or ()))
            cutoff = self._samples_keep_cutoff(time.time(), (ts for ts, _ in reversed(rows)))
            kept = [(ts, v) for ts, v in rows if ts >= cutoff]
            # the bid / ask basis only under the same BASIS_MODE: another
            # mode prices them off other sides of the books
            basis = [(float(ts), float(b), float(a))
                     for ts, b, a in (data.get("basis") or ())
                     if float(ts) >= cutoff] \
                if data.get("basis_mode", BASIS_MODE) == BASIS_MODE else []
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return
        self.__dict__.setdefault("_basis_1s", deque(maxlen=self._samples.maxlen)).extend(basis)
        self._samples.extend(kept)
        if kept:
            self._sample_t = kept[-1][0]
            # the spike filter's reference starts from the series it extends
            spike = self.__dict__.get("_spike")         # (absent on a bot built for a test)
            if spike is not None:
                spike.seed(v for _, v in kept[-spike.ref.maxlen:])
            _log(f"1 s spread samples: {len(kept)} reloaded from {SAMPLES_FILE.name}")

    def _samples_keep_cutoff(self, now: float, stamps_newest_first) -> float:
        """The oldest 1 s sample still kept (loaded, persisted): wall-clock
        ``SAMPLES_KEEP_S``. A strategy that counts its window in traded time
        (the Bollinger's ``BB_BRIDGE_GAPS``) overrides it."""
        return now - self.SAMPLES_KEEP_S

    def _persist_samples(self) -> None:
        """Atomic dump of the fresh 1 s samples — the dashboard reads this
        file to draw the bot's exact spread series; the next start (any
        strategy in this folder) reloads it."""
        cutoff = self._samples_keep_cutoff(time.time(),
                                           (ts for ts, _ in reversed(self._samples)))
        # spread values keep LEVEL_DP decimals (2026-12-01; was 4: a pair near
        # 1, OKX USDC/EUR, came back from a restart quantised to 0.0001)
        out = [[round(ts, 2), _grid_lvl(v)]
               for ts, v in self._samples if ts >= cutoff]
        basis = [[round(ts, 2), _grid_lvl(b), _grid_lvl(a)]
                 for ts, b, a in self.__dict__.get("_basis_1s") or () if ts >= cutoff]
        try:
            # compact, not pretty-printed: three hours of samples is ~10k
            # rows, written every second -- 170 KB flat vs 430 KB indented
            _atomic_write(SAMPLES_FILE, {"updated_utc": _utcnow(),
                                         "interval_s": SAMPLE_INTERVAL_S,
                                         "hedge_ratio": HEDGE_RATIO,
                                         "basis_mode": BASIS_MODE,
                                         "samples": out,
                                         # [ts, bid basis, ask basis] (BASIS_MODE)
                                         "basis": basis}, indent=None)
            self._last_msgs.pop("samples_io", None)
        except OSError as e:
            self._log_once("samples_io",
                           f"WARNING: cannot write {SAMPLES_FILE.name}: {e}")

    def _record_mt5_tick(self, now: float, bid, ask, msc) -> None:
        """Keep the MT5 tick this bot just saw (MT5_TICKS_FILE), pruned to
        MT5_TICKS_KEEP_S, and write the file every MT5_TICKS_PERSIST_S. A
        write that fails is said once and never stops the pass."""
        q = self.__dict__.get("_mt5_ticks")
        if q is None:                     # a bot built for a test
            return
        try:
            q.append((round(now, 3), float(bid), float(ask),
                      int(msc) if msc else None))
        except (TypeError, ValueError):
            return
        cutoff = now - MT5_TICKS_KEEP_S
        while q and q[0][0] < cutoff:
            q.popleft()
        if now - self._mt5_ticks_persist_t < MT5_TICKS_PERSIST_S:
            return
        self._mt5_ticks_persist_t = now
        try:
            _atomic_write(MT5_TICKS_FILE, {"updated_utc": _utcnow(), "symbol": SYMBOL_MT5,
                                           "hedge_ratio": HEDGE_RATIO,
                                           "srv_offset_s": getattr(self, "_srv_offset_s", None),
                                           "ticks": [list(t) for t in q]}, indent=None)
            self._last_msgs.pop("mt5_ticks_io", None)
        except OSError as e:
            self._log_once("mt5_ticks_io", f"WARNING: cannot write {MT5_TICKS_FILE.name}: {e}")

    def _sample_spread(self, now: float) -> None:
        """One 1 s sample of the live spread + the periodic persist. Called
        from the fast pass right after the spread is computed (session open,
        websocket fit), so a stale spread is never re-sampled."""
        if now - self._sample_t >= SAMPLE_INTERVAL_S:
            self._sample_t = now
            if self.__dict__.get("sample_reject") is not None:
                pass                    # left out (SPREAD_SAMPLE_* / SPREAD_SPIKE_*)
            else:
                self._samples.append((now, self.spread_now))
                if "_spike" in self.__dict__:
                    self._spike.keep(self.spread_now)
            b = getattr(self, "_basis_now", None)
            if b is not None and now - b[0] <= BASIS_SAMPLE_FRESH_S                     and self.__dict__.get("sample_reject") is None:
                self.__dict__.setdefault("_basis_1s", deque(
                    maxlen=self._samples.maxlen)).append((now, b[1], b[2]))
        if now - self._samples_persist_t >= SAMPLES_PERSIST_S:
            self._samples_persist_t = now
            self._persist_samples()

    def _legs_fresh(self, now: float) -> tuple[bool, bool]:
        """``(venue, mt5)``: each leg ticked within SPREAD_SAMPLE_LEG_FRESH_S
        (always True with it off). A judgement about RECORDING the spread
        only — quoting has its own staleness gates."""
        if not SPREAD_SAMPLE_LEG_FRESH_S:
            return True, True
        feed = getattr(self, "feed", None)
        age = getattr(feed, "ticker_age_s", float("inf")) if feed is not None else float("inf")
        mt5_t = self.__dict__.get("_mt5_change_t")
        return (age <= SPREAD_SAMPLE_LEG_FRESH_S,
                mt5_t is not None and now - mt5_t <= SPREAD_SAMPLE_LEG_FRESH_S)

    def _spread_sample_verdict(self, now: float) -> Optional[str]:
        """Why the live spread is NOT recorded now (None = it is): a leg not
        ticking (a close freezes one leg first), just after the reopen, or a
        spike off the median of the last kept samples."""
        if not SPREAD_FILTER_ON or self.spread_now is None:
            return None
        venue_ok, mt5_ok = self._legs_fresh(now)
        if not (venue_ok and mt5_ok):
            return "stale leg (" + ", ".join(
                n for n, ok in ((SYMBOL_VENUE, venue_ok), (SYMBOL_MT5, mt5_ok)) if not ok) + ")"
        reopen = self.__dict__.get("_session_reopen_t")
        if SPREAD_SAMPLE_REOPEN_S and reopen is not None                 and now - reopen < SPREAD_SAMPLE_REOPEN_S:
            return "session reopen"
        if self._spike.check(now, float(self.spread_now)):
            return f"spike (more than {SPREAD_SPIKE_MAX:g} from the median {self._spike.median():+.3f})"
        return None

    def _judge_sample(self, now: float) -> None:
        """Set :attr:`sample_reject` for this pass and log each run of
        left-out samples once, with its count when it ends."""
        if "_spike" not in self.__dict__:          # a bot built for a test
            return
        why = self._spread_sample_verdict(now)
        run = self._reject_run
        if why is not None:
            if run is None or run[0].split(" (")[0] != why.split(" (")[0]:
                if run is not None:
                    self._end_reject_run(now)
                self._reject_run = [why, now, 0]
                _log(f"spread filter: not recording the spread — {why}: "
                     f"spread {float(self.spread_now):+.3f}")
            if now - self._sample_t >= SAMPLE_INTERVAL_S:
                self._reject_run[2] += 1
                self.samples_dropped += 1
        elif run is not None:
            self._end_reject_run(now)
        self.sample_reject = why

    def _end_reject_run(self, now: float) -> None:
        why, t0, n = self._reject_run
        self._reject_run = None
        _log(f"spread filter: recording again after {now - t0:.0f}s — "
             f"{n} sample(s) left out ({why.split(' (')[0]})")

    def _note_live_tick(self, now: float, prev: tuple, sig: tuple,
                        advanced: bool) -> None:
        """The MT5 quote ticked (never the first read after a start). The
        first live tick of a run says so in the log, and is a REOPEN — the
        reopen blackout applies — when it came more than MT5_STALE_S of the
        server's own clock after the tick the bot started on: the quote was
        frozen across the start (a restart just before the Sunday open).
        Two stamps of one clock, so the server's UTC offset is not needed."""
        if self.__dict__.get("_mt5_change_t") is None:
            gap = (float(sig[2]) - float(prev[2])) / 1000.0 if advanced else 0.0
            if gap > MT5_STALE_S:
                self._session_was_open = False
            first_t = self.__dict__.get("_mt5_first_t")
            _log(f"{SYMBOL_MT5} is ticking"
                 + (f" ({now - first_t:.1f}s after the start)" if first_t else "")
                 + (f" — its quote had been frozen for {gap / 60:.0f} min"
                    if gap > MT5_STALE_S else ""))
        self._mt5_change_t = now
        self._mt5_tick_t = now          # a real tick, not the first read

    # ── fast pass (event-driven, see _loop_once): chase the MT5 tick ────────
    def fast_pass(self, now: float, xau=None) -> None:
        """Re-price the resting quotes against the MT5 tick (``xau`` when the
        loop already polled it, else re-read over local IPC). Runs on every
        event — a fill, a perp BBO push, an MT5 tick — coalesced to one pass
        per QUOTE_THROTTLE_S and at least once per QUOTE_REFRESH_INTERVAL_S,
        so quotes follow every MT5 tick, paced by REQUOTE_MIN_MOVE and
        the ops token bucket on the venue side."""
        self._drain_amends()          # AMEND_NONBLOCKING replies first
        if xau is None:
            xau = self.mt5.get_ticker(SYMBOL_MT5)
        sig = (xau.bid, xau.ask, (xau.raw or {}).get("time_msc"))
        if sig != self._mt5_sig:
            self._record_mt5_tick(now, xau.bid, xau.ask, sig[2])
            prev, self._mt5_sig = self._mt5_sig, sig
            advanced = bool(sig[2] and prev and prev[2]
                            and float(sig[2]) > float(prev[2]))
            if prev is None:
                # the FIRST read after a start: the terminal's last tick, of
                # any age. The baseline only — never a live quote. It is
                # kept as the last known price (the report's mark, as on a
                # bot that ran through the close); nothing is priced off it,
                # the pass ends at the session gate below.
                self._mt5_first_t = now
                if self.__dict__.get("xau_bid") is None and xau.bid and xau.ask:
                    self.xau_mid = xau.mid
                    self.xau_bid, self.xau_ask = xau.bid, xau.ask
            elif self.__dict__.get("_mt5_change_t") is not None or advanced \
                    or not (sig[2] or prev[2]):
                # a real tick. The FIRST one after a start must ADVANCE over
                # the one before it where the hedge connector stamps its
                # ticks (a terminal that is still loading can hand out an
                # empty tick and then its old one: a change, not a tick);
                # a connector without tick times opens on the first change.
                self._note_live_tick(now, prev, sig, advanced)
            if advanced:
                # a LIVE tick (it ADVANCED: the first one seen is the
                # gateway's last, of any age): server clock vs wall clock,
                # trusted only near a half hour — a lagging tick would snap
                # UTC+3 to +2.5 and mis-key the history by 30 min
                off = self._live_srv_offset(float(sig[2]) / 1000.0, now)
                if off is not None:
                    self._srv_offset_s = off
        was = self._session_was_open
        was_open = self.__dict__.get("session_open", False)
        t = self.__dict__.get("_mt5_change_t")
        first_t = self.__dict__.get("_mt5_first_t")
        self.session_open = t is not None and (now - t) <= MT5_STALE_S
        if self.session_open and not was_open:
            # the slow tick stopped at its session gate while this was
            # closed: run it in THIS loop turn, so the blackout windows and
            # every gate it refreshes are current behind the first quote
            self._tick_t = 0.0
        if self.session_open and was is False:
            # the quote just started moving again (session open, halt over):
            # hold quotes for REOPEN_BLACKOUT_S — the first prints of a
            # reopen are the widest of the day
            self._session_reopen_t = now
            if _EOD is not None:
                try:
                    _atomic_write(EOD_FILE, {"reopen_t": now, "updated_utc": _utcnow()})
                except OSError:
                    pass
            if REOPEN_BLACKOUT_S:
                _log(f"{SYMBOL_MT5} is quoting again — reopen blackout: no quotes "
                     f"for {REOPEN_BLACKOUT_S / 60:g} min "
                     f"(SESSION_REOPEN_BLACKOUT_MIN)")
        if t is not None or first_t is None or now - first_t > MT5_STALE_S:
            # (a bot still waiting for its first live tick is not "closed"
            # yet: ``None`` stands, so a start in an open market is not
            # taken for a reopen. Once the wait itself is MT5_STALE_S long
            # the market IS closed, and the next tick is the reopen.)
            self._session_was_open = self.session_open
        if self._pending_marks:
            self._flush_fill_marks(now, xau.bid, xau.ask)
        if not self.session_open:
            return          # the slow tick retires quotes and logs it
        self.xau_mid = xau.mid
        self.xau_bid, self.xau_ask = xau.bid, xau.ask
        if PRICE_REFERENCE != "mt5":
            self._update_ref(now)

        # perp top-of-book from the ws cache — the ONLY source quotes are
        # priced off. With the feed unfit (_ws_gate) the pass ends here; the
        # slow tick retires the quotes and logs why.
        tk = self.feed.get_ticker()
        if tk is not None and self.feed.ticker_age_s <= VENUE_TICKER_STALE_S:
            self.venue_ticker, self.venue_source = tk, "ws"
            ex = self.feed.get_extra()
            if ex:
                self.mark_px, self.index_px = ex.get("mark"), ex.get("index")
                self.oracle_px = ex.get("oracle")
                self._sample_oracle(now)
                self.funding_rate = ex.get("funding_rate")
                self.funding_rate_pred = ex.get("funding_rate_prediction")
                self.next_funding_ms = ex.get("next_funding_time_ms")
            self._retry_dyn_cap(now)
        if self.venue_ticker is None or self._ws_gate() is not None:
            return
        self.spread_now = self.venue_ticker.mid - self.ref_mid
        self._check_ratio_live()
        self._judge_sample(now)     # recorded or left out (the sample filter)
        self._sample_spread(now)    # the 1 s series (dashboard / bands)
        self._sample_basis(now)     # always: the heartbeat shows the averages
        if self.hedge_ok and not self._quotes_blocked(now):
            self._sync_quotes()

    def _sample_basis(self, now: float) -> None:
        """Feed the BASIS_WINDOW_S rolling side-aware basis averages (one
        sample per fast pass, time-evicted): bid basis = crypto bid − MT5 bid
        (what a buy is judged against), ask basis = crypto ask − MT5 ask.
        Sampled whether or not BASIS_TRIGGER is on. The averages are
        published only once the window has (nearly) full coverage — a lone
        post-reopen tick must not fire an entry — and go back to None
        whenever sampling stops, which fails safe for the gate."""
        k = self.venue_ticker
        self._basis_loop_t = now
        self._push_basis(now, *_basis_pair(k.bid, k.ask, self.ref_bid, self.ref_ask))

    def _push_basis(self, now: float, bid_basis: float, ask_basis: float) -> None:
        """Append one basis sample and republish the averages (the loop's
        :meth:`_sample_basis` and the filler's :meth:`_basis_fill_once`)."""
        with self._basis_lock:
            self._push_basis_locked(now, bid_basis, ask_basis)
        # the latest pair, for the 1 s chart series (:meth:`_sample_spread`)
        self._basis_now = (now, float(bid_basis), float(ask_basis))

    def _push_basis_locked(self, now: float, bid_basis: float, ask_basis: float) -> None:
        q = self._basis_samples
        if q and now < q[-1][0]:
            # a pass's `now` is taken at its start: a filler sample may have
            # landed since — the window stays time-ordered
            now = q[-1][0]
        q.append((now, bid_basis, ask_basis))
        # Keep ONE anchor sample at/before the window's start: without it a
        # stall of just over a second anywhere in the loop — a Hyperliquid
        # websocket order op blocks it ~1 s — reaches the window's old edge
        # five seconds later and reads as missing coverage. Measured
        # 2026-09-25: 23 samples in the window and the average flickering to
        # None every 2-3 s, each flicker pulling the live quote, each pull
        # another ~1 s stall — a self-feeding place/cancel loop. The anchor
        # may be at most half a window older than the window; a longer gap
        # still reads as no coverage, and a cleared deque (sleep, reopen)
        # still needs a full window of fresh samples.
        if len(q) >= 2 and q[-1][0] - q[-2][0] > BASIS_WINDOW_S / 2.0:
            # sampling stopped for longer than half a window: what is left is
            # mostly the market before the gap — warm up again from here
            while len(q) > 1:
                q.popleft()
        cutoff = now - BASIS_WINDOW_S
        while q and (q[0][0] < cutoff - BASIS_WINDOW_S / 2.0
                     or (len(q) >= 2 and q[1][0] <= cutoff)):
            q.popleft()
        if q[-1][0] - q[0][0] >= BASIS_WINDOW_S - 1.0:
            self.basis_avg_bid = sum(s[1] for s in q) / len(q)
            self.basis_avg_ask = sum(s[2] for s in q) / len(q)
            # the anchor counts: it is the basis that held at the window's start
            self.basis_max_bid = max(s[1] for s in q)
            self.basis_min_ask = min(s[2] for s in q)
        else:
            self.basis_avg_bid = self.basis_avg_ask = None
            self.basis_max_bid = self.basis_min_ask = None
        self._push_mid_locked(now, (bid_basis + ask_basis) / 2.0)

    def _push_mid_locked(self, now: float, mid: float) -> None:
        """The BASIS_MID_WINDOW_S mid-mid basis average. Under every
        BASIS_MODE the mean of a sample's buy and sell basis IS the mid-mid
        basis (venue mid - k x hedge mid). Published only once the window
        has (nearly) full coverage; a sampling gap over BASIS_MID_GAP_S
        starts it again."""
        q = self.__dict__.get("_mid_samples")
        if q is None:
            self._clear_mid_locked()
            q = self._mid_samples
        if q and now - q[-1][0] > BASIS_MID_GAP_S:
            q.clear()
            self._mid_sum = 0.0
        q.append((now, mid))
        self._mid_sum += mid
        cutoff = now - float(BASIS_MID_WINDOW_S)
        while len(q) >= 2 and q[1][0] <= cutoff:
            self._mid_sum -= q.popleft()[1]
        if q[-1][0] - q[0][0] < float(BASIS_MID_WINDOW_S) - 1.0:
            self.basis_mid_avg = None
            return
        if len(q) % 512 == 0:
            self._mid_sum = sum(v for _, v in q)    # no float drift on a long run
        self.basis_mid_avg = self._mid_sum / len(q)

    def _clear_mid_locked(self) -> None:
        self._mid_samples = deque()
        self._mid_sum = 0.0
        self.basis_mid_avg = None

    # ── the basis filler: the window keeps being fed while the loop blocks ──
    # The anchor above absorbs a ~1 s stall; a slower venue does not stop at
    # that. Measured 2026-09-28 on a Hyperliquid HIP-3 sub-account: the
    # pre-place margin read took ~1.7 s, the order op on top ~3 s in all —
    # past half the 5 s window, so every placement blanked the average, the
    # gate pulled the order it had just placed, and the place/cancel loop
    # came back (28 placed, 28 cancelled). The stall is the LOOP's, not the
    # market's: both prices keep arriving (the feed's ticker cache, the MT5
    # gateway's pushed tick), so while the loop is silent this thread samples
    # them itself. It only CONTINUES a window the loop started, and never
    # while the loop's last verdict was "ws down" or "session closed".
    BASIS_FILL_AFTER_S = 0.5     # loop silent this long -> the filler samples
    BASIS_FILL_EVERY_S = 0.25

    def _basis_fill_once(self, now: float) -> bool:
        """One filler sample when the loop has not sampled for
        BASIS_FILL_AFTER_S and both prices are live. Returns True when it
        sampled. Reads only caches: never a venue or terminal round trip."""
        if now - self._basis_loop_t < self.BASIS_FILL_AFTER_S:
            return False
        if not self._basis_samples or not getattr(self, "ws_ok", False) \
                or not self.session_open:
            return False
        tk = self.feed.get_ticker()
        if tk is None or self.feed.ticker_age_s > VENUE_TICKER_STALE_S:
            return False
        if not getattr(self.mt5, "via_gateway", False):
            return False        # a direct terminal client would be IPC off-thread
        try:
            x = self.mt5.get_ticker(SYMBOL_MT5)
        except Exception:                                   # noqa: BLE001
            return False
        if x is None or x.bid is None or x.ask is None:
            return False
        sig = (x.bid, x.ask, (x.raw or {}).get("time_msc"))
        t = self.__dict__.get("_mt5_change_t")
        if t is None or (sig == self._mt5_sig and now - t > MT5_STALE_S):
            return False        # no live tick yet, or it went quiet: the loop's rule
        with self._basis_lock:
            if not self._basis_samples:
                return False    # the loop cleared the window meanwhile
            q = self._ref_quote(x.bid, x.ask)
            if q is None:
                return False
            self._push_basis_locked(now, *_basis_pair(tk.bid, tk.ask, HEDGE_RATIO * q[0],
                                                      HEDGE_RATIO * q[1]))
        return True

    def _basis_filler(self) -> None:
        while not self._basis_filler_stop.wait(self.BASIS_FILL_EVERY_S):
            try:
                self._basis_fill_once(time.time())
            except Exception:                               # noqa: BLE001
                pass            # a filler bug never touches the loop

    def _order_interval_gate(self, desired: list[DesiredOrder],
                             now: Optional[float] = None) -> list[DesiredOrder]:
        """MIN_ORDER_INTERVAL_S: for that long after ANY fill, no order is
        quoted - entries AND exits (a resting one is cancelled by the sync,
        none is placed). The margin de-risk exit is exempt: it exists to get
        out, and waiting is the one thing it must not do."""
        if not MIN_ORDER_INTERVAL_S or not self._last_fill_t:
            return desired
        now = time.time() if now is None else now
        left = self._last_fill_t + float(MIN_ORDER_INTERVAL_S) - now
        if left <= 0:
            self._last_msgs.pop("order_interval", None)
            return desired
        held = [d for d in desired if d.key != RISK_FLAT_KEY]
        if held:
            self._log_once("order_interval", f"orders paused {float(MIN_ORDER_INTERVAL_S):g} s "
                                             f"after a fill (MIN_ORDER_INTERVAL_S), exits "
                                             f"included")
        return [d for d in desired if d.key == RISK_FLAT_KEY]

    def grid_step(self) -> Optional[float]:
        """The grid interval in spread points, for a strategy that has one
        (the grid types override it); None here."""
        return None

    def basis_release(self) -> float:
        """How far back inside its level the basis average must retreat
        before an armed quote is pulled: ``BASIS_RELEASE_STEP_RATIO`` x the
        grid step when that is set, else ``BASIS_RELEASE``."""
        if BASIS_RELEASE_STEP_RATIO is None:
            return BASIS_RELEASE
        return float(BASIS_RELEASE_STEP_RATIO) * float(self.grid_step())

    def _quote_age_gate(self, desired: list[DesiredOrder], now: float) -> list[DesiredOrder]:
        """MAX_QUOTE_AGE_S: an order resting longer than the limit (from
        its placement) is held off the book - so cancelled - and disarmed;
        it is wanted again only after BASIS_WINDOW_S, when the basis
        window holds nothing from before the cancel, and the basis trigger
        then arms it afresh (no release hysteresis: it was disarmed)."""
        if MAX_QUOTE_AGE_S is None:
            return desired
        held = self.__dict__.setdefault("_quote_expired", {})
        for key, rec in list(self.orders.items()):
            if (key not in held and rec.placed_t
                    and now - rec.placed_t >= float(MAX_QUOTE_AGE_S)):
                held[key] = now
                self._basis_armed.pop(key, None)
                _log(f"quote {key} rested {now - rec.placed_t:.1f} s (MAX_QUOTE_AGE_S "
                     f"{float(MAX_QUOTE_AGE_S):g}) - cancelled; back only once a fresh "
                     f"{BASIS_WINDOW_S:g} s basis window is through its level")
        for key in [k for k, t in held.items() if now - t >= BASIS_WINDOW_S]:
            del held[key]
        return [d for d in desired if d.key not in held]

    def _basis_gate(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """BASIS_TRIGGER submission filter: keep an order only while the
        rolling basis average is at/through its spread level — buys while
        avg(perp_bid − k·xau_bid) <= level, sells while avg(perp_ask − k·xau_ask)
        >= level. An order that armed stays live until the average retreats
        :meth:`basis_release` back inside (hysteresis). No average (warm-up,
        stale feed) drops everything — fail safe.

        BASIS_TRIGGER_MODE 'min/max' arms on the whole window instead of its
        average — a buy only while the HIGHEST bid basis is at/below the
        level, a sell only while the LOWEST ask basis is at/above it — and
        releases on the average exactly as 'avg' does."""
        if not BASIS_TRIGGER:
            return desired
        if BASIS_TRIGGER_MODE == "mid+live":
            return self._basis_gate_mid_live(desired)
        minmax = BASIS_TRIGGER_MODE == "min/max"
        release = self.basis_release()
        out: list[DesiredOrder] = []
        now = time.time()
        for d in desired:
            if self._basis_held(d.key, now):
                continue
            buy = d.side == "buy"
            avg = self.basis_avg_bid if buy else self.basis_avg_ask
            armed = self._basis_armed.get(d.key, False)
            # what this pass is judged on: arming in 'min/max' mode reads the
            # window's worst sample for the order, holding reads the average
            arm_on, what = avg, "avg"
            if minmax and not armed:
                arm_on = self.basis_max_bid if buy else self.basis_min_ask
                what = "max" if buy else "min"
            if avg is None or arm_on is None:
                live = False
            elif buy:
                live = arm_on <= d.level + (release if armed else 0.0)
            else:
                live = arm_on >= d.level - (release if armed else 0.0)
            if live != armed:
                _log(f"basis trigger {'ARMED' if live else 'released'} "
                     f"{d.key}: {what}_{'bid' if buy else 'ask'} "
                     f"{arm_on:+.3f} vs level {d.level:+.3f}"
                     if avg is not None and arm_on is not None else
                     f"basis trigger released {d.key}: no fresh basis average")
            self._basis_armed[d.key] = live
            if live and BASIS_TRIGGER_LIVE:
                # up only when the live basis is THROUGH the level; once up,
                # held until it is back inside by more than the release
                live_up = self.__dict__.setdefault("_live_up", {})
                ok = self._live_basis_through(d, release if live_up.get(d.key) else 0.0)
                live_up[d.key] = ok
                tag = f"live:{d.key}"
                if not ok:
                    if tag not in self._last_msgs:
                        self._last_msgs[tag] = True
                        _log(f"basis trigger {d.key}: armed on the average, held - the live "
                             f"{'bid' if buy else 'ask'} basis is not through {d.level:+.3f} "
                             f"(BASIS_TRIGGER_LIVE)")
                    continue
                if self._last_msgs.pop(tag, None):
                    _log(f"basis trigger {d.key}: live basis through its level - quoting")
            if live:
                out.append(d)
        wanted = {d.key for d in desired}
        for key in [k for k in self._basis_armed if k not in wanted]:
            del self._basis_armed[key]
        live_up = self.__dict__.get("_live_up") or {}
        for key in [k for k in live_up if not self._basis_armed.get(k)]:
            del live_up[key]                 # disarmed: the live check starts afresh
        return out

    def _basis_held(self, key: str, now: float) -> bool:
        """True while a level that FIRED a market pair is still held (see
        :meth:`_sync_quotes`): it is not judged at all - so not armed - until
        MIN_ORDER_INTERVAL_S after the fire has passed. Then the hold ends
        and the level arms only on the STRICT test of the window as it is
        (no release slack): with EXECUTION_MODE 'market' the same active
        BASIS_WINDOW_S window keeps judging it - 'min/max' needs the WHOLE
        window, its newest samples included, through the level, so a clip
        never fires on prices that have crossed back - and a rung fills one
        clip per pause while the spread stays through (2026-11-18: waiting
        for a fully refreshed window put ~5-6 s between 1 oz clips with a
        2 s pause). The double fire of 2026-11-17 17:26 was the release
        slack (re-armed at once, fired at -13.21 against -13.2161), which
        the strict test removes. Any other mode also waits until the trigger
        reads only samples taken after the fire: the whole window ('avg',
        'min/max': its oldest sample, the anchor included, is newer than
        the fire) or the latest sample ('mid+live')."""
        holds = self.__dict__.get("_basis_hold")
        if not holds or key not in holds:
            return False
        fired = holds[key]
        ready = fired + float(MIN_ORDER_INTERVAL_S or 0.0)
        if now < ready:
            self._basis_armed.pop(key, None)
            return True
        if MARKET_PAIR:
            del holds[key]
            self._basis_armed.pop(key, None)   # armed only on the strict test
            return False
        import contextlib
        with getattr(self, "_basis_lock", None) or contextlib.nullcontext():
            q = getattr(self, "_basis_samples", None) or ()
            if BASIS_TRIGGER_MODE == "mid+live":
                fresh = bool(q) and q[-1][0] >= ready
            else:
                fresh = bool(q) and q[0][0] > fired and self.basis_avg_bid is not None
        if not fresh:
            self._basis_armed.pop(key, None)
            return True
        del holds[key]
        self._basis_armed.pop(key, None)       # armed only on the strict test
        return False

    def _basis_gate_mid_live(self, desired: list[DesiredOrder]) -> list[DesiredOrder]:
        """BASIS_TRIGGER_MODE 'mid+live': an order is live only while the
        BASIS_MID_WINDOW_S mid-mid basis average AND the latest sample's side
        basis (a buy's buy basis, a sell's sell basis) are both at/through
        its level; once armed, both may sit up to :meth:`basis_release` back
        inside. No mid average, or no live short window (sampling stopped:
        the latest sample is not current), drops everything - fail safe."""
        release = self.basis_release()
        with self._basis_lock:
            mid = self.basis_mid_avg
            last = self._basis_samples[-1] if self._basis_samples else None
            fresh = last is not None and self.basis_avg_bid is not None
        out: list[DesiredOrder] = []
        now = time.time()
        for d in desired:
            if self._basis_held(d.key, now):
                continue
            buy = d.side == "buy"
            armed = self._basis_armed.get(d.key, False)
            cur = (last[1] if buy else last[2]) if fresh else None
            slack = release if armed else 0.0
            if mid is None or cur is None:
                live = False
            elif buy:
                live = mid <= d.level + slack and cur <= d.level + slack
            else:
                live = mid >= d.level - slack and cur >= d.level - slack
            if live != armed:
                _log(f"basis trigger {'ARMED' if live else 'released'} {d.key}: "
                     f"mid {float(BASIS_MID_WINDOW_S):g} s avg {mid:+.3f}, "
                     f"{'buy' if buy else 'sell'} basis {cur:+.3f} vs level {d.level:+.3f}"
                     if mid is not None and cur is not None else
                     f"basis trigger released {d.key}: no fresh mid average / live basis")
            self._basis_armed[d.key] = live
            if live:
                out.append(d)
        wanted = {d.key for d in desired}
        for key in [k for k in self._basis_armed if k not in wanted]:
            del self._basis_armed[key]
        return out

    def _phase(self, label: str, fn, *args) -> None:
        """Run ONE tick phase in isolation. A failing venue read (a rate-limit
        trip, a timeout) must cost only its own phase — never skip the
        reconcile / margin / hedge / position resync that repair stale state.
        The error is recorded (``phase_errors`` for the heartbeat,
        ``last_error``) and logged once per ``(phase, message)``; a clean run
        clears the label."""
        try:
            fn(*args)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            self.phase_errors[label] = msg
            self.last_error = f"{label}: {msg}"
            self._log_once(f"phase_{label}",
                           f"WARNING: tick phase '{label}' failed: {msg} — "
                           f"continuing with the rest of the tick")
        else:
            if label in self.phase_errors:
                del self.phase_errors[label]
                self._last_msgs.pop(f"phase_{label}", None)

    def _resync_tracked_at_start(self) -> None:
        """At startup, take the venue's position as the tracked ``pos_units``
        whenever they differ by half a size step or more — below the
        reconcile tolerance (half an MT5 min lot) too. Nothing of this bot
        rests yet (strays and the last run's orders are cancelled), so the
        read is the whole truth, and the difference is trading done while
        the bot was down. 2026-12-09, USDJPY: a +0.01 dust position closed
        by hand stayed +0.01 "tracked" across the restart, both venues flat,
        because 0.01 is far under half an IC min lot."""
        venue = self.venue_pos_units
        if venue is None or not LIVE_TRADING or _is_paper() or self.orders:
            return
        step = float(getattr(self.venue, "amount_step", 0.0) or 0.0)
        gap = self.pos_units - float(venue)
        if abs(gap) < max(0.5 * step, POS_EPS):
            return
        _log(f"startup: tracked pos_units {self.pos_units:+.4f} -> {float(venue):+.4f} units, "
             f"the venue's position (traded while the bot was down: {-gap:+.4f})")
        self.pos_units = round(float(venue), 8)
        self.pos_divergence_units = 0.0
        self._persist_position()

    def _reconcile_position(self, now: float, force: bool = False) -> None:
        """Keep the tracked ``pos_units`` honest against the venue's perp
        position. Target = the venue position (read by the last refresh /
        hedge). On a breach — divergence >= ``POSITION_RECONCILE_TOLERANCE_UNITS``
        — log it loudly, flag ``position_diverged`` (the heartbeat carries it,
        and :meth:`_desired_orders` stops quoting NEW entries while it
        stands), resync ``pos_units`` to the venue, and re-check sooner; entries
        resume once a check is clean. Needs a venue read — with none yet it
        simply waits for the next tick. Hedging is untouched: parity is
        defined on real exposure, never on ``pos_units``."""
        venue = self.venue_pos_units
        if venue is None:               # no venue truth yet — retry next tick
            return
        if not force and now < self._pos_reconcile_at:
            return
        target = float(venue)
        divergence = self.pos_units - target
        diverged = abs(divergence) >= POSITION_RECONCILE_TOLERANCE_UNITS
        self.pos_target_units = round(target, 6)
        self.pos_divergence_units = round(divergence, 6)
        if diverged:
            self.position_diverged = True
            self._log_once(
                "pos_diverge",
                f"WARNING: tracked pos_units {self.pos_units:+.4f} units diverged from the venue "
                f"perp position {target:+.4f} (drift {divergence:+.4f} units) — gating "
                f"entries and resyncing pos_units to the venue")
            corrected = round(target, 8)
            if abs(corrected - self.pos_units) > POS_EPS:
                self.pos_units = corrected
                self._persist_position()
            self.counters["pos_resyncs"] += 1
            self.position_reconcile_last = (
                f"{_utcnow()} resynced {divergence:+.4f} units -> pos {self.pos_units:+.4f} "
                f"(entries gated until re-check)")
            self._pos_reconcile_at = now + POSITION_RECHECK_S
        else:
            if self.position_diverged:
                _log(f"tracked pos_units back in sync ({divergence:+.4f} units) — entries resume")
                self._last_msgs.pop("pos_diverge", None)
            self.position_diverged = False
            self.position_reconcile_last = f"{_utcnow()} in sync (drift {divergence:+.4f} units)"
            self._pos_reconcile_at = now + POSITION_RECONCILE_INTERVAL_S

    # ── slow tick (every TICK_INTERVAL_S): housekeeping ──────────────────────
    def tick(self, now: float) -> None:
        self._equity_snapshot(now)          # once a minute (EQUITY_1M_FILE)
        # BASE_INVENTORY_PCT: the day's inventory, re-taken at the day roll
        try:
            if self._auto_inventory(now):
                self._read_venue_position()
        except Exception as e:                              # noqa: BLE001
            self._log_once("auto_inv_err", f"base inventory %: {e}")
        if getattr(self, "_hedge_book_dirty", False):
            # a hedge booked on the hedger's thread since the last pass
            self._hedge_book_dirty = False
            self._phase("persist", self._persist_position)
        self._phase("mt5_health", self._check_mt5_health, now)   # before any gate
        # session gate: fast_pass keeps the watchdog current; act on it here
        if not self.session_open:
            if self.__dict__.get("_mt5_change_t") is None \
                    and self._session_was_open is None:
                self._log_once("session", f"{SYMBOL_MT5}: no live tick since the start "
                                          f"— the quote read is the terminal's last, of "
                                          f"any age; no quotes until it ticks")
            else:
                self._log_once("session", f"{SYMBOL_MT5} quote frozen "
                                          f">{MT5_STALE_S:g}s — market closed; idling")
            self._retire_all_quotes("MT5 session closed")
            self.spread_now = None
            self._phase("report", self._report, now)   # the report stays current
            self.dump_state()
            return
        self._last_msgs.pop("session", None)

        # websocket gate: feed unfit -> SLEEP (quotes down, no REST pricing);
        # everything below this block is exposure work and runs regardless
        reason = self._ws_gate()
        if reason:
            self.ws_ok, self.ws_sleep_reason = False, reason
            self._log_once("ws_sleep", f"quote exchange ws down — sleeping (quotes down, "
                                       f"reconcile only): {reason}")
            self._retire_all_quotes(f"quote exchange ws down: {reason}")
            self.venue_source = "none"
            self.spread_now = None
            # a gap in the basis window must not span the sleep (ws_ok is
            # already False: the filler stops adding; the lock: mid-append)
            with self._basis_lock:
                self._basis_samples.clear()
                self.basis_avg_bid = self.basis_avg_ask = None
                self._clear_mid_locked()
        else:
            if self._last_msgs.pop("ws_sleep", None):
                _log("quote exchange ws up — quoting resumes")
            self.ws_ok, self.ws_sleep_reason = True, None
        # the private fill stream gets its own once-logged warning, on its own
        # schedule: it is not a ticker problem and must never hide behind one
        if self.feed.private_reconnect_last:      # each forced reconnect, once
            self._log_once("ws_private_reconnect", f"note: {self.feed.private_reconnect_last}")
        if self.feed.private_enabled and not self.feed.private_ok and not _is_paper():
            # (a PAPER run fills nothing: its read-only lease has no fills)
            self._log_once("ws_private",
                           f"WARNING: private fills stream down "
                           f"({self.feed.private_reason}) — no quotes until it is "
                           f"confirmed up; fills that land meanwhile are booked by the "
                           f"{ORDERS_SAFETY_POLL_S:g}s REST order poll and hedged from "
                           f"there, so hedge latency is bounded by that poll interval")
        elif self._last_msgs.pop("ws_private", None):
            _log("private fills stream up")

        # trading blackout (market open / rollover / a scheduled event): the
        # quotes come down and none go up, but every line below keeps running
        # — a fill that landed a second ago is still hedged and reconciled.
        # The de-risk exit is exempt (_quotes_blocked).
        self._refresh_blackout(now)
        reason = self._blackout_reason(now) if not self.derisk_active else None
        exits_only = bool(reason) and self._session_exits_only(now)
        if exits_only != getattr(self, "_session_exits_state", False):
            self._session_exits_state = exits_only
            self._update_gate_reasons()          # the close-only reason, at once
            _log("outside the trading sessions — CLOSE-ONLY: exits rest, no entries "
                 "(SESSION_EXITS_OUTSIDE)" if exits_only else
                 "out of the exits-only window")
        if exits_only:
            reason = None
        if reason:
            self._log_once("blackout", f"BLACKOUT — {reason}: quotes down "
                                       f"(hedging, reconcile and the margin "
                                       f"gates keep running)")
            self._retire_all_quotes(f"blackout: {reason}")
        elif self._last_msgs.pop("blackout", None):
            _log("blackout over — quoting resumes")

        # the HEDGE_RATIO guard, live: prices that disagree with k by more
        # than the tolerance take the quotes down (log once); hedging and
        # reconcile carry on at the k verified at startup
        reason = self.ratio_reason if not self.derisk_active else None
        if reason:
            self._log_once("ratio", f"HEDGE RATIO — {reason}: quotes down (hedging "
                                    f"and reconcile keep running at k {HEDGE_RATIO:g})")
            self._retire_all_quotes("hedge ratio off the prices")
        elif self._last_msgs.pop("ratio", None):
            _log(f"hedge ratio back within tolerance "
                 f"({_ratio.describe(HEDGE_RATIO, self.ratio_implied)}) — quoting resumes")

        # each exposure phase is shielded (see _phase): one failing venue read
        # costs only its own phase — reconcile, margin, the hedge and the
        # position resync still run, and so does the heartbeat
        self._phase("settle_reads", self._drain_settling, now)  # requote cancels' final reads
        self._phase("poll_orders", self._poll_orders, now)  # book fills the ws missed
        if self.hedger is not None:
            self._phase("event_hedges", self._drain_event_hedges)   # book what it sent
        self._phase("mt5_settle", self._settle_mt5_book, now)   # after a hedge: pair + cache
        self._phase("mt5_volume", self._refresh_mt5_foreign, now)   # the pre-place check's read
        self._phase("fx", self._refresh_fx, now)   # hourly: may re-size the hedge
        self._phase("lot_units", self._refresh_lot_units, now)   # an inverse hedge
        self._phase("ratio_fit", self._refresh_ratio_fit, now)   # daily: may re-size it
        if self._hedge_dirty:
            self._phase("hedge", self._hedge)     # single attempt — a broken
                                                  # leg waits for reconcile
        self._phase("reconcile", self._reconcile, now)
        self._phase("unhedged_watch", self._unhedged_watch, now)
        self._phase("refresh_balances", self._refresh_balances, now)
        self._phase("place_margin", self._refresh_place_margin, now)   # an entry found it stale
        self._phase("risk", self._refresh_risk, now)   # daily limits + de-risk
        self._phase("close_only", self._update_gate_reasons)   # close_only.signal, live
        self._phase("position_reconcile", self._reconcile_position, now)
        if not self.hedge_ok:
            unread = self.__dict__.get("parity_unread")
            self._retire_all_quotes(f"hedging HALTED — {self.hedge_halt}" if self.hedge_halt
                                    else f"reconciler cannot read parity — {unread}" if unread
                                    else "hedge leg down — exposure parity broken")
        self._phase("report", self._report, now)   # snapshot + trade history
        self.dump_state()


    # ── reporting (atjte.reporting): what a dashboard reads INSTEAD of the venues ──
    def _report_fill(self, rec: Optional[OrderRec], delta: float, source: str,
                     trade: Optional[Trade] = None) -> None:
        """Record one fill in the report history. A venue ``trade`` (the ws
        handler) is recorded at its OWN size, also for an order already
        settled (``rec`` None); a booking with no trade behind it (``_book``:
        REST poll, settle) is the INFERRED ``delta``, keyed by order + booked
        total. The replay skips inferred records and keeps the venue's, so the
        venue's trade must never be trimmed by what was inferred before it —
        that lost 89 of USDJPY's units and booked phantom PnL. Best-effort:
        never in the hedge's way."""
        if getattr(self, "reporter", None) is None:
            return
        try:
            base, quote = _reporting.symbol_parts(SYMBOL_VENUE)
            price = (float(trade.price) if trade is not None and trade.price
                     else float(rec.price))
            side = rec.side if rec is not None else trade.side.value
            order_id = rec.order_id if rec is not None else trade.order_id
            if trade is not None:
                tid = trade.trade_id
                ts = trade.timestamp.timestamp() if trade.timestamp else time.time()
                fee = _reporting.fee_usd(trade.fee, trade.fee_currency, price, base, quote)
            else:
                tid = f"{rec.order_id}:{source}:{rec.booked:.8f}"
                # when the fill was BOOKED, not when this record is written:
                # an inferred fill waits INFERRED_FILL_WAIT_S for a venue
                # trade, and a venue with no trade stream (an MT5 quote leg)
                # never sends one - its fills were stamped 30 s late, after
                # their own hedges, so no chart or table could pair them
                # (2026-11-18: deal 09:32:50.1, hedge 09:32:49.99, fill 09:33:21)
                ts = (rec.inferred_t if rec is not None and rec.inferred_t
                      else time.time())
                fee = None
            record = _reporting.fill_record(
                EXCHANGE_ID, trade_id=tid, ts=ts, side=side, amount=delta,
                price=price, symbol=SYMBOL_VENUE, fee_usd=fee, order_id=order_id,
                source=source, key=rec.key if rec is not None else "",
                purpose=rec.purpose if rec is not None else "",
                realized_usd=(trade.realized_pnl if trade is not None else None),
                inferred=trade is None,
                taker_or_maker=(getattr(trade, "taker_or_maker", "") or ""
                                if trade is not None else ""))
            if trade is not None:
                self._fee_guard(trade)
            if trade is not None and trade.fee is None and self._defer_until_fee(tid, record):
                return
            self._record_report_fill(record)
        except Exception as e:
            self._log_once("report_fill", f"warning: fill not reported: "
                                          f"{type(e).__name__}: {e}")

    def _fee_guard(self, tr: Trade) -> None:
        """CLOSE_ONLY_ON_VENUE_FEE: a fill that CARRIES a fee (above 0, in the
        venue's own currency) turns the bot close-only — the close-only
        signal file with the fill and the fee as its reason, written once
        (it persists until deleted). A rebate or a zero fee passes; a fill
        whose fee is not reported (None) is judged when the fee arrives."""
        if not CLOSE_ONLY_ON_VENUE_FEE or tr is None or tr.fee is None:
            return
        try:
            fee = float(tr.fee)
        except (TypeError, ValueError):
            return
        if fee <= 1e-12:
            return
        why = (f"fee guard (CLOSE_ONLY_ON_VENUE_FEE): {EXCHANGE_ID} charged "
               f"{fee:.8g} {tr.fee_currency or ''} on fill {tr.trade_id} "
               f"({getattr(tr, 'taker_or_maker', '') or 'role unknown'}, "
               f"{tr.side.value if tr.side else ''} {tr.amount:g} @ {tr.price}) — no new "
               f"entries until {CLOSE_ONLY_FILE.name} is deleted")
        try:
            if not CLOSE_ONLY_FILE.exists():
                CLOSE_ONLY_FILE.write_text(why + "\n", encoding="utf-8")
                _log(f"CLOSE-ONLY: {why}")
                self._update_gate_reasons()
        except Exception as e:                              # noqa: BLE001
            self._log_once("fee_guard", f"WARNING: fee guard could not write "
                                        f"{CLOSE_ONLY_FILE.name} ({e}): {why}")

    def _record_report_fill(self, record: dict) -> None:
        """Write one fill record and, when it is NEW, book its venue fee into
        the day's risk book — once per trade, with the fee the venue reported
        (a fee that follows the fill — IBKR — is booked when it arrives)."""
        if not self.reporter.record_fill(record):
            return
        fee = record.get("fee_usd")
        if not fee or _reporting.accounting.inferred_fill(record):
            return
        self._roll_day()
        if _day(float(record.get("ts") or time.time())) == self.day.date:
            self.day.fees_venue_usd += float(fee)

    def _book_mt5_costs(self, rep) -> None:
        """Book the MT5 commission + broker fee + swap of the bot's OWN deals
        the reporter just recorded (each once: only new records) into the
        day's risk book, in USD at the deal's rate (else the live one). A
        deal dated before today (a late read) belongs to its own day and is
        not counted."""
        new, rep.last_new_deals = rep.last_new_deals, []
        if not new:
            return
        self._roll_day()
        for d in new:
            if d.get("magic") != MT5_MAGIC or d.get("adjust"):
                continue
            costs = float(d.get("costs") or 0.0)
            if not costs or _day(float(d.get("ts") or 0.0)) != self.day.date:
                continue
            rate = d.get("usd_rate") or rep.mt5_usd_rate or 1.0
            self.day.mt5_costs_usd += costs * float(rate)

    def _defer_until_fee(self, tid: str, record: dict) -> bool:
        """A fill from a venue whose fee follows it (IBKR: TWS's commission
        report, pushed again by the gateway): hold its report record until
        the fee arrives (:meth:`_fee_arrived`) or FEE_WAIT_S passes
        (:meth:`_flush_fee_waits`). The marks are stamped now — they are the
        market at the fill. Booking and hedging never wait for this."""
        if not getattr(getattr(self.venue, "client", None), "fees_follow_fills", False):
            return False
        self.reporter.stamp_marks(record)
        self.__dict__.setdefault("_fee_waits", {})[tid] = (record, time.time() + FEE_WAIT_S)
        return True

    def _fee_arrived(self, tr: Trade) -> bool:
        """The fee for a fill whose record waits: write it with the fee.
        False when no record waits for this trade (booked as a fill then)."""
        self._fee_guard(tr)
        held = getattr(self, "_fee_waits", {}).pop(tr.trade_id, None)
        if held is None:
            return False
        record = held[0]
        try:
            base, quote = _reporting.symbol_parts(SYMBOL_VENUE)
            fee = _reporting.fee_usd(tr.fee, tr.fee_currency, float(record["price"]),
                                     base, quote)
            record["fee_usd"] = 0.0 if fee is None else float(fee)
            # a venue whose realized PnL comes with the fee (IBKR's, net of
            # its commissions, set by TWS's commission report) has it now
            if record.get("realized_usd") is None and tr.realized_pnl is not None:
                record["realized_usd"] = float(tr.realized_pnl)
            self._record_report_fill(record)
        except Exception as e:
            self._log_once("report_fill", f"warning: fill not reported: "
                                          f"{type(e).__name__}: {e}")
        return True

    def _flush_fee_waits(self, now: float, final: bool = False) -> None:
        """Write the records whose fee never came (FEE_WAIT_S; all of them at
        teardown) — with no fee rather than not at all."""
        waits = getattr(self, "_fee_waits", {})
        for tid in [t for t, (_r, due) in waits.items() if final or now >= due]:
            record, _due = waits.pop(tid)
            try:
                self._record_report_fill(record)
            except Exception:                                   # noqa: BLE001
                pass
            self._log_once("fee_missing", f"note: no fee from {EXCHANGE_ID} for fill {tid} "
                                          f"within {FEE_WAIT_S:g} s — recorded without one")

    def _report_seed(self) -> None:
        """The basis at the moment recording starts — written once per
        report folder: the venue position and its average entry, and the
        MT5 hedge book (net lots, average open). A PAPER run's is flat: it
        holds nothing on the account."""
        if _is_paper():
            if self.reporter.seed_once(0.0, None, 0.0, None, self.mt5_contract_size):
                _log("report: seed written - flat (a paper run holds nothing on the account)")
            return
        try:
            if self.venue_pos_units is None:
                self._read_venue_position()
            pos = self._reported_position_units()
            avg = (self.venue_entry_px if self.venue_pos_units is not None
                   else (self.venue_ledger.avg_cost if abs(pos) > POS_EPS else None))
            net, mt5_avg = self._read_mt5_book()
            lots = net / self.contract_size if self.contract_size else 0.0
            if mt5_avg is not None:
                mt5_avg /= HEDGE_RATIO      # the report keeps the MT5 price as quoted
            if self.reporter.seed_once(pos, avg, lots, mt5_avg, self.mt5_contract_size):
                _log(f"report: seed written — venue {pos:+g} {UNIT_LABEL} @ {avg}, "
                     f"MT5 {lots:+g} lot @ {mt5_avg}")
        except Exception as e:
            self._log_once("report_seed", f"warning: report seed not written: "
                                          f"{type(e).__name__}: {e}")

    def _mt5_report(self) -> dict:
        """The snapshot's MT5 block: account (equity, margin, USD rate), the
        tick and every open ticket on the hedge symbol — all magics, so a
        reader can split the book the way the terminal shows it."""
        rep = self.reporter
        off = self._srv_offset_s
        tick_ts = None
        if self._mt5_sig and self._mt5_sig[2]:
            tick_ts = float(self._mt5_sig[2]) / 1000.0 - (off or 0.0)
        top = None
        if self.xau_bid and self.xau_ask:
            top = {"bid": self.xau_bid, "ask": self.xau_ask, "mid": self.xau_mid,
                   "tick_utc": tick_ts}
        ok = bool(getattr(self.mt5, "is_connected", False))
        return _reporting.mt5_block(
            symbol=SYMBOL_MT5, magic=MT5_MAGIC, ok=ok, contract=self.mt5_contract_size,
            hedge_ratio=HEDGE_RATIO, swap=getattr(self, "mt5_swap", None),
            fx_rate=getattr(self, "fx_rate", 1.0), srv_offset_s=off, account=rep.mt5_account(self.mt5) if ok else None,
            top=top, positions=rep.mt5_positions(self.mt5, SYMBOL_MT5, off) if ok else None)

    # ── history, through the gateways ────────────────────────────────────────
    def _mt5_utc_offset_s(self) -> float:
        """The broker server's UTC offset: the live one once a moving tick has
        set it, else measured now — MT5 stamps are epoch numbers in the
        server's timezone; a fresh tick's, snapped to 30 min, gives it. The
        tick is trusted only if it ADVANCES over a re-read (a quote frozen by
        a session break would mis-key the history); else the usual UTC+3.
        A hedge connector that KNOWS its clock (cTrader: UTC) says so."""
        known = getattr(self.mt5, "server_utc_offset_s", None)
        if known is not None:
            return float(known)
        if getattr(self, "_srv_offset_s", None) is not None:
            return self._srv_offset_s
        off = DEFAULT_SRV_OFFSET_S
        try:
            t1 = (self.mt5.get_ticker(SYMBOL_MT5).raw or {}).get("time")
            for _ in range(3):
                time.sleep(1.0)
                t2 = (self.mt5.get_ticker(SYMBOL_MT5).raw or {}).get("time")
                if t1 and t2 and float(t2) > float(t1):
                    live = self._live_srv_offset(float(t2), time.time())
                    if live is not None:
                        off = live
                    break
        except Exception:
            pass
        return off

    @staticmethod
    def _live_srv_offset(tick_ts: float, now: float) -> Optional[float]:
        """The server clock's offset from a tick known to be live, snapped to
        30 min — None when the tick is more than SRV_OFFSET_TOL_S off a
        half hour (it lags: its offset is not the clock's)."""
        off = _reporting.server_offset_s(tick_ts, now)
        return off if abs(tick_ts - now - off) < SRV_OFFSET_TOL_S else None

    def history_closes(self, since: float, now: float) -> tuple[dict, dict]:
        """``(venue, mt5)`` 1 m closes between ``since`` and ``now``, each
        ``{minute UTC: close}`` as quoted: the exchange's candles through its
        gateway (``fetch_ohlcv``: the CCXT, Hyperliquid and Lighter gateways
        serve it) and the MT5 rates through the MT5 gateway. A leg whose
        gateway serves no history comes back empty, said in the log — never
        a direct venue or terminal call from the bot.

        An EMPTY page is a span the market did not trade (a 24 h window that
        starts on a Sunday opens on a closed CME): the cursor jumps the
        page's span and reads on, as ``atjte spread-history`` does. Stopping
        there left the whole venue leg empty (2026-11-09)."""
        venue: dict = {}
        try:
            cursor, end_ms = int(since * 1000), int(now * 1000)
            full = -(-(end_ms - cursor) // (HISTORY_PAGE * 60_000))
            for _ in range(max(0, full) + HISTORY_PAGES):
                rows = self.venue.exchange.fetch_ohlcv(SYMBOL_VENUE, "1m", since=cursor,
                                                       limit=HISTORY_PAGE)
                if rows:
                    for row in rows:
                        venue[int(float(row[0]) // 1000)] = float(row[4])
                    nxt = max(int(rows[-1][0]) + 60_000, cursor + 60_000)
                else:
                    nxt = cursor + HISTORY_PAGE * 60_000
                if nxt >= end_ms:
                    break
                cursor = nxt
        except Exception as e:
            _log(f"history: no {SYMBOL_VENUE} candles through the gateway "
                 f"({type(e).__name__}: {e}) — the exchange leg starts at this run")
        mt5 = self.mt5_history_closes(since, now)
        return venue, mt5

    def mt5_history_closes(self, since: float, now: float) -> dict:
        """The MT5 leg of :meth:`history_closes`: ``{minute UTC: close}``
        from the MT5 gateway's M1 rates, empty (said in the log) when it
        serves none."""
        try:
            off = self._mt5_utc_offset_s()
            rows = self.mt5.rates(SYMBOL_MT5,
                                  datetime.fromtimestamp(since + off, tz=timezone.utc),
                                  datetime.fromtimestamp(now + off + 300.0, tz=timezone.utc),
                                  "M1")
            return {int(r["time"]) - int(off): float(r["close"]) for r in rows or ()}
        except Exception as e:
            _log(f"history: no {SYMBOL_MT5} rates through the MT5 gateway "
                 f"({type(e).__name__}: {e}) — the MT5 leg starts at this run")
            return {}

    def _backfill_report_bars(self, now: float) -> None:
        """Once per run, as soon as a live MT5 tick has set the server clock's
        offset: fill the report's 1 m bars for the last REPORT_HISTORY_S (the class
        attribute: a strategy may need a longer window) that
        it does not hold yet (a first start, or the time the bot was down)
        from :meth:`history_closes`, so the control panel's charts reach back
        without the panel opening a connection of its own. Best-effort."""
        if getattr(self, "_history_backfilled", True) or self._srv_offset_s is None:
            return
        job = getattr(self, "_history_job", None)
        if job is None:
            if now < getattr(self, "_history_retry_t", 0.0):
                return
            # read on a thread of its own, with a long reply timeout: a
            # Databento-priced leg takes 15–30 s, and this pass (reconcile,
            # risk, the order poll) must never wait for a chart's history
            asked = now
            job = self._history_job = _HistoryRead(
                lambda: self.history_closes(asked - self.REPORT_HISTORY_S, asked))
            job.start(HISTORY_IN_THREAD)
        if not job.done.is_set():
            return
        self._history_job = None
        self._history_backfilled = True
        try:
            if job.error is not None:
                raise job.error
            venue, mt5 = job.result
            n = self.reporter.backfill_bars(venue, mt5, now)
            if n:
                _log(f"report: {n} one-minute bars filled from the gateways' history "
                     f"({len(venue)} {SYMBOL_VENUE} / {len(mt5)} {SYMBOL_MT5} closes)")
            tries = getattr(self, "_history_tries", 0) + 1
            self._history_tries = tries
            if (not venue or not mt5) and tries <= HISTORY_RETRIES:
                # one leg empty: likely still loading (an MT5 terminal returns
                # no rates while it downloads them) — ask again shortly, and
                # backfill_bars completes the one-legged bars written now
                empty = SYMBOL_VENUE if not venue else SYMBOL_MT5
                self._history_backfilled = False
                self._history_retry_t = now + HISTORY_RETRY_S
                _log(f"report: no {empty} history yet — asking again in "
                     f"{HISTORY_RETRY_S:g}s (try {tries} of {HISTORY_RETRIES})")
        except Exception as e:
            _log(f"report: history backfill failed ({type(e).__name__}: {e})")

    def _report(self, now: float, final: bool = False) -> None:
        """The reporting phase of the slow tick (runs while the session is
        closed too): the seed on first use, the MT5 deal history every
        REPORT_DEALS_S and right after a hedge / close-by, the 1 m bars,
        and the snapshot every REPORT_SNAPSHOT_S. ``final`` writes the last
        snapshot (alive=False) at teardown."""
        self._flush_inferred(now, final)   # with no reporter it only empties the wait
        rep = getattr(self, "reporter", None)
        if rep is None:
            return
        self._flush_fee_waits(now, final)
        if not rep.seed_file.exists():
            self._report_seed()
        if not final:
            self._backfill_report_bars(now)
        if (final or self._report_deals_dirty
                or now - self._report_deals_t >= REPORT_DEALS_S):
            self._report_deals_t = now
            self._report_deals_dirty = False
            if _is_paper():
                # the account's deals are another bot's (its paper pairs are
                # report/paper_trades.jsonl)
                pass
            elif getattr(self.mt5, "is_connected", False):
                rep.read_mt5_deals(self.mt5, SYMBOL_MT5, self._srv_offset_s)
                self._book_mt5_costs(rep)       # commission + swap → the day's loss
                if not final:
                    # the account currency's daily closes, so a past deal
                    # converts at its own day's rate (every FX_DAILY_EVERY_S)
                    rep.refresh_fx_daily(self.mt5, self._srv_offset_s, now)
            vc = None if _is_paper() else self._mt5_quote_client()
            if vc is not None:
                # an MT5 quote leg: its terminal's own deals, so its realized
                # is the broker's booked profit like the hedge's
                rep.read_venue_deals(vc, EXCHANGE_ID)
            if not _is_paper() and LIVE_TRADING:
                try:
                    self._sync_broker_volume(rep)    # the broker's count: the cap's floor
                except Exception as e:                      # noqa: BLE001
                    self._log_once("vol_sync", f"warning: broker volume not read "
                                               f"({type(e).__name__}: {e})")
        k = self.venue_ticker
        # a venue feed that is down has no price: its last mid is not recorded
        # as one (quiet is not dead — only the connection's health counts)
        feed = getattr(self, "feed", None)
        venue_live = bool(getattr(feed, "public_ok", True))
        venue_mid, mt5_mid, mt5_live = (k.mid if k else None), self.xau_mid, True
        if SPREAD_FILTER_ON:
            # the sample filter: a leg not ticking (a closed market, the
            # close's frozen leg) is no price for the bar; a left-out spike
            # keeps the minute's last recorded values
            v_ok, m_ok = self._legs_fresh(now)
            venue_live, mt5_live = venue_live and v_ok, m_ok and self.session_open
            if self.__dict__.get("sample_reject") is not None and venue_live and mt5_live:
                venue_mid = mt5_mid = None
        rep.mark(now, venue_mid, mt5_mid, venue_live=venue_live, mt5_live=mt5_live)
        if final:
            rep.close(self._venue_report(), self._mt5_report(), live_trading=LIVE_TRADING)
        elif rep.due(now):
            rep.snapshot(self._venue_report(), self._mt5_report(),
                         alive=not self._shutdown, live_trading=LIVE_TRADING)

    def _venue_report(self) -> dict:
        """The snapshot's venue block, spot or perp as the venue says: the
        position, the margin account (perp) or the balances (spot), funding
        (perp), the top of book and the resting quotes."""
        k = self.venue_ticker
        k_ts = getattr(k, "timestamp", None)
        feed = getattr(self, "feed", None)
        try:
            ex = (feed.get_extra() or {}) if feed is not None else {}
        except Exception:                                   # noqa: BLE001
            ex = {}
        top = (_reporting.top_block(k.bid, k.ask, k_ts.timestamp() if k_ts else None,
                                    ex.get("bid_size"), ex.get("ask_size"))
               if k else None)
        # the gateway's order book (display only: the panel's ladder)
        get_book = getattr(feed, "get_book", None)
        try:
            book = _reporting.book_block(get_book() if get_book else None)
        except Exception:                                   # noqa: BLE001
            book = None
        # and its public trades (display only: the panel's time & sales)
        get_trades = getattr(feed, "get_trades", None)
        try:
            tape = get_trades() if get_trades else None
        except Exception:                                   # noqa: BLE001
            tape = None
        margin = balances = funding = None
        if self.is_perp and self._venue_margin_t:
            margin = {"available": self.venue_available_margin,
                      "margin_equity": self.venue_margin_equity,
                      "portfolio_value": self.venue_portfolio_value,
                      "initial_margin": self.venue_initial_margin,
                      "initial_margin_with_orders": self.venue_initial_margin_orders,
                      "maintenance_margin": self.venue_maintenance_margin,
                      "unrealized_funding": self.venue_unrealized_funding,
                      "total_unrealized": self.venue_total_unrealized,
                      "pnl": self.venue_pnl, "ts": self._venue_margin_t,
                      # the account's own currency when the figures were
                      # converted into the quote currency (an EUR MT5 account)
                      "ccy": getattr(self.venue, "account_ccy", None),
                      "usd_rate": getattr(self.venue, "account_usd_rate", None)}
        if not self.is_perp and self.venue.free_base is not None:
            # the WHOLE account, not the traded pair. A spot account is
            # shared — with other strategies, with manual trading, with
            # whatever it held before this bot existed — so reporting only
            # base+quote made the panel's NAV read "PAXG + USD" while
            # calling itself the account's value.
            free = dict(self.venue.balances_free) or {
                self.venue.base: self.venue.free_base,
                self.venue.quote: self.venue.free_quote}
            total = dict(self.venue.balances_total) or {
                self.venue.base: self.venue.base_balance,
                self.venue.quote: self.venue.quote_balance}
            balances = {"free": free, "total": total,
                        "ts": self._bal_t or None}
            if self._spot_value is not None:
                balances["value"] = self._spot_value
        if self.is_perp and (self.funding_rate is not None or self.mark_px is not None):
            funding = {"rate": self.funding_rate, "prediction": self.funding_rate_pred,
                       "next_ms": self.next_funding_ms, "mark": self.mark_px,
                       "index": self.index_px}
        # the REAL venue position: a dry-run market pair's paper position is
        # the bot's own bookkeeping, never shown as a venue holding (the
        # panel listed +0.63 contracts the account did not hold, 2026-10-27)
        pos = self._reported_position_units()
        upnl, liq = self.venue_upnl, self.venue_liq_px
        acct = getattr(self, "_acct_venue", None) if _is_paper() else None
        if _is_paper():
            # the account's own figures (the paper book has none)
            entry, upnl, liq = (acct[1], acct[2], acct[3]) if acct else (None, None, None)
        else:
            entry = self.venue_entry_px if self.venue_pos_units is not None else (
                self.venue_ledger.avg_cost if abs(self.pos_units) > POS_EPS else None)
            if entry is None and abs(pos) > POS_EPS and self.venue_ledger.avg_cost:
                entry = self.venue_ledger.avg_cost
        return _reporting.venue_block(
            venue_id=EXCHANGE_ID, symbol=SYMBOL_VENUE, market_kind=self.venue.kind,
            unit_label=UNIT_LABEL, base=self.venue.base, quote=self.venue.quote,
            contract_size=self.venue.contract_size, top=top, book=book, tape=tape,
            position=_reporting.position_block(
                pos, entry, upnl, self.venue_ufunding, liq,
                self.mark_px,
                holdings=None if self.is_perp else self.venue.base_balance,
                base_inventory=None if self.is_perp else self.venue.base_inventory,
                ts=self._bal_t or None),
            margin=margin, balances=balances, funding=funding,
            open_orders=[_reporting.order_row(
                r.order_id, r.side, r.price, r.amount, r.remaining,
                reduce_only=bool(self.is_perp and REDUCE_ONLY_EXITS and r.purpose == "exit"),
                key=r.key, purpose=r.purpose, level=r.level)
                for r in self.orders.values()],
            magic=getattr(self._mt5_quote_client(), "magic", None),
            swap=getattr(self, "venue_swap", None))

    def _mt5_quote_client(self):
        """The venue's connector when the quote leg is an MT5 symbol
        (:class:`atjte.clients.gateway.MT5VenueClient`: it books its deals),
        else None."""
        vc = getattr(getattr(self, "venue", None), "client", None)
        return vc if getattr(vc, "books_venue_deals", False) else None

    # ── monitoring snapshot ──────────────────────────────────────────────────
    def dump_state(self) -> None:
        k = self.venue_ticker
        pos = self._reported_position_units()
        state = {
            "ts_utc": _utcnow(),
            "strategy": self.STRATEGY_KEY,          # which strategies/<dir> wrote
            "strategy_dir": STRATEGY_DIR.name,      # this heartbeat
            "project": PROJECT_DIR.name,            # the project it belongs to
            "pid": os.getpid(),
            # False in the FINAL write of a clean shutdown, so the single-bot
            # guards don't mistake a fresh-but-final heartbeat for a live bot
            "alive": not self._shutdown,
            "started_utc": self._started_utc.isoformat(timespec="seconds"),
            "live_trading": LIVE_TRADING,
            # a PAPER run: both leases read-only, so the single-bot guards
            # (the engine's and the panel's) let a live sibling run beside it
            "read_only": _is_paper(),
            "session_open": self.session_open,
            "mt5_quote_age_s": (None if self.mt5_quote_age() is None
                                else round(self.mt5_quote_age(), 2)),
            "mt5_quote_stale": bool(self.mt5_quote_stale),
            "venue": {"symbol": SYMBOL_VENUE, "venue": EXCHANGE_ID,
                       "bid": k.bid if k else None, "ask": k.ask if k else None,
                       "source": self.venue_source,
                       # the gateway lease's label (+ " (down)" while it
                       # cannot send — never another transport)
                       "order_ops": getattr(self.venue, "order_ops", "gateway"),
                       # the lease's own diagnostics
                       "order_transport": self.venue.transport_status(),
                       "ws_age_s": round(self.feed.ticker_age_s, 1)
                       if self.feed.ticker_age_s != float("inf") else None,
                       "ws_ok": self.ws_ok,                  # False = asleep
                       "ws_sleep_reason": self.ws_sleep_reason,
                       "ws_counters": self.feed.counters,
                       "ws_last_error": self.feed.last_error,
                       **{f"ws_{kk}": v for kk, v in self.feed.status().items()}},
            "mt5": {"symbol": SYMBOL_MT5, "bid": self.xau_bid,
                    "ask": self.xau_ask, "mid": self.xau_mid},
            # the LIVE limit + market basis whatever BASIS_MODE the average
            # uses (BASIS_TRIGGER_LIVE's): buy = venue bid - ref bid, sell =
            # venue ask - ref ask; the panel's chart tags show it
            "live_basis": self._live_basis_now(),
            # spread = venue mid − hedge_ratio × MT5 mid; the hedge is
            # hedge_ratio MT5 units per venue unit (mt5_net_units is in VENUE
            # units, mt5_net_units_mt5 in the MT5 symbol's own)
            "hedge_ratio": HEDGE_RATIO,
            # the venue market as the bot reads it (the panel's Save checks)
            "market": {"price_tick": getattr(self.venue, "price_tick", None),
                       "amount_min": getattr(self.venue, "amount_min", None),
                       "amount_step": getattr(self.venue, "amount_step", None),
                       # base units per contract, and what the size settings
                       # count: the panel converts a 'contracts' file with them
                       "contract_size": getattr(self.venue, "contract_size", None),
                       "size_unit": SIZE_UNIT,
                       "maker_fee": getattr(self.venue, "maker_fee", None),
                       "taker_fee": getattr(self.venue, "taker_fee", None),
                       "hedge_threshold_units": HEDGE_THRESHOLD_UNITS,
                       "hedge_round_fraction": HEDGE_ROUND_FRACTION,
                       "hedge_threshold_from": getattr(self, "hedge_threshold_from",
                                                       "setting"),
                       "reconcile_tolerance_units": RECONCILE_TOLERANCE_UNITS,
                       # one MT5 min lot in venue units: the panel's hedge-gate check
                       "mt5_min_lot_units": getattr(self, "mt5_min_lot_units", None),
                       "hedge_gate_warnings": getattr(self, "hedge_gate_warnings", [])},
            # legs in different currencies: the pair and this hour's rate
            # (MT5 currency per venue currency) the hedge is sized at
            "panel_lease": {"watching": PANEL_HEARTBEAT_FILE is not None
                                        and PANEL_LEASE_S is not None,
                            "lease_s": PANEL_LEASE_S,
                            "heartbeat_age_s": getattr(self, "panel_heartbeat_age_s", None)},
            "fx_conversion": {"symbol": FX_CONVERSION_SYMBOL,
                              "rate": getattr(self, "fx_rate", 1.0)},
            "hedge_ratio_check": {
                "k": HEDGE_RATIO, "tolerance": HEDGE_RATIO_TOLERANCE,
                "implied": (None if self.ratio_implied is None
                            else round(self.ratio_implied, 6)),
                "ok": self.ratio_mismatch is None, "reason": self.ratio_mismatch,
                "override": RATIO_OVERRIDDEN,
                "gated": self.ratio_reason is not None,
                # the FITTED k (HEDGE_RATIO_FIT_SYMBOL): its regression, None = typed
                "fit": getattr(self, "ratio_fit", None),
                "fit_note": getattr(self, "ratio_fit_note", None)},
            "spread": self.spread_now,
            # the same shape the spot engines publish, so the shared readers
            # (control panel, trade report) can pick this heartbeat up:
            "inventory_units": round(max(pos, 0.0), 4),
            "ladder_pos_units": round(pos, 6),           # the SIGNED perp position
            "pos_units": self.pos_units,                    # tracked (bookkeeping)
            "pos_target_units": self.pos_target_units,
            "pos_divergence_units": self.pos_divergence_units,
            "position_diverged": self.position_diverged,
            "position_reconcile_last": self.position_reconcile_last,
            # the position-fault guard: the venue read contradicts the fills
            # ({"read", "expected", "since"}; None = clear)
            "position_fault": self.pos_fault,
            "mt5_net_units": self.mt5_net_units,
            "mt5_net_units_mt5": round(self.mt5_net_units * HEDGE_RATIO, 6),
            "exposure_drift_units": round(pos + self.mt5_net_units, 4),
            "hedge_ok": self.hedge_ok,
            "hedge_enabled": HEDGE_ENABLED,   # False = pure market making
            "hedge_halt": self.hedge_halt,
            # the reconciler could not read both legs: trading stopped until it does
            "parity_unread": self.__dict__.get("parity_unread"),
            "reconcile_fix_streak": self.reconcile_fix_streak,
            # fills' hedges the broker rejected lately (None = none); "alarm"
            # from HEDGE_REJECT_ALARM of them
            "hedge_rejects": self._hedge_reject_state(time.time()),
            # out of parity since (None = in parity); "alarm" once that has
            # lasted MAX_UNHEDGED_S
            "unhedged": (None if self.unhedged_since is None else {
                "since": datetime.fromtimestamp(self.unhedged_since, timezone.utc)
                         .isoformat(timespec="seconds"),
                "seconds": round(time.time() - self.unhedged_since),
                "drift_units": self.unhedged_drift,
                "alarm": self.unhedged_alarm}),
            # the hedge MT5 refused for the request itself, held (see _hedge)
            "hedge_refusal": ({k: v for k, v in self.hedge_refusal.items()
                               if k not in ("t", "until")}
                              if self.hedge_refusal else None),
            "mt5_volume_max": self.volume_max or None,
            "mt5_volume_limit": self.volume_limit or None,
            "mt5_foreign_lots": ({"long": self.mt5_foreign.foreign_long,
                                  "short": self.mt5_foreign.foreign_short}
                                 if self.mt5_foreign is not None else None),
            "mt5_adopt_magics": list(MT5_ADOPT_MAGICS),
            # can the terminal take a hedge right now (and why not)
            "mt5_health": getattr(self, "mt5_health", None),
            "hedge_mode": HEDGE_MODE,
            "event_hedger": self.hedger.status() if self.hedger is not None else None,
            "perp": {"position_units": (self.venue_pos_units if self.pos_fault is None
                                        and self._pos_suspect_since is None
                                        else self._reported_position_units()),
                     # the fills' figure (the quoting anchor), when it is not
                     # the venue's: during a position fault
                     "tracked_units": (self.venue_pos_units if self.pos_fault is not None
                                       or self._pos_suspect_since is not None else None),
                     "entry_price": self.venue_entry_px,
                     "unrealized_pnl": self.venue_upnl,
                     "unrealized_funding": self.venue_ufunding,
                     "liquidation_price": self.venue_liq_px,
                     "mark": self.mark_px, "index": self.index_px,
                     "oracle": getattr(self, "oracle_px", None),
                     "oracle_basis": self.oracle_basis,
                     "oracle_basis_avg": self.oracle_basis_avg,
                     "oracle_gate": self._oracle_gate_open(),
                     "dyn_cap_units": getattr(self, "dyn_cap_units", None),
                     "dyn_cap": getattr(self, "dyn_cap_detail", None) or None,
                     "funding_rate": self.funding_rate,          # relative, per period
                     "funding_rate_prediction": self.funding_rate_pred,
                     "next_funding_time_ms": self.next_funding_ms,
                     "funding_hist": getattr(self, "funding_hist", None),
                     "funding_gate": FUNDING_RATE_MAX_ABS,
                     "initial_margin_rate": self.im_rate,
                     "reduce_only_exits": REDUCE_ONLY_EXITS},
            "margin": {"available": self.venue_available_margin,
                       "margin_equity": self.venue_margin_equity,
                       "portfolio_value": self.venue_portfolio_value,
                       "initial_margin": self.venue_initial_margin,
                       "initial_margin_with_orders": self.venue_initial_margin_orders,
                       "maintenance_margin": self.venue_maintenance_margin,
                       "unrealized_funding": self.venue_unrealized_funding,
                       "total_unrealized": self.venue_total_unrealized,
                       "pnl": self.venue_pnl,
                       "min_available_for_entries": MIN_VENUE_AVAILABLE_MARGIN_USD},
            "reconcile": {"next_check_in_s": max(0, round(self._next_check_at - time.time()))
                          if self._recheck_at is None else None,
                          "recheck_in_s": max(0, round(self._recheck_at - time.time()))
                          if self._recheck_at is not None else None,
                          "last": self.reconcile_last},
            "close_only_reasons": self.close_only_reasons,
            # trading blackouts: the window in force (None = quoting), the
            # next one, and the session-reopen guard
            "blackout": {
                "active": self._blackout_reason(time.time()) is not None
                and not self.derisk_active,
                "reason": self._blackout_reason(time.time()),
                "tz": BLACKOUT_TZ,
                "window": ({"label": self.blackout.label, "kind": self.blackout.kind,
                            "start": self.blackout.start, "end": self.blackout.end}
                           if self.blackout is not None else None),
                "next": ({"label": self.blackout_next.label,
                          "kind": self.blackout_next.kind,
                          "start": self.blackout_next.start,
                          "end": self.blackout_next.end,
                          "in_s": round(self.blackout_next.start - time.time())}
                         if self.blackout_next is not None else None),
                "reopen_guard_until": self._reopen_guard_until(),
                "reopen_blackout_min": SESSION_REOPEN_BLACKOUT_MIN,
                "daily": len(DAILY_SPECS), "events": len(EVENT_SPECS),
            },
            "mt5_margin_level": self.mt5_margin_level,
            "mt5_free_margin": self.mt5_free_margin,
            # the risk controls: what the daily limits are measured on, and
            # the margin de-risk latch (atjte.engines.common.risk)
            # the spread unit (bps: the anchor every price gap is taken at)
            "spread_unit": {"unit": "bps" if BPS_ON else "abs",
                            "bps": sorted(BPS_ORIG),
                            "anchor": getattr(self, "bps_anchor", None)},
            "risk": {
                "day": self.day.date, "day_utc": RISK_TZ_NAME == "UTC",
                "day_tz": RISK_TZ_LABEL,
                # the gated figure: MARK-TO-MARKET — today's realized (both
                # legs, settled funding, costs) + the open position's move
                # since the day began (unrealized_usd − unrealized_open_usd)
                "pnl_usd": None if self.risk_pnl_usd is None
                else round(self.risk_pnl_usd, 4),
                "realized_only": False,
                "realized_pnl_usd": round(self.day.pnl(), 4),
                "open_change_usd": None if self.risk_open_change_usd is None
                else round(self.risk_open_change_usd, 4),
                "unrealized_open_usd": None if self.day.unrealized_open_usd is None
                else round(self.day.unrealized_open_usd, 4),
                "realized_usd": round(self.day.realized_usd, 4),
                "realized_venue_usd": round(self.day.realized_venue_usd, 4),
                "realized_mt5_usd": round(self.day.realized_mt5_usd, 4),
                "funding_usd": round(self.day.funding_usd, 4),
                # the day's trading costs, inside pnl_usd: venue fees (paid
                # = +) and MT5 commission + swap (as credited, charged = −)
                "fees_venue_usd": round(self.day.fees_venue_usd, 4),
                "mt5_costs_usd": round(self.day.mt5_costs_usd, 4),
                # the open position marked to market now (its change since
                # the day began is in pnl_usd)
                "unrealized_usd": None if self.risk_unrealized_usd is None
                else round(self.risk_unrealized_usd, 4),
                "max_daily_loss_usd": MAX_DAILY_LOSS_USD,
                # RISK_UNIT pct: the loss limit / floors as the gates use them
                "unit": "pct" if RISK_PCT else "abs",
                "units": {n: UNITS[n] for n in LIMIT_BASE if n in UNITS},
                "day_bases": dict(self.day.bases),
                "max_daily_loss_effective_usd": (self._max_daily_loss()
                                                 if MAX_DAILY_LOSS_USD else None),
                "loss_latched": self.day.loss_latched,
                # MAX_DAILY_DRAWDOWN_USD (2026-12-02): the day's high PnL, how
                # far below it today's PnL sits, the limit in USD, the latch
                "pnl_peak_usd": (None if self.day.pnl_peak_usd is None
                                 else round(self.day.pnl_peak_usd, 4)),
                "drawdown_usd": (None if self.day.pnl_peak_usd is None
                                 or self.risk_pnl_usd is None
                                 else round(max(self.day.pnl_peak_usd - self.risk_pnl_usd, 0.0), 4)),
                "max_drawdown_usd": MAX_DAILY_DRAWDOWN_USD,
                "max_drawdown_effective_usd": (
                    self._limit("MAX_DAILY_DRAWDOWN_USD", MAX_DAILY_DRAWDOWN_USD)
                    if MAX_DAILY_DRAWDOWN_USD else None),
                "drawdown_latched": self.day.drawdown_latched,
                "venue_volume_usd": round(self.day.venue_volume_usd, 2),
                "mt5_volume_usd": round(self.day.mt5_volume_usd, 2),
                "max_venue_volume_usd": MAX_DAILY_VENUE_VOLUME_USD,
                "max_mt5_volume_usd": MAX_DAILY_MT5_VOLUME_USD,
                "venue_volume_latched": self.day.venue_volume_latched,
                "mt5_volume_latched": self.day.mt5_volume_latched,
                "reasons": self.risk_reasons,
                "venue_ledger": self.venue_ledger.to_dict(),
                "mt5_ledger": self.mt5_ledger.to_dict(),
                "derisk": {
                    "active": self.derisk_active,
                    "reasons": self.derisk_reasons,
                    "partial": DERISK_PARTIAL,
                    "released": getattr(self, "derisk_released", None),
                    "since_utc": self.derisk_since,
                    "liq_distance_pct": None if self.liq_distance_pct is None
                    else round(self.liq_distance_pct, 3),
                    "exit_stage": (None if not self.derisk_active else
                                   "chunks" if getattr(self, "_exit_taking", False)
                                   else "maker"),
                    "thresholds": {
                        "venue_available_margin_usd": DERISK_VENUE_AVAILABLE_MARGIN_USD,
                        "liq_distance_pct": DERISK_VENUE_LIQ_DISTANCE_PCT,
                        "mt5_margin_level": DERISK_MT5_MARGIN_LEVEL,
                        "mt5_free_margin": DERISK_MT5_FREE_MARGIN,
                        "venue_excess_liquidity_usd": DERISK_VENUE_EXCESS_LIQUIDITY_USD,
                        "close_before_delivery_days": CLOSE_BEFORE_DELIVERY_DAYS,
                        "close_before_delivery_date": (
                            CLOSE_BEFORE_DELIVERY_DATE.strftime("%Y-%m-%d %H:%M")
                            if CLOSE_BEFORE_DELIVERY_DATE else None)},
                    "venue_excess_liquidity": getattr(self, "venue_excess_liquidity", None),
                    "venue_excess_ahead": getattr(self, "venue_excess_ahead", None),
                    "delivery_close": getattr(self, "delivery_close_reason", None),
                },
            },
            # always present (the rolling averages); ``enabled``/``armed`` say
            # whether they also gate submission
            "price_reference": {
                "source": PRICE_REFERENCE,
                "symbol": REF_SYMBOL if PRICE_REFERENCE != "mt5" else SYMBOL_MT5,
                "ref_bid": self.ref_src_bid, "ref_ask": self.ref_src_ask,
                "offset": None if self.ref_offset is None else round(self.ref_offset, 4),
                "offset_samples": len(self.__dict__.get("_ref_offsets") or ()),
                "ref_age_s": (round(self.ref_feed.ticker_age_s, 2)
                              if self.ref_feed is not None else None),
                "gate": self._ref_gate() if PRICE_REFERENCE != "mt5" else None,
            },
            "execution": {
                "mode": EXECUTION_MODE,
                "pairs_stopped": self._pair_latched,
                "eod": None if _EOD is None else {
                    "at": EOD_CLOSE_AT,
                    "window": self._eod_window(time.time()) is not None,
                    "rounds": self._eod_rounds, "pending": self._eod_pending is not None,
                    "failed": self._eod_failed},
                "paper": ({"pos_units": self.paper_pos_units,
                           "realized_usd": round(self.paper_realized_usd, 2),
                           "pairs": self.paper_pairs}
                          if MARKET_PAIR and not LIVE_TRADING else None),
            },
            "basis_trigger": {
                "enabled": BASIS_TRIGGER, "window_s": BASIS_WINDOW_S,
                "release_usd": self.basis_release(),
                "release_step_ratio": BASIS_RELEASE_STEP_RATIO, "mode": BASIS_TRIGGER_MODE,
                "basis_mode": BASIS_MODE,
                "live_check": BASIS_TRIGGER_LIVE, "tob_only": QUOTE_AT_TOB_ONLY,
                "max_bid": None if self.basis_max_bid is None
                else round(self.basis_max_bid, 4),
                "min_ask": None if self.basis_min_ask is None
                else round(self.basis_min_ask, 4),
                "optimize_limit_offset": OPTIMIZE_LIMIT_OFFSET,
                "optimize_limit_taker": OPTIMIZE_LIMIT_TAKER,
                "min_tob_spread": MIN_TOB_SPREAD,
                "avg_bid": None if self.basis_avg_bid is None
                else round(self.basis_avg_bid, 4),
                "avg_ask": None if self.basis_avg_ask is None
                else round(self.basis_avg_ask, 4),
                "samples": len(self._basis_samples),
                "mid_window_s": BASIS_MID_WINDOW_S,
                "mid_avg": None if self.basis_mid_avg is None
                else round(self.basis_mid_avg, 4),
                "armed": {kk: v for kk, v in self._basis_armed.items() if v},
            },
            # the spread entry window (both sides inside, nothing new outside)
            "spread_gate": {
                "enabled": not (BUY_MAX_SPREAD is None and SELL_MIN_SPREAD is None),
                "window": [BUY_MAX_SPREAD, SELL_MIN_SPREAD],
                "spread": None if self.spread_now is None else round(self.spread_now, 4),
                "entries_allowed": self._spread_window_open(),      # None = off
            },
            "quotes": {key: {"order_id": r.order_id, "side": r.side,
                             "purpose": r.purpose, "level": r.level,
                             "grid_level": r.grid_level,
                             "price": r.price, "amount": r.amount,
                             "booked": r.booked}
                       for key, r in self.orders.items()},
            "intents_dry_run": self.intents if not LIVE_TRADING else None,
            "counters": self.counters,
            "last_error": self.last_error,
            # per-tick phase failures that were isolated (empty = all clean)
            "phase_errors": self.phase_errors or None,
        }
        state.update(self._extra_state())
        _atomic_write(STATE_FILE, state)

    # ── run loop / teardown ──────────────────────────────────────────────────
    def _loop_once(self) -> None:
        """One turn of the event loop.

        Sleep until the earliest of the MT5 tick poll slot
        (``MT5_TICK_POLL_S``), a pass deferred by the throttle and the
        fallback pass (``QUOTE_REFRESH_INTERVAL_S``) — or until the feed
        thread wakes the loop (a ws fill, a perp BBO push). Then:

        - a fill is booked and hedged AT ONCE, and the quote pass that
          follows it runs unthrottled (the next level goes up right away);
        - a perp BBO push or an MT5 tick change runs the quote pass, unless
          one ran less than ``QUOTE_THROTTLE_S`` ago — then the pass is
          deferred to that mark and later events coalesce into it, so a
          burst costs one pass, applied with the latest state;
        - with nothing happening the pass still runs every
          ``QUOTE_REFRESH_INTERVAL_S`` (basis window, 1 s samples, session
          gate), and the slow tick every ``TICK_INTERVAL_S``.
        """
        now = time.time()
        due = (self._pass_due_t if self._pass_pending
               else self._last_pass_t + QUOTE_REFRESH_INTERVAL_S)
        self._wake.wait(timeout=max(0.0, min(MT5_TICK_POLL_S, due - now)))
        self._wake.clear()
        now = time.time()
        urgent = False
        try:
            fill: Optional[Trade] = self.fill_q.get_nowait()
        except queue.Empty:
            fill = None
        if fill is not None:
            self._process_fill_events(fill)   # immediate hedge path, no throttle
            urgent = True
            now = time.time()
        # the MT5 tick has no push API: poll it (local IPC) and treat a
        # change as an event; perp BBO pushes are counted by the feed
        xau = self.mt5.get_ticker(SYMBOL_MT5)
        sig = (xau.bid, xau.ask, (xau.raw or {}).get("time_msc"))
        pushes = self.feed.counters["tickers"]
        ref_pushes = self.ref_feed.counters["tickers"] if self.ref_feed is not None else 0
        event = (urgent or sig != self._mt5_sig or pushes != self._bbo_seen
                 or ref_pushes != self._ref_seen)
        tl = getattr(self, "tick_log", None)
        if tl is not None:
            tl.add("hedge", now, xau.bid, xau.ask)
            if pushes != self._bbo_seen:
                k = self.feed.get_ticker()
                if k is not None:
                    tl.add("venue", now, k.bid, k.ask)
            tl.maybe_flush(now)
        self._bbo_seen = pushes
        self._ref_seen = ref_pushes
        run_pass = urgent
        if event and not urgent:
            if now - self._last_pass_t >= QUOTE_THROTTLE_S:
                run_pass = True
            elif not self._pass_pending:      # defer; later events coalesce
                self._pass_pending = True
                self._pass_due_t = self._last_pass_t + QUOTE_THROTTLE_S
        if not run_pass and self._pass_pending and now >= self._pass_due_t:
            run_pass = True
        if not run_pass and now - self._last_pass_t >= QUOTE_REFRESH_INTERVAL_S:
            run_pass = True                    # quiet market: fallback pass
        if run_pass:
            self._pass_pending = False
            self._last_pass_t = now
            self.fast_pass(now, xau)
        if now - self._tick_t >= TICK_INTERVAL_S:
            self._tick_t = now
            self.tick(now)

    def run(self) -> None:
        try:
            self.startup()
            threading.Thread(target=self._basis_filler, name="basis-filler",
                             daemon=True).start()
            consecutive_errors = 0
            _log(f"event loop: fills hedged the moment they arrive; quotes re-priced "
                 f"on every perp BBO push and MT5 tick (polled every "
                 f"{MT5_TICK_POLL_S * 1000:g} ms), bursts coalesced to one pass per "
                 f"{QUOTE_THROTTLE_S * 1000:g} ms, a pass at least every "
                 f"{QUOTE_REFRESH_INTERVAL_S:g}s; housekeeping every "
                 f"{TICK_INTERVAL_S:g}s — Ctrl+C to stop")
            while True:
                if STOP_FILE.exists():
                    _log(f"stop signal ({STOP_FILE.name}) — shutting down cleanly")
                    try:
                        STOP_FILE.unlink()
                    except OSError:
                        pass
                    break
                lapsed = self._panel_lease_lapsed(time.time())
                if lapsed is not None:
                    _log(f"no heartbeat from the control panel (ACP) for {lapsed:.0f}s "
                         f"(PANEL_LEASE_S = {PANEL_LEASE_S:g}) — this bot was started by "
                         f"it, so it shuts down cleanly: orders cancelled, the hedged "
                         f"position left as it is")
                    break
                try:
                    self._loop_once()
                    consecutive_errors = 0
                    self.last_error = None
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    consecutive_errors += 1
                    self.last_error = f"{type(e).__name__}: {e}"
                    _log(f"loop error ({consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}): "
                         f"{self.last_error}")
                    traceback.print_exc()
                    time.sleep(1.0)   # a fast loop must not burn its error
                                      # budget on one transient hiccup
                    if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                        _log(f"backing off {ERROR_BACKOFF_S:g}s (quotes cancelled)")
                        try:
                            self._retire_all_quotes("error backoff")
                        except Exception:
                            pass
                        try:
                            self.dump_state()
                        except Exception:
                            pass
                        time.sleep(ERROR_BACKOFF_S)
        except KeyboardInterrupt:
            _log("stopping (Ctrl+C)")
        except _StartupStopped:
            pass                     # stopped while startup waited; already logged
        finally:
            self._basis_filler_stop.set()
            self.teardown()

    def teardown(self) -> None:
        """Any exit path (clean stop, Ctrl+C, or crash that reaches the
        finally block): settle+cancel tracked quotes, then sweep EVERY open
        order on the contract off the account so nothing is left resting.
        The perp position and its MT5 hedge are left in place — the book
        stays delta-neutral while down. A hard kill can't run this; the
        startup sweep of the next run cleans up instead.

        If startup died BEFORE position recovery (e.g. the single-bot guard
        refused to start), the state files are left strictly untouched."""
        self._shutdown = True   # the final heartbeat carries alive=False
        if self._teardown_ready:
            if LIVE_TRADING:
                try:
                    self._retire_all_quotes("shutdown")
                except Exception as e:
                    _log(f"WARNING: shutdown quote sweep failed: {e} — "
                         f"check the venue's open orders manually")
                try:
                    self._drain_settling(time.time())   # book what the cancels left
                except Exception as e:
                    _log(f"WARNING: shutdown settling reads failed: {e}")
                try:
                    self._cancel_stray_orders()   # leave NO order on the contract behind
                except Exception as e:
                    _log(f"WARNING: shutdown stray sweep failed: {e} — "
                         f"check the venue's open orders manually")
            if self._samples:
                try:     # keep the sampled window for the next start (only a
                    self._persist_samples()   # run that got past startup: a
                except Exception:             # refused start must not clobber
                    pass                      # the live sibling's file)
            try:
                self._persist_position()
                self.dump_state()
            except Exception:
                pass
        else:
            _log("teardown: startup did not complete — state files left untouched")
        try:
            self._flush_fill_marks(time.time(), final=True)   # no mark left in memory
        except Exception:
            pass
        if self.reporter is not None:
            try:                        # the last snapshot carries alive=False
                self._report(time.time(), final=True)
            except Exception:
                pass
        try:
            self.feed.stop()
        except Exception:
            pass
        if self.hedger is not None:
            try:
                self.hedger.stop()
                self._drain_event_hedges()      # book what it sent last
            except Exception:
                pass
        for client in (self.venue, self.mt5, self.ref_client):
            if client is None:
                continue
            try:
                client.disconnect()
            except Exception:
                pass
        _log(f"stopped. pos={self.pos_units:+.4f} units (perp position + MT5 hedge left in place)")





#: the engine class's old name (renamed CrossExchangeEngine on 2026-12-09):
#: kept so a strategy or a script written against it still imports
ArbBot = CrossExchangeEngine
