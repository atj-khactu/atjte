"""GRID-FUTURES strategy — the GRID bot whose center follows a dated future's
fair basis (cost of carry × days to expiry), re-set once a day.

The grid itself is ``strategies/grid_bot`` (:mod:`atjte.strategy_types.arb.
grid_bot`), unchanged: levels every ``GRID_STEP`` of spread on both
sides of the center, sized off the venue's signed position, exits one
take-profit from their entry. What differs is the CENTER. A dated future
(``MGC/USD:USD-261229`` at Interactive Brokers) does not trade at the CFD's
spot price: it carries the financing to expiry, so its spread over the spot
CFD is structurally

    fair basis = reference price × CARRY_ANNUAL_PCT / 100 × days / 365

with ``days`` the calendar days to the DELIVERY date — when the basis
reaches spot: the first delivery day of the contract's delivery month for a
physically delivered future (``CONVERGENCE_DATE`` overrides; see
:mod:`atjte.engines.common.delivery`), not its last trade date. GC trades as
spot from its delivery month on, weeks before its last trade date; 1OZ
stops trading before its delivery month and keeps a few days of carry to
the end. That basis melts by one day's carry (the yearly rate / 365) every
day. A static ``GRID_CENTER`` would have the grid drift out of the market;
here the center is

    center = GRID_CENTER + fair basis

recomputed at startup and then ONCE A DAY at ``CARRY_UPDATE_UTC`` (never
tick by tick: the levels stay put between updates, so the book is not
re-priced by the reference wandering, only by the calendar). The reference
price is the MT5 mid the engine quotes off (``ref_mid``, hedge-ratio
scaled) at the moment of the update. Until a first reference exists nothing
is quoted — a grid around an unknown center is not a grid.

Inside ``CARRY_LAST_ENTRY_DTE`` days of the last trade date no NEW entry rests (exits keep
quoting until flat), so a position is never carried into the contract's
last days by a resting quote.

The heartbeat's ``grid`` block is the grid bot's (the dashboard draws the
levels from it) with the live center, plus a ``carry`` block: the reference,
DTE, the basis and when the next update is due.

    python -m atjte bot <project>/strategies/grid_futures_bot
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

# The grid bot binds the strategy folder (its settings) and checks the grid
# geometry; this module adds the carry on top.
from atjte.engines.common.grid_model import DesiredOrder                             # noqa: E402
from atjte.engines.common.delivery import first_delivery_day                        # noqa: E402
from atjte.engines.arb.arb_bot import (                                              # noqa: E402
    EXCHANGE_ID, STATE_FILE, SYMBOL_VENUE, UNIT_LABEL, _log,
)
from atjte.strategy_types.arb.grid_bot import grid_bot as _grid                     # noqa: E402
from atjte.strategy_types.arb.grid_bot.grid_bot import GridBot                      # noqa: E402
import strategy_settings as _S                                                       # noqa: E402

#: calendar days a CARRY_ANNUAL_PCT spreads over (DTE counts calendar days)
DAYS_PER_YEAR = 365.0
#: cost of carry, % of the reference price PER YEAR (positive = contango:
#: the future above spot; negative = backwardation). A file from before the
#: yearly rate says CARRY_DAILY_PCT (% per day): read as that × 365, unless
#: CARRY_ANNUAL_PCT is set too (it wins)
def annual_pct(settings) -> object:
    """``CARRY_ANNUAL_PCT``, else a legacy ``CARRY_DAILY_PCT`` × 365, else
    None (as written: :func:`_check_settings` judges it)."""
    annual = getattr(settings, "CARRY_ANNUAL_PCT", None)
    daily = getattr(settings, "CARRY_DAILY_PCT", None)
    if (annual is None and isinstance(daily, (int, float))
            and not isinstance(daily, bool)):
        return round(daily * DAYS_PER_YEAR, 9)
    return annual


CARRY_ANNUAL_PCT = annual_pct(_S)
#: the contract's last trade date, "YYYY-MM-DD"; None = the venue market's
#: own expiry (a CCXT dated future carries it — the IBKR gateway's do)
CARRY_EXPIRY = getattr(_S, "CARRY_EXPIRY", None)
#: the day the basis reaches spot, "YYYY-MM-DD" — what the carry's days
#: count to. None = the first delivery day of the contract's delivery month
#: (the IBKR gateway's markets carry it: a physically delivered future
#: trades as spot from then on, before its last trade date for GC, after it
#: for 1OZ), else — a market with no delivery month — the expiry
#: (a file from before 2026-11-16 says CARRY_DELIVERY: read the same)
CONVERGENCE_DATE = getattr(_S, "CONVERGENCE_DATE", getattr(_S, "CARRY_DELIVERY", None))
#: when the center is recomputed, once a day: "HH:MM" = UTC wall clock, or
#: "HH:MM Area/City" = that zone's (daylight saving followed), e.g.
#: "23:05 Europe/Prague"
CARRY_UPDATE_UTC = getattr(_S, "CARRY_UPDATE_UTC", "00:05")
#: no new entries inside this many days of expiry (exits keep quoting)
CARRY_LAST_ENTRY_DTE = getattr(_S, "CARRY_LAST_ENTRY_DTE", 1.0)
#: how the days to delivery are counted (2026-11-24): 'calendar' = every
#: calendar day (the center steps 1 day each weeknight, 3 over the weekend);
#: 'swap' = as an MT5 broker charges swap — Wednesday -> Thursday counts 3,
#: Saturday and Sunday 0 (so Friday -> Monday counts 1), every other night 1.
#: Seven a week either way: the yearly rate is unchanged, only WHEN the
#: center steps moves (onto the hedge's own swap days)
CARRY_DAY_COUNT = str(getattr(_S, "CARRY_DAY_COUNT", "calendar") or "calendar").strip().lower()
DAY_COUNTS = ("calendar", "swap")


def _check_settings() -> None:
    def num(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    if not num(CARRY_ANNUAL_PCT):
        raise RuntimeError(f"CARRY_ANNUAL_PCT must be a number (% of the reference price per "
                           f"year; 0 = no carry) — got {CARRY_ANNUAL_PCT!r}")
    if CARRY_EXPIRY is not None:
        try:
            parse_expiry(CARRY_EXPIRY)
        except ValueError as e:
            raise RuntimeError(f"CARRY_EXPIRY must be None (the venue's expiry) or "
                               f"'YYYY-MM-DD' — got {CARRY_EXPIRY!r} ({e})") from None
    if CONVERGENCE_DATE is not None:
        try:
            parse_day_start(CONVERGENCE_DATE)
        except ValueError as e:
            raise RuntimeError(f"CONVERGENCE_DATE must be None (the contract's first delivery "
                               f"day) or 'YYYY-MM-DD' — got {CONVERGENCE_DATE!r} ({e})") from None
    try:
        parse_update(CARRY_UPDATE_UTC)
    except ValueError as e:
        raise RuntimeError(f"CARRY_UPDATE_UTC must be 'HH:MM' (UTC) or 'HH:MM Area/City' "
                           f"(e.g. '23:05 Europe/Prague') — got {CARRY_UPDATE_UTC!r} ({e})") from None
    if CARRY_DAY_COUNT not in DAY_COUNTS:
        raise RuntimeError(f"CARRY_DAY_COUNT must be one of {', '.join(DAY_COUNTS)} — got "
                           f"{CARRY_DAY_COUNT!r}")
    if not (num(CARRY_LAST_ENTRY_DTE) and CARRY_LAST_ENTRY_DTE >= 0):
        raise RuntimeError(f"CARRY_LAST_ENTRY_DTE must be a number >= 0 (days) — got "
                           f"{CARRY_LAST_ENTRY_DTE!r}")


# ── the pure parts (unit-tested) ─────────────────────────────────────────────
def parse_expiry(s: str) -> datetime:
    """``'YYYY-MM-DD'`` -> that date's end (UTC midnight AFTER it: the
    contract still trades on its last trade date)."""
    d = date.fromisoformat(str(s).strip())
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)


def parse_day_start(s) -> datetime:
    """``'YYYY-MM-DD'`` (or ``'YYYYMMDD'``) -> that date's START, UTC: the
    basis is spot from the first delivery day on."""
    t = str(s).strip()
    d = (date.fromisoformat(t) if "-" in t else
         date(int(t[:4]), int(t[4:6]), int(t[6:8])) if len(t) == 8 and t.isdigit() else None)
    if d is None:
        raise ValueError("expected YYYY-MM-DD")
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def parse_hhmm(s: str) -> tuple[int, int]:
    h, _, m = str(s).strip().partition(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("hour 0..23, minute 0..59")
    return h, m


def days_to_expiry(now: datetime, expiry: datetime) -> float:
    """Calendar days from ``now`` to ``expiry`` (fractional), never below 0."""
    return max((expiry - now).total_seconds() / 86400.0, 0.0)


#: the swap day count: how many days the night AFTER each weekday carries
#: (Monday = 0): Wednesday's triple, nothing for Saturday / Sunday
SWAP_NIGHT_WEIGHT = (1.0, 1.0, 3.0, 1.0, 1.0, 0.0, 0.0)


def swap_days(now: datetime, until: datetime) -> float:
    """The nights of carry from ``now`` to ``until`` counted as swap is
    charged: every night from tonight to the eve of ``until`` (UTC dates),
    each weighing :data:`SWAP_NIGHT_WEIGHT` of the day it leaves. Whole
    nights only — the center is set once a day, and a step must be exactly
    one night's weight (3 on Wednesday, none on the weekend). 0 from the
    day of ``until`` on."""
    d = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    end = datetime(until.year, until.month, until.day, tzinfo=timezone.utc)
    total = 0.0
    while d < end:
        total += SWAP_NIGHT_WEIGHT[d.weekday()]
        d += timedelta(days=1)
    return total


def carry_days(now: datetime, until: datetime, count: str = "calendar") -> float:
    """Days of carry from ``now`` to ``until``: calendar days, or swap days
    (:func:`swap_days`)."""
    return swap_days(now, until) if count == "swap" else days_to_expiry(now, until)


def fair_center(ref_price: float, carry_annual_pct: float, dte: float,
                offset: float = 0.0) -> float:
    """``offset + ref × carry%/100 × DTE / 365`` (USD per unit of spread)."""
    return round(offset + ref_price * carry_annual_pct / 100.0 * dte / DAYS_PER_YEAR,
                 6) + 0.0


def parse_update(s: str):
    """``CARRY_UPDATE_UTC``: ``"HH:MM"`` (UTC) or ``"HH:MM Area/City"`` (that
    zone's wall clock, daylight saving followed) -> ``(h, m, zone or None)``."""
    hhmm, _, zone = str(s).strip().partition(" ")
    h, m = parse_hhmm(hhmm)
    zone = zone.strip()
    if not zone or zone.upper() == "UTC":
        return h, m, None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return h, m, ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown timezone {zone!r}") from e


def _update_label() -> str:
    """CARRY_UPDATE_UTC as a person reads it: "00:05 UTC", "23:05 Europe/Prague"."""
    _h, _m, zone = parse_update(CARRY_UPDATE_UTC)
    return f"{CARRY_UPDATE_UTC} UTC" if zone is None else str(CARRY_UPDATE_UTC).strip()


def next_update(now: datetime, hhmm: str) -> datetime:
    """The first ``hhmm`` strictly after ``now``, in UTC: UTC wall clock for
    ``"HH:MM"``, the zone's for ``"HH:MM Area/City"`` (``"23:05 Europe/Prague"``
    is 21:05 UTC in summer, 22:05 UTC in winter)."""
    h, m, zone = parse_update(hhmm)
    if zone is None:
        t = now.astimezone(timezone.utc).replace(hour=h, minute=m, second=0, microsecond=0)
        return t if t > now else t + timedelta(days=1)
    local = now.astimezone(zone)
    for add in (0, 1, 2):          # built per calendar day, so a DST change is followed
        d = (local + timedelta(days=add)).date()
        t = datetime(d.year, d.month, d.day, h, m, tzinfo=zone)
        if t > now:
            return t.astimezone(timezone.utc)
    raise ValueError(f"no next update after {now} for {hhmm!r}")


def saved_center(state: object, now: datetime, delivery: str, *, annual_pct, offset,
                 day_count: str, update_utc: str) -> Optional[dict]:
    """The center a previous run of this bot set and that is still in force
    (2026-11-25): its ``carry`` block from ``bot_state.json``, when its next
    update is still ahead and it was set under the same carry settings
    (rate, offset, day count, update time, delivery date). A restart keeps
    the day's center instead of re-centering on the price of the moment —
    the units already held were bought on that grid. None = compute anew."""
    c = state.get("carry") if isinstance(state, dict) else None
    if not isinstance(c, dict):
        return None
    try:
        center, ref, dte = float(c["center_usd"]), float(c["ref_price"]), float(c["dte_at_update"])
        t = datetime.fromisoformat(c["updated_utc"])
        nxt = datetime.fromisoformat(c["next_update_utc"])
    except (KeyError, TypeError, ValueError):
        return None
    if t.tzinfo is None or nxt.tzinfo is None or not (t <= now < nxt):
        return None
    same = (c.get("annual_pct") == annual_pct and c.get("offset_usd") == offset
            and str(c.get("day_count") or "calendar") == day_count
            and c.get("update_utc") == update_utc and c.get("delivery_utc") == delivery)
    if not same:
        return None
    return {"center": center, "ref": ref, "dte": dte, "t": t, "next": nxt}


def _read_saved_state() -> object:
    """The previous run's ``bot_state.json``, read at import — before this
    run's first heartbeat overwrites it. None when absent or unreadable."""
    import json
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_SAVED_STATE = _read_saved_state()


_check_settings()


class GridFuturesBot(GridBot):
    STRATEGY_KEY = "grid_futures"
    STRATEGY_LABEL = "grid futures bot"
    #: spot and futures are separate types (2026-12-01): this one trades a
    #: perpetual or a dated future only (CrossExchangeEngine._check_market_kind)
    MARKET_ONLY = "futures"
    MARKET_ALT_TYPE = "grid_futures_spot"

    #: the live center (None until the first reference price), and its parts
    center: Optional[float] = None
    _center_ref: Optional[float] = None
    _center_dte: Optional[float] = None
    _center_t: Optional[datetime] = None
    _center_next: Optional[datetime] = None
    _expiry_cached: Optional[datetime] = None
    _delivery_cached: Optional[tuple[datetime, str]] = None

    # ── the calendar ─────────────────────────────────────────────────────────
    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _delivery_date(self) -> Optional[datetime]:
        """The engine's close-before-delivery date: the carry's own
        (``CONVERGENCE_DATE``, else the first delivery day, else the expiry)."""
        try:
            return self._delivery()[0]
        except Exception:                                   # noqa: BLE001
            return None

    def _expiry(self) -> datetime:
        """The contract's last trade date: ``CARRY_EXPIRY``, else the venue
        market's ``expiry`` (a dated CCXT future / the IBKR gateway's markets).
        Raises when neither says — a carry grid without a date is nothing."""
        if self._expiry_cached is not None:
            return self._expiry_cached
        if CARRY_EXPIRY is not None:
            self._expiry_cached = parse_expiry(CARRY_EXPIRY)
            return self._expiry_cached
        m = self.venue.exchange.market(self.venue.symbol)
        ms = m.get("expiry")
        if not ms:
            raise RuntimeError(f"{self.venue.symbol} carries no expiry on {self.venue.exchange_id} "
                               f"(not a dated future?) — set CARRY_EXPIRY = 'YYYY-MM-DD'")
        # the contract trades through its last trade date: DTE counts to its end
        d = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).date()
        self._expiry_cached = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)
        return self._expiry_cached

    def _dte(self, now: Optional[datetime] = None) -> float:
        """Days to the END of trading (the last trade date): the entry
        cutoff and the expired check."""
        return days_to_expiry(now or self._now(), self._expiry())

    def _delivery(self) -> tuple[datetime, str]:
        """``(when the basis reaches spot, where that came from)``:
        ``CONVERGENCE_DATE``; else the market's first delivery day (the IBKR
        gateway's ``info.firstDeliveryDate``, or its ``contractMonth``);
        else the expiry — a future with no delivery month settles at it."""
        if self._delivery_cached is not None:
            return self._delivery_cached
        if CONVERGENCE_DATE is not None:
            self._delivery_cached = (parse_day_start(CONVERGENCE_DATE), "CONVERGENCE_DATE")
            return self._delivery_cached
        info = (self.venue.exchange.market(self.venue.symbol) or {}).get("info") or {}
        first = info.get("firstDeliveryDate")
        if not first and info.get("contractMonth"):
            d = first_delivery_day(info["contractMonth"])
            first = d.strftime("%Y%m%d") if d else None
        if first:
            self._delivery_cached = (parse_day_start(first),
                                     f"first delivery day of {info.get('contractMonth') or '?'}")
        elif "conId" in info:
            # an IBKR market from a gateway that predates delivery dates: its
            # contracts HAVE a delivery month, so the expiry would be wrong
            raise RuntimeError(f"{self.venue.symbol}: the IBKR gateway lists no delivery month "
                               f"for it — restart the gateway (it publishes them since "
                               f"0.1.4), or set CONVERGENCE_DATE = 'YYYY-MM-DD'")
        else:
            self._delivery_cached = (self._expiry(), "the expiry (no delivery month)")
        return self._delivery_cached

    def _carry_days(self, now: Optional[datetime] = None) -> float:
        """Days the carry still has to run: to the delivery date, counted
        as ``CARRY_DAY_COUNT`` says."""
        return carry_days(now or self._now(), self._delivery()[0], CARRY_DAY_COUNT)

    # ── the center ───────────────────────────────────────────────────────────
    def _refresh_center(self, now: Optional[datetime] = None) -> bool:
        """Recompute the center at startup and once the daily update time
        has passed; keep it otherwise. False while no reference price exists
        yet (nothing to center on)."""
        now = now or self._now()
        if self.center is not None and self._center_next is not None and now < self._center_next:
            return True
        if self.center is None and self._restore_center(now):
            return True
        ref = self.ref_mid
        if ref is None or ref <= 0:
            return self.center is not None      # keep yesterday's until a price shows
        dte = self._carry_days(now)
        new = fair_center(float(ref), float(CARRY_ANNUAL_PCT), dte, _grid.GRID_CENTER)
        old = self.center
        self.center, self._center_ref, self._center_dte = new, float(ref), dte
        self._center_t, self._center_next = now, next_update(now, CARRY_UPDATE_UTC)
        _log(f"carry: center {new:+.4f} USD/{UNIT_LABEL} = {_grid.GRID_CENTER:+g} offset + "
             f"{float(ref):.2f} ref x {CARRY_ANNUAL_PCT:g}%/yr x {dte:.2f}/365 "
             f"{'swap ' if CARRY_DAY_COUNT == 'swap' else ''}days to delivery"
             + ("" if old is None else f" (was {old:+.4f})")
             + f"; next update {self._center_next.strftime('%Y-%m-%d %H:%M')} UTC")
        return True

    def _restore_center(self, now: datetime) -> bool:
        """At startup: take the previous run's center while its day is not
        over (:func:`saved_center`). True = restored."""
        try:
            delivery = self._delivery()[0].date().isoformat()
        except Exception:                                   # noqa: BLE001
            return False
        got = saved_center(_SAVED_STATE, now, delivery, annual_pct=CARRY_ANNUAL_PCT,
                           offset=_grid.GRID_CENTER, day_count=CARRY_DAY_COUNT,
                           update_utc=CARRY_UPDATE_UTC)
        if got is None:
            return False
        self.center, self._center_ref, self._center_dte = got["center"], got["ref"], got["dte"]
        self._center_t, self._center_next = got["t"], got["next"]
        _log(f"carry: center {self.center:+.4f} USD/{UNIT_LABEL} KEPT from the previous run "
             f"(set {got['t'].strftime('%Y-%m-%d %H:%M')} UTC on {got['ref']:.2f} ref x "
             f"{got['dte']:.2f} days; the day's center, not the price of this restart); "
             f"next update {got['next'].strftime('%Y-%m-%d %H:%M')} UTC")
        return True

    # ── startup ──────────────────────────────────────────────────────────────
    def _venue_ready(self) -> None:
        # the expiry may be the venue market's own: read once the markets
        # are loaded (the banner runs before any connection)
        super()._venue_ready()
        exp = self._expiry()
        dte = self._dte()
        dlv, dlv_from = self._delivery()
        _log(f"carry: the grid center follows the fair basis — ref x {CARRY_ANNUAL_PCT:g}%/yr "
             f"x days to delivery/365 (+ {_grid.GRID_CENTER:+g} offset), recomputed daily at "
             f"{_update_label()}; the basis reaches spot on {dlv.date()} ({dlv_from}), "
             f"{self._carry_days():.1f} days away; trading ends {(exp - timedelta(days=1)).date()} "
             f"({'CARRY_EXPIRY' if CARRY_EXPIRY is not None else 'the venue market'}), "
             f"{dte:.1f} days away; no new entries inside {CARRY_LAST_ENTRY_DTE:g} day(s) of it")
        if dte <= 0:
            raise RuntimeError(f"{self.venue.symbol} has expired ({(exp - timedelta(days=1)).date()})"
                               f" — roll the project to the next contract")

    # ── quoting logic ────────────────────────────────────────────────────────
    def _target_orders(self) -> list[DesiredOrder]:
        if not self._refresh_center():
            return []                           # no reference price yet: quote nothing
        orders = self._grid_orders(self.center)
        if self._dte() < CARRY_LAST_ENTRY_DTE:
            orders = [o for o in orders if o.purpose == "exit"]
        return orders

    # ── monitoring ───────────────────────────────────────────────────────────
    def _lvl(self, k: int, sign: int) -> float:
        return round((self.center or 0.0)
                     + sign * (_grid.GRID_STEP * k - _grid._shift()), 8) + 0.0

    def _tp_lvl(self, k: int, sign: int) -> float:
        return round((self.center or 0.0)
                     + sign * (_grid.GRID_STEP * k - _grid._shift()
                               - _grid.TAKE_PROFIT_EFFECTIVE), 8) + 0.0

    def _extra_state(self) -> dict:
        st = super()._extra_state()
        g = st["grid"]
        ks = range(1, _grid.GRID_LEVELS + 1)
        g["center_usd"] = self.center
        g["long_entries"] = [self._lvl(k, -1) for k in ks] if _grid._long_on() else []
        g["long_exits"] = [self._tp_lvl(k, -1) for k in ks] if _grid._long_on() else []
        g["short_entries"] = [self._lvl(k, 1) for k in ks] if _grid._short_on() else []
        g["short_exits"] = [self._tp_lvl(k, 1) for k in ks] if _grid._short_on() else []
        try:
            dte = self._dte()
        except Exception:                                   # noqa: BLE001
            dte = None
        try:
            dlv, dlv_from = self._delivery()
            carry_days = self._carry_days()
        except Exception:                                   # noqa: BLE001
            dlv, dlv_from, carry_days = None, None, None
        st["carry"] = {
            "annual_pct": CARRY_ANNUAL_PCT,
            "daily_pct": CARRY_ANNUAL_PCT / DAYS_PER_YEAR, "offset_usd": _grid.GRID_CENTER,
            "day_count": CARRY_DAY_COUNT,
            "center_usd": self.center, "ref_price": self._center_ref,
            # days to DELIVERY at the update (what the center used); dte_now
            # is to the last trade date (the entry cutoff)
            "dte_at_update": self._center_dte, "dte_now": dte,
            "delivery_utc": dlv.date().isoformat() if dlv else None,
            "delivery_from": dlv_from, "carry_days_now": carry_days,
            "basis_usd": (None if self.center is None
                          else round(self.center - _grid.GRID_CENTER, 6)),
            "updated_utc": self._center_t.isoformat(timespec="seconds") if self._center_t else None,
            "next_update_utc": (self._center_next.isoformat(timespec="seconds")
                                if self._center_next else None),
            "update_utc": CARRY_UPDATE_UTC, "last_entry_dte": CARRY_LAST_ENTRY_DTE,
            "entries_off": bool(dte is not None and dte < CARRY_LAST_ENTRY_DTE),
        }
        return st


def main() -> None:
    GridFuturesBot().run()


if __name__ == "__main__":
    raise SystemExit("this is the atjte library's strategy type, not a runnable copy — a "
                     "project runs its folder: python -m atjte bot "
                     "<project>/strategies/grid_futures_bot")
