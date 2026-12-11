"""GRID strategy — a static, two-sided inventory grid of the spread.

One of the three strategies this template ships. Like its siblings it is a
``atjte.engines.arb.arb_bot.CrossExchangeEngine`` subclass that supplies ONLY the quoting logic;
everything else (websocket fills, immediate MT5 hedging, amend-chasing,
margin / funding gates, reconcile, session gate, risk limits, blackouts,
state persistence, teardown) is the shared engine, and it works the same
whether the crypto leg is a SPOT market or a PERPETUAL. It reads THIS
folder's ``strategy_settings.py`` and keeps its state files
(``bot_state.json``, ``position_state.json``, ``stop.signal``, ``logs/``)
here.

The grid (``atjte.engines.common.grid_model.grid_two_sided``, unit-tested):

- spread = crypto mid − MT5 mid (USD per base unit). Levels sit every
  ``GRID_STEP`` of spread on both sides of ``GRID_CENTER``. The long
  side BUYS unit #k at center − step·k (−1, −2, −3, … with a 1 USD step) and
  takes profit ``GRID_TAKE_PROFIT`` above that entry (None = one step,
  the next level UP): unit #k of the CURRENT long SELLS at
  center − step·k + TP — with the default, unit #1 at 0, unit #2 at −1,
  unit #3 at −2 …; with TP = 2, unit #1 at +1, unit #2 at 0, unit #3 at −1 …
  The short side is the mirror: SELL unit #k at center + step·k, cover it at
  center + step·k − TP. Flat, buy −1 and sell +1 rest.
- The whole set is a pure function of the venue's SIGNED position (the same
  figure MT5 hedges — the contract position on a perp, base balance minus
  ``BASE_INVENTORY_UNITS`` on spot), re-read every refresh and advanced
  instantly by fills. So exits track whatever the account actually holds, a
  deeper level can never fill while a shallower one is empty, and the bot's
  own bids and asks never cross. ``MAX_POSITION_UNITS`` /
  ``MAX_SHORT_UNITS`` hard-cap each side by trimming the deepest entries;
  on spot keep ``MAX_SHORT_UNITS`` at or below the base inventory, since
  spot cannot go negative. Exits go out reduce-only where the venue has the
  flag (engine, ``REDUCE_ONLY_EXITS``).
- At most one buy and one sell rest on the venue (the level nearest the
  market per side — ``one_per_side`` in the engine; a held side's
  take-profit out-ranks the other side's entry, which ``grid_two_sided``
  withholds while that side is held, so a take-profit wider than two steps
  is honoured rather than cut short). The next level goes up in the quote
  pass that follows a fill. The levels are static in spread terms, so the
  resting quotes only chase the MT5 reference (amend-in-place where the
  venue supports it, ``REQUOTE_MIN_MOVE``).
- Level size: ``GRID_LEVEL_UNITS``; with dynamic allocation in force
  (``DYNAMIC_ALLOCATION`` + ``ALLOCATION_PCT``) it is the engine's dynamic
  cap / ``GRID_LEVELS`` instead, rounded to the nearest MT5 lot step and
  taken once per risk day and held (``GRID_LEVEL_DAILY``; it shrinks the
  same day only when the cap falls ``GRID_LEVEL_SHRINK_PCT`` % below it,
  and False re-derives it with every cap, ``ALLOCATION_REFRESH_S``) — the full grid
  then spans the allocation to within half a lot step per level, and the
  engine's exposure gate holds the position to that grid (``_exposure_cap``). Before the first cap (or with a share
  below one min lot) no entry rests; exits keep the last level size.

Shares the position and the MT5 hedge book (``MT5_MAGIC``) with every
sibling under ``strategies/``: **run ONE bot at a time, never two** — each
would cancel the other's "untracked" orders. The engine refuses to start
while any strategy folder's heartbeat is fresh.

    python -m atjte bot <project>/strategies/grid_bot
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

# The strategy folder is bound by whoever imports this module
# (atjte.runtime.run_strategy: its folder first on sys.path, so
# ``strategy_settings`` is that strategy's file; the engine loads the
# project's project_settings.py by path from there).
from typing import Optional

from atjte.engines.common.grid_model import (                             # noqa: E402
    DesiredOrder, dynamic_level_units, grid_two_sided, held_level_units, level_fills,
)
from atjte.engines.arb.arb_bot import (                                  # noqa: E402
    POS_EPS, SYMBOL_MT5, UNIT_LABEL, CrossExchangeEngine, _day, _dyn_alloc_on, _log,
)
import strategy_settings as _S                                            # noqa: E402
from strategy_settings import (                                           # noqa: E402
    GRID_LEVELS, GRID_LEVEL_UNITS, GRID_STEP, MAX_POSITION_UNITS,
)

# Optional tunables (defensive: a settings file written before one of these
# existed simply runs the default).
GRID_CENTER = float(getattr(_S, "GRID_CENTER", 0.0) or 0.0)
# which side the grid ENTERS: 'both' | 'long only' | 'short only'. Exits are
# never withheld — a position the other side holds (from before the switch)
# still takes its profit. It replaced GRID_SHORT (2026-10-14): a file that
# still says GRID_SHORT = False and names no direction is 'long only'.
GRID_DIRECTIONS = ("both", "long only", "short only")
_LEGACY_SHORT = getattr(_S, "GRID_SHORT", None)
GRID_DIRECTION = str(getattr(_S, "GRID_DIRECTION", None)
                     or ("long only" if _LEGACY_SHORT is False else "both")).strip().lower()
#: whether the grid has a short side at all (derived; was a setting)
GRID_SHORT = GRID_DIRECTION != "long only"
MAX_SHORT_UNITS = getattr(_S, "MAX_SHORT_UNITS", None)
MAX_SHORT_EFFECTIVE = MAX_POSITION_UNITS if MAX_SHORT_UNITS is None else MAX_SHORT_UNITS
# units per resting ORDER, entries and exits alike; None = GRID_LEVEL_UNITS
# (one level = one order). Below the level size, a level fills in several
# orders of this size, the next one sized to what the level still lacks.
ORDER_VOLUME = getattr(_S, "ORDER_VOLUME", None)
ORDER_VOLUME_EFFECTIVE = GRID_LEVEL_UNITS if ORDER_VOLUME is None else ORDER_VOLUME
# take-profit distance of every level (USD per unit above/below its entry);
# None = one grid step, the classic "exit at the next level" grid
GRID_TAKE_PROFIT = getattr(_S, "GRID_TAKE_PROFIT", None)
TAKE_PROFIT_EFFECTIVE = (GRID_STEP if GRID_TAKE_PROFIT is None
                         else GRID_TAKE_PROFIT)
# how far the FIRST level of each side sits from the center (spread points);
# None = one GRID_STEP. Half a step (step 1 -> 0.5) puts the first buy at
# center - 0.5 and the first sell at center + 0.5, every further level one
# step beyond: no step skipped around the center (grid_model.grid_two_sided)
GRID_FIRST_OFFSET = getattr(_S, "GRID_FIRST_OFFSET", None)
# dynamic allocation: the level size is taken ONCE per risk day (the day's
# first cap) and held, instead of following every cap re-derivation — a
# size that breathes with the equity moves the boundary between two held
# levels, and each move was a sell and a buy at one spread (S2's entry is
# S3's take-profit). False = re-derived with every cap (the old behaviour).
GRID_LEVEL_DAILY = bool(getattr(_S, "GRID_LEVEL_DAILY", True))
#: a cap/levels share this % below the held size shrinks the level the same
#: day (a falling account must still shrink the grid); it never grows intraday
GRID_LEVEL_SHRINK_PCT = 10.0
#: ... except while the venue leg's share of the two accounts' combined
#: equity (USD) sits inside this band (%, the panel's Balance ratio band,
#: 2026-12-01): there a falling cap is the losing leg of a hedged pair (the
#: cap takes the SMALLER equity), so the held size stays for the day
GRID_LEVEL_HOLD_BAND = (35.0, 65.0)
#: the level size as a count of the MT5 symbol's MINIMUM lot (an int >= 1),
#: converted to venue units once the MT5 specs are read (_mt5_ready) — the
#: same file then fits any symbol, and every fill is hedgeable. None =
#: GRID_LEVEL_UNITS as written (the default). Dynamic allocation, when on,
#: sizes the levels instead.
GRID_LEVEL_LOTS = getattr(_S, "GRID_LEVEL_LOTS", None)
#: NEW entries only while GRID_STEP is at least this many hedge spreads
#: (k x (MT5 ask - bid), in spread terms); exits always quote. None = off.
MIN_STEP_SPREADS = getattr(_S, "MIN_STEP_SPREADS", None)


def _direction_allows(o) -> bool:
    """GRID_DIRECTION: an ENTRY on the side it switches off is dropped; an
    exit always stays."""
    if o.purpose != "entry" or GRID_DIRECTION == "both":
        return True
    return o.side == ("buy" if GRID_DIRECTION == "long only" else "sell")


def _long_on() -> bool:
    return GRID_DIRECTION != "short only"


def _short_on() -> bool:
    return GRID_DIRECTION != "long only"


def _check_settings() -> None:
    def num(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    if not (num(GRID_STEP) and GRID_STEP > 0):
        raise RuntimeError(f"GRID_STEP must be a number > 0 — got {GRID_STEP!r}")
    if not (isinstance(GRID_LEVELS, int) and not isinstance(GRID_LEVELS, bool)
            and GRID_LEVELS >= 1):
        raise RuntimeError(f"GRID_LEVELS must be an int >= 1 — got {GRID_LEVELS!r}")
    if not (num(GRID_LEVEL_UNITS) and GRID_LEVEL_UNITS > 0):
        raise RuntimeError("GRID_LEVEL_UNITS must be a number > 0 — got "
                           f"{GRID_LEVEL_UNITS!r}")
    if GRID_DIRECTION not in GRID_DIRECTIONS:
        raise RuntimeError(f"GRID_DIRECTION must be one of {', '.join(GRID_DIRECTIONS)} — got "
                           f"{GRID_DIRECTION!r}")
    if ORDER_VOLUME is not None and not (num(ORDER_VOLUME) and ORDER_VOLUME > 0):
        raise RuntimeError("ORDER_VOLUME must be None (= GRID_LEVEL_UNITS) or a "
                           f"number > 0 — got {ORDER_VOLUME!r}")
    for name, cap in (("MAX_POSITION_UNITS", MAX_POSITION_UNITS),
                      ("MAX_SHORT_UNITS", MAX_SHORT_UNITS)):
        if cap is not None and not (num(cap) and cap >= 0):
            raise RuntimeError(f"{name} must be None or a number >= 0 — got {cap!r}")
    if GRID_TAKE_PROFIT is not None and not (num(GRID_TAKE_PROFIT)
                                                 and GRID_TAKE_PROFIT > 0):
        raise RuntimeError("GRID_TAKE_PROFIT must be None (= GRID_STEP) "
                           f"or a number > 0 — got {GRID_TAKE_PROFIT!r}")
    if GRID_LEVEL_LOTS is not None and not (isinstance(GRID_LEVEL_LOTS, int)
                                            and not isinstance(GRID_LEVEL_LOTS, bool)
                                            and GRID_LEVEL_LOTS >= 1):
        raise RuntimeError("GRID_LEVEL_LOTS must be None (= GRID_LEVEL_UNITS) or an int "
                           f">= 1 (MT5 minimum lots per level) — got {GRID_LEVEL_LOTS!r}")
    if MIN_STEP_SPREADS is not None and not (num(MIN_STEP_SPREADS) and MIN_STEP_SPREADS >= 0):
        raise RuntimeError("MIN_STEP_SPREADS must be None (off) or a number >= 0 — got "
                           f"{MIN_STEP_SPREADS!r}")
    if GRID_FIRST_OFFSET is not None and not (num(GRID_FIRST_OFFSET)
                                              and GRID_FIRST_OFFSET > 0):
        raise RuntimeError("GRID_FIRST_OFFSET must be None (= GRID_STEP) or a number "
                           f"> 0 (at 0 both sides rest at the center) — got "
                           f"{GRID_FIRST_OFFSET!r}")


_check_settings()


def lot_level_units(lots: int, volume_min: float, contract_size: float,
                    amount_step: float = 0.0, amount_min: float = 0.0
                    ) -> tuple[Optional[float], Optional[str]]:
    """``lots`` MT5 minimum lots in venue units -> ``(units, None)``, or
    ``(None, why)`` when the venue cannot trade exactly that: below its
    minimum order, or not a whole number of its size steps (one leg would
    always be off the other by the remainder)."""
    units = round(float(lots) * float(volume_min) * float(contract_size), 10)
    if units <= 0:
        return None, (f"{lots} x min lot {volume_min:g} x {contract_size:g} {UNIT_LABEL}/lot "
                      f"is not a size")
    step = float(amount_step or 0.0)
    if step > 0 and abs(units / step - round(units / step)) > 1e-6:
        return None, (f"{lots} MT5 min lot(s) = {units:g} {UNIT_LABEL}, not a whole number of "
                      f"the quote leg's size step {step:g} — the legs could never match; "
                      f"pick another GRID_LEVEL_LOTS, or GRID_LEVEL_LOTS = None and "
                      f"GRID_LEVEL_UNITS")
    if amount_min and units < float(amount_min) - 1e-12:
        return None, (f"{lots} MT5 min lot(s) = {units:g} {UNIT_LABEL} is below the quote "
                      f"leg's minimum order {float(amount_min):g} — raise GRID_LEVEL_LOTS")
    return units, None


def step_covers_spread(step: float, bid: Optional[float], ask: Optional[float],
                       min_spreads: Optional[float]) -> Optional[bool]:
    """True when ``step`` (spread points) is at least ``min_spreads`` times
    the hedge's spread ``ask − bid`` (in spread terms); None when the check
    is off or there is no quote to judge by."""
    if not min_spreads or bid is None or ask is None or ask < bid:
        return None
    return float(step) + 1e-12 >= float(min_spreads) * (float(ask) - float(bid))


def _shift() -> float:
    """How far each side's levels sit nearer the center than whole steps
    (GRID_FIRST_OFFSET; 0 = the first level one step out)."""
    return 0.0 if GRID_FIRST_OFFSET is None else GRID_STEP - float(GRID_FIRST_OFFSET)


def _lvl(k: int, sign: int) -> float:
    """Spread level of grid index ``k`` (>= 1) on the long (sign −1) or
    short (sign +1) side: GRID_FIRST_OFFSET from the center for k = 1, one
    step further for each next one."""
    return round(GRID_CENTER + sign * (GRID_STEP * k - _shift()), 8) + 0.0


def _tp_lvl(k: int, sign: int) -> float:
    """Take-profit level of unit #``k`` on the long (sign −1) or short
    (sign +1) side: its entry level pulled ``TAKE_PROFIT_EFFECTIVE`` back
    towards the center (and through it, when the take-profit is wider than
    k steps)."""
    return round(GRID_CENTER + sign * (GRID_STEP * k - _shift()
                                       - TAKE_PROFIT_EFFECTIVE), 4) + 0.0


class GridBot(CrossExchangeEngine):
    STRATEGY_KEY = "grid"
    STRATEGY_LABEL = "grid MM bot"
    # what SIZE_UNIT = 'contracts' multiplies by the contract size
    SIZE_SETTINGS = ("GRID_LEVEL_UNITS", "ORDER_VOLUME", "MAX_POSITION_UNITS",
                     "MAX_SHORT_UNITS")

    def grid_step(self) -> float:
        # the module's, as apply_bps re-anchors it (also for grid futures)
        return float(sys.modules[__name__].GRID_STEP)

    def _size_module(self):
        # this module's, also for a subclass defined elsewhere (grid futures)
        return sys.modules[__name__]

    def _sizes_derived(self) -> None:
        global MAX_SHORT_EFFECTIVE, ORDER_VOLUME_EFFECTIVE
        MAX_SHORT_EFFECTIVE = (MAX_POSITION_UNITS if MAX_SHORT_UNITS is None
                               else MAX_SHORT_UNITS)
        ORDER_VOLUME_EFFECTIVE = GRID_LEVEL_UNITS if ORDER_VOLUME is None else ORDER_VOLUME

    #: dynamic allocation: the level size derived from the cap it was taken
    #: from, and the last usable one (the exits' geometry while none is)
    _dyn_level: Optional[float] = None
    _dyn_level_cap: Optional[float] = None
    _dyn_level_last: Optional[float] = None
    #: the risk day the held level size belongs to (GRID_LEVEL_DAILY)
    _dyn_level_day: Optional[str] = None
    #: the level size GRID_LEVEL_LOTS set at connect (None = not used)
    _lot_units: Optional[float] = None
    #: MIN_STEP_SPREADS' last verdict (None = off / no quote yet)
    _step_ok: Optional[bool] = None

    # ── sizing from the MT5 lot (GRID_LEVEL_LOTS) ────────────────────────────
    def _mt5_ready(self) -> None:
        global GRID_LEVEL_UNITS
        super()._mt5_ready()
        if GRID_LEVEL_LOTS is None:
            return
        units, why = lot_level_units(GRID_LEVEL_LOTS, self.volume_min, self.contract_size,
                                     getattr(self.venue, "amount_step", 0.0),
                                     getattr(self.venue, "amount_min", 0.0))
        if units is None:
            raise RuntimeError(f"GRID_LEVEL_LOTS: {why} — refusing to start")
        GRID_LEVEL_UNITS = units
        self._sizes_derived()
        self._lot_units = units
        _log(f"grid level size: {GRID_LEVEL_LOTS} x {SYMBOL_MT5} min lot {self.volume_min:g} = "
             f"{units:g} {UNIT_LABEL} per level (GRID_LEVEL_LOTS); grid depth "
             f"{GRID_LEVELS * units:g} {UNIT_LABEL} per side"
             + ("; NOT used while dynamic allocation is on" if _dyn_alloc_on() else ""))

    def _step_gate(self, orders: list[DesiredOrder]) -> list[DesiredOrder]:
        """MIN_STEP_SPREADS: entries dropped while the step does not cover
        that many hedge spreads; exits kept. Logged when the verdict flips."""
        ok = step_covers_spread(self.grid_step(), self.ref_bid, self.ref_ask,
                                MIN_STEP_SPREADS)
        if ok is False:
            orders = [o for o in orders if o.purpose == "exit"]
        if ok is not None and ok != self._step_ok:
            spread = (self.ref_ask or 0.0) - (self.ref_bid or 0.0)
            self._log_once("grid_step_spread",
                           f"grid: GRID_STEP {self.grid_step():.6g} "
                           + ("covers" if ok else "is BELOW")
                           + f" {MIN_STEP_SPREADS:g} x the hedge spread {spread:.6g} "
                           + ("— entries on" if ok else
                              "— entries held, exits keep quoting (MIN_STEP_SPREADS)"))
        if ok is not None:
            self._step_ok = ok
        return orders

    # ── level size ───────────────────────────────────────────────────────────
    def _level_units(self) -> Optional[float]:
        """Units per grid level for NEW entries: ``GRID_LEVEL_UNITS``, or
        under dynamic allocation the cap / ``GRID_LEVELS`` (the nearest MT5
        lot step, the venue's precision). None = no dynamic size yet (no cap, or a
        share below one min lot / the venue minimum): entries held. With
        ``GRID_LEVEL_DAILY`` the size is held for the risk day
        (:func:`held_level_units`): it re-derives at the day roll, or the
        same day only when the cap falls ``GRID_LEVEL_SHRINK_PCT`` % below it."""
        if not _dyn_alloc_on():
            return GRID_LEVEL_UNITS
        cap = getattr(self, "dyn_cap_units", None)
        day = _day() if GRID_LEVEL_DAILY else None
        if cap == self._dyn_level_cap and day == self._dyn_level_day:
            return self._dyn_level
        self._dyn_level_cap = cap
        lot = (getattr(self, "volume_step", 0.0) or 0.0) * (getattr(self, "contract_size", 0.0) or 0.0)
        floor = max(getattr(self, "amount_min", 0.0) or 0.0,
                    getattr(self, "mt5_min_lot_units", 0.0) or 0.0, POS_EPS)
        unit = dynamic_level_units(cap, GRID_LEVELS, lot, floor)
        if unit is not None:
            unit = self.venue.amount_to_precision(unit)
            if unit < floor:
                unit = None
        fresh_unit = unit
        if GRID_LEVEL_DAILY:
            kept = self._dyn_level if self._dyn_level_day == day else None
            balanced = self._legs_balanced()
            unit = held_level_units(kept, unit, cap, GRID_LEVELS, GRID_LEVEL_SHRINK_PCT,
                                    balanced=balanced)
            holding = (balanced and kept is not None and fresh_unit is not None
                       and fresh_unit < kept * (1.0 - GRID_LEVEL_SHRINK_PCT / 100.0))
            if holding and not getattr(self, "_level_hold_logged", False):
                _log(f"grid level size: held at {kept:g} {UNIT_LABEL} (dynamic cap / "
                     f"levels {fresh_unit:g} would shrink it): the balance ratio is "
                     f"inside {GRID_LEVEL_HOLD_BAND[0]:g}-{GRID_LEVEL_HOLD_BAND[1]:g} %")
            self._level_hold_logged = holding
        self._dyn_level_day = day
        if unit != self._dyn_level and cap is not None:
            _log(f"grid level size: {unit:g} {UNIT_LABEL} = dynamic cap {cap:g} / "
                 f"{GRID_LEVELS} levels"
                 + (f" (held for {day})" if GRID_LEVEL_DAILY else "")
                 if unit is not None else
                 f"WARNING: grid level size: dynamic cap {cap:g} {UNIT_LABEL} / "
                 f"{GRID_LEVELS} levels is below one order / MT5 min lot "
                 f"({floor:g}) — no entries until the allocation grows")
        self._dyn_level = unit
        if unit is not None:
            self._dyn_level_last = unit
        return unit

    def _legs_balanced(self) -> bool:
        """The venue leg's share of the two accounts' combined equity (the
        cap's own figures, ``dyn_cap_detail``) is inside
        :data:`GRID_LEVEL_HOLD_BAND`. Unknown = False (the shrink rule)."""
        d = getattr(self, "dyn_cap_detail", None) or {}
        try:
            q, h = float(d["quoting_equity"]), float(d["hedging_equity_usd"])
        except (KeyError, TypeError, ValueError):
            return False
        if q < 0 or h < 0 or q + h <= 0:
            return False
        pct = 100.0 * q / (q + h)
        lo, hi = GRID_LEVEL_HOLD_BAND
        return lo <= pct <= hi

    def _exposure_cap(self) -> Optional[float]:
        """The dynamic gate's cap: the grid's own depth, GRID_LEVELS × the
        level size — rounding a level to the nearest lot step can put it a
        little above the allocation, and the deepest level must still be
        allowed to fill. No level size yet: the engine's cap (entries held)."""
        unit = self._level_units() if _dyn_alloc_on() else None
        if unit is None:
            return super()._exposure_cap()
        return GRID_LEVELS * unit

    def _level_geometry(self) -> float:
        """The level size the position is laid on (exits, the dashboard):
        the entries' when there is one, else the last one, else the setting."""
        unit = self._level_units()
        if unit is not None:
            return unit
        return self._dyn_level_last or GRID_LEVEL_UNITS

    def _order_volume(self, unit: float) -> float:
        """Units per resting order for level size ``unit``: ``ORDER_VOLUME``,
        None = one level per order."""
        if not _dyn_alloc_on():
            return ORDER_VOLUME_EFFECTIVE
        return unit if ORDER_VOLUME is None else ORDER_VOLUME

    def _grid_orders(self, center: float) -> list[DesiredOrder]:
        """The grid around ``center`` for the venue's signed position, each
        order cut to the order volume (shared with the futures grid)."""
        unit = self._level_units()
        geom = unit if unit is not None else self._level_geometry()
        # pure, unit-tested sizing (grid_model) on the SIGNED position:
        # sizes hard-clamped to the caps so no fill can breach them
        orders = grid_two_sided(self._position_units(), GRID_STEP, GRID_LEVELS, geom,
                                min_size=max(self.amount_min, POS_EPS),
                                max_pos=MAX_POSITION_UNITS, short=GRID_SHORT,
                                max_short=MAX_SHORT_EFFECTIVE,
                                center=center,
                                take_profit=TAKE_PROFIT_EFFECTIVE,
                                first_offset=GRID_FIRST_OFFSET)
        if unit is None:                    # no dynamic level size yet: exits only
            orders = [o for o in orders if o.purpose == "exit"]
        # ORDER_VOLUME: a resting order carries at most this much, entries and
        # exits alike — a level bigger than one order fills in several, each
        # sized to what the level still lacks (the caps above already bound
        # the whole set, so the cut can only shrink an order)
        ov = self._order_volume(geom)
        orders = [replace(o, size=min(o.size, ov)) for o in orders if _direction_allows(o)]
        return self._step_gate(orders) if MIN_STEP_SPREADS else orders

    # ── startup ──────────────────────────────────────────────────────────────
    def _banner(self) -> None:
        super()._banner()
        u = UNIT_LABEL
        if _dyn_alloc_on():
            _log(f"grid level size: dynamic — the allocation cap / {GRID_LEVELS} levels, "
                 f"the nearest MT5 lot step, re-derived with the cap (GRID_LEVEL_UNITS "
                 f"{GRID_LEVEL_UNITS:g} {u} not used)")
        dyn = _dyn_alloc_on()
        depth = GRID_LEVELS * GRID_LEVEL_UNITS
        lcap = depth if MAX_POSITION_UNITS is None else min(MAX_POSITION_UNITS, depth)
        scap = (depth if MAX_SHORT_EFFECTIVE is None
                else min(MAX_SHORT_EFFECTIVE, depth))
        lcap_s = "the dynamic cap" if dyn else f"{lcap:g} {u}"
        scap_s = "the dynamic cap" if dyn else f"{scap:g} {u}"
        c = f"{GRID_CENTER:+g}" if GRID_CENTER else "0"
        tp = TAKE_PROFIT_EFFECTIVE
        tp_s = (f"{tp:g} USD (the next level)" if GRID_TAKE_PROFIT is None
                else f"{tp:g} USD")
        _log(f"grid: {'two-sided' if GRID_SHORT else 'long-only'} inventory grid, "
             f"{GRID_LEVELS} levels x "
             + ("(dynamic)" if dyn else f"{GRID_LEVEL_UNITS:g} {u}")
             + f" every {GRID_STEP:g} USD of spread around {c}, take profit {tp_s} from "
             f"the entry — long: buy unit #k at {_lvl(1, -1):+g}, {_lvl(2, -1):+g}, "
             f"... sell it at {_tp_lvl(1, -1):+g}, {_tp_lvl(2, -1):+g}, ..., "
             f"cap {lcap_s}"
             + (f"; short: sell unit #k at {_lvl(1, 1):+g}, {_lvl(2, 1):+g}, ... "
                f"cover it at {_tp_lvl(1, 1):+g}, {_tp_lvl(2, 1):+g}, ..., "
                f"cap {scap_s}" if GRID_SHORT
                else "; short side off"))
        if ORDER_VOLUME is not None and not dyn:
            _log(f"order volume: {ORDER_VOLUME_EFFECTIVE:g} {u} per resting order, "
                 f"entries and exits alike"
                 + (f" — a {GRID_LEVEL_UNITS:g} {u} level fills in several orders"
                    if ORDER_VOLUME_EFFECTIVE < GRID_LEVEL_UNITS
                    else " (>= the level size: one level = one order)"))
        if GRID_LEVEL_LOTS is not None:
            _log(f"grid level size: {GRID_LEVEL_LOTS} x the {SYMBOL_MT5} minimum lot, set "
                 f"once the MT5 specs are read (GRID_LEVEL_LOTS; the "
                 f"{GRID_LEVEL_UNITS:g} {u} above is replaced)")
        if MIN_STEP_SPREADS:
            _log(f"grid: new entries only while GRID_STEP >= {MIN_STEP_SPREADS:g} x the hedge "
                 f"spread (MIN_STEP_SPREADS); exits always quote")
        if GRID_DIRECTION != "both":
            _log(f"direction: {GRID_DIRECTION.upper()} — "
                 + ("buy" if GRID_DIRECTION == "short only" else "sell")
                 + " entries are off; exits always run (a position held from before "
                   "still takes its profit)")
        if GRID_SHORT and not self.is_perp:
            _log(f"note: spot market — the short side can only sell the base "
                 f"inventory, so keep MAX_SHORT_UNITS ({scap:g} {u}) at or below "
                 f"BASE_INVENTORY_UNITS")

    def _clip_units(self) -> float:
        # one resting order (ORDER_VOLUME)
        return self._order_volume(self._level_geometry())

    # ── quoting logic (the only strategy-specific part) ──────────────────────
    def _target_orders(self) -> list[DesiredOrder]:
        return self._grid_orders(GRID_CENTER)

    # ── monitoring ───────────────────────────────────────────────────────────
    def _extra_state(self) -> dict:
        pos = self._position_units()
        unit = self._level_geometry()
        long_f, short_f = level_fills(pos, GRID_LEVELS, unit)
        ks = range(1, GRID_LEVELS + 1)
        return {"grid": {
            "step_usd": GRID_STEP, "levels": GRID_LEVELS,
            "level_units": unit, "center_usd": GRID_CENTER,
            "level_units_dynamic": _dyn_alloc_on(),
            # the risk day the dynamic size is held for (None = not held)
            "level_units_day": self._dyn_level_day if _dyn_alloc_on() else None,
            "order_volume_units": self._order_volume(unit),
            "take_profit_usd": TAKE_PROFIT_EFFECTIVE,
            "first_offset_usd": GRID_STEP - _shift(),
            "short": _short_on(),
            "direction": GRID_DIRECTION,
            "max_position_units": MAX_POSITION_UNITS,
            "max_short_units": MAX_SHORT_EFFECTIVE if GRID_SHORT else 0.0,
            "pos_units_signed": round(pos, 6),
            # per-level fills of the current position (waterfall, level 1 first)
            "long_fills": [round(v, 4) for v in long_f],
            "short_fills": [round(v, 4) for v in short_f] if GRID_SHORT else [],
            # the static level geometry: entry of unit #k and its take-profit
            "long_entries": [_lvl(k, -1) for k in ks] if _long_on() else [],
            "long_exits": [_tp_lvl(k, -1) for k in ks] if _long_on() else [],
            "short_entries": [_lvl(k, 1) for k in ks] if _short_on() else [],
            "short_exits": [_tp_lvl(k, 1) for k in ks] if _short_on() else [],
            "level_lots": GRID_LEVEL_LOTS,
            "min_step_spreads": MIN_STEP_SPREADS,
            "entries_held_by_spread": self._step_ok is False,
        }}


def main() -> None:
    GridBot().run()


if __name__ == "__main__":
    raise SystemExit("this is the atjte library's strategy type, not a runnable copy — a "
                     "project runs its folder: python -m atjte bot <project>/strategies/grid_bot")
