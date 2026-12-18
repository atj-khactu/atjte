"""Grid (futures hedge) — the sample Cross-Exchange grid hedged on a dated
FUTURE at Interactive Brokers (MES) instead of an MT5 CFD (US500).

The grid is the library's (``atjte.engines.common.grid_model.grid_two_sided``,
the grid bot's own, unit-tested): levels every GRID_STEP of spread on both
sides of the centre, the long side buying level #k at centre − first offset
− step·(k−1) and closing it GRID_TAKE_PROFIT above its entry, the short side
the mirror; the whole set a pure function of the SIGNED venue position, so
exits follow what the account holds and the bot's quotes never cross.

What differs is the reference. The hedge leg is MES (CME micro E-mini
S&P 500, $5 an index point, cash-settled), so the spread is

    spread = XYZ-SP500 price − MES price

and MES trades above the index by its cost of carry, which melts to 0 at
expiry. The centre is therefore

    centre = GRID_CENTER − reference × CARRY_ANNUAL_PCT / 100 × days / 365

(days to CARRY_EXPIRY), set at the start and once a day at CARRY_UPDATE_UTC
from the hedge's mid at that moment — never tick by tick, so the levels stay
put between updates. Until a first MES price nothing is quoted. In the last
CARRY_LAST_ENTRY_DTE days only exits rest. The hedge never rolls: flatten,
switch the contract (the IBKR gateway's hedge symbol, and this strategy's
hedge symbol and CARRY_EXPIRY), restart.

Everything else — the immediate hedge of each fill in MES contracts, the
reconciler, sessions, margin gates, the daily loss limit — is the arb
engine's. One MES contract is 5 index units: GRID_LEVEL_UNITS and the caps
should be multiples of 5, or the engine leaves the remainder unhedged up to
its hedge threshold (one contract).

The hedge leg is an IBKR gateway's HEDGE side (``atjte.gateways.ibkr.hedge``)
on the same machine as IB Gateway, logged in live. Its gateway.json lists the
contract; the name defaults to symbol + expiry, ``MES202703``::

    "hedge": {"listen_port": 5662, "account": "main", "fill_timeout_s": 10,
              "symbols": [{"sec_type": "FUT", "symbol": "MES", "exchange": "CME",
                           "expiry": "202703"}],
              "quote_source": {"gateway": "db_cme", "symbols": {"MES202703": "MESH7"}}}

``quote_source`` prices MES from the Databento gateway (CME Globex) instead
of IB market data; leave it out when the IB account has the CME feed. The
project points its hedge client at that listener::

    MT5_CLIENT = 'atjte.clients.gateway.IbkrHedgeGatewayClient'
    MT5_CLIENT_OPTIONS = {'gateway_port': 5662}
    SYMBOL_MT5 = 'MES202703'
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

from atjte.engines.common.grid_model import grid_two_sided
from atjte.sdk.cross_exchange import CrossExchangeBot, setting

GRID_STEP = float(setting("GRID_STEP"))
GRID_LEVELS = int(setting("GRID_LEVELS"))
GRID_FIRST_OFFSET = setting("GRID_FIRST_OFFSET")
GRID_TAKE_PROFIT = setting("GRID_TAKE_PROFIT")
GRID_CENTER = float(setting("GRID_CENTER") or 0.0)
GRID_DIRECTION = str(setting("GRID_DIRECTION") or "both")
CARRY_ANNUAL_PCT = float(setting("CARRY_ANNUAL_PCT") or 0.0)
CARRY_EXPIRY = str(setting("CARRY_EXPIRY"))
CARRY_UPDATE_UTC = str(setting("CARRY_UPDATE_UTC") or "00:05")
CARRY_LAST_ENTRY_DTE = float(setting("CARRY_LAST_ENTRY_DTE") or 0.0)
LEVEL_UNITS = float(setting("GRID_LEVEL_UNITS"))
MAX_LONG = float(setting("MAX_POSITION_UNITS"))
MAX_SHORT = float(setting("MAX_SHORT_UNITS"))

#: the hour of the settlement on the expiry day: MES settles to the Special
#: Opening Quotation, 09:30 New York (13:30 / 14:30 UTC); 14:30 UTC is late
#: enough for both, and an hour of carry is a rounding error
EXPIRY_UTC_HOUR = 14


def expiry_moment(text: str) -> datetime:
    d = date.fromisoformat(text)
    return datetime(d.year, d.month, d.day, EXPIRY_UTC_HOUR, 30, tzinfo=timezone.utc)


def days_left(now: datetime, expiry: datetime) -> float:
    """Calendar days from *now* to *expiry*, never below 0."""
    return max((expiry - now).total_seconds() / 86400.0, 0.0)


def carry(ref: float, annual_pct: float, days: float) -> float:
    """The future's fair premium over the index, in index points."""
    return ref * annual_pct / 100.0 * days / 365.0


def fair_centre(ref: float, annual_pct: float, days: float, offset: float) -> float:
    """The grid's centre: the spread (perp − future) the two should trade at."""
    return offset - carry(ref, annual_pct, days)


def next_update(now: datetime, hhmm: str) -> datetime:
    """The next daily update after *now* (UTC ``HH:MM``)."""
    h, m = (int(x) for x in hhmm.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


class FuturesGridBot(CrossExchangeBot):
    CLIP_SETTING = "GRID_LEVEL_UNITS"

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.expiry = expiry_moment(CARRY_EXPIRY)
        self.centre: Optional[float] = None
        self.centre_ref: Optional[float] = None
        self.centre_days: Optional[float] = None
        self.centre_next: Optional[datetime] = None

    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)

    def refresh_centre(self) -> bool:
        """Set the centre at the start and once a day; False while no MES
        price exists yet (nothing to centre on)."""
        now = self.now()
        if self.centre is not None and now < self.centre_next:
            return True
        ref = self.ref_mid
        if ref is None or ref <= 0:
            return self.centre is not None        # keep yesterday's until a price shows
        days = days_left(now, self.expiry)
        old = self.centre
        self.centre = fair_centre(float(ref), CARRY_ANNUAL_PCT, days, GRID_CENTER)
        self.centre_ref, self.centre_days = float(ref), days
        self.centre_next = next_update(now, CARRY_UPDATE_UTC)
        self.log_once("centre", (
            f"grid centre {self.centre:+.2f} (offset {GRID_CENTER:+g} − carry "
            f"{carry(float(ref), CARRY_ANNUAL_PCT, days):.2f}: MES {ref:.2f} × "
            f"{CARRY_ANNUAL_PCT:g} % × {days:.1f} d / 365)"
            + (f", was {old:+.2f}" if old is not None else "")
            + f"; next update {self.centre_next:%Y-%m-%d %H:%M} UTC"))
        return True

    def entries_allowed(self) -> bool:
        return days_left(self.now(), self.expiry) > CARRY_LAST_ENTRY_DTE

    def orders(self):
        if not self.refresh_centre():
            self.log_once("wait", "no MES price yet: nothing quoted")
            return []
        out = grid_two_sided(
            self.position(), GRID_STEP, GRID_LEVELS, LEVEL_UNITS,
            min_size=self.min_order_size(), max_pos=MAX_LONG,
            short=True,
            max_short=MAX_SHORT, center=self.centre,
            take_profit=None if GRID_TAKE_PROFIT is None else float(GRID_TAKE_PROFIT),
            first_offset=None if GRID_FIRST_OFFSET is None else float(GRID_FIRST_OFFSET))
        keep = []
        for o in out:
            if o.purpose == "entry":
                if not self.entries_allowed():
                    continue
                if GRID_DIRECTION == "long only" and o.side == "sell":
                    continue
                if GRID_DIRECTION == "short only" and o.side == "buy":
                    continue
            keep.append(o)
        if not self.entries_allowed():
            self.log_once("expiry", f"{days_left(self.now(), self.expiry):.1f} days to "
                                    f"{CARRY_EXPIRY}: exits only (roll: flatten, switch the contract)")
        return keep

    def state(self):
        if self.centre is None:
            return {"warming_up": True}
        levels = [self.centre - (GRID_FIRST_OFFSET or GRID_STEP) - GRID_STEP * k
                  for k in range(GRID_LEVELS)] + \
                 [self.centre + (GRID_FIRST_OFFSET or GRID_STEP) + GRID_STEP * k
                  for k in range(GRID_LEVELS)]
        return {"centre": round(self.centre, 4), "carry_ref": self.centre_ref,
                "carry_days": round(self.centre_days or 0.0, 2),
                "carry_pct": CARRY_ANNUAL_PCT, "expiry": CARRY_EXPIRY,
                "entries": self.entries_allowed(),
                "next_update": self.centre_next.isoformat() if self.centre_next else None,
                "levels": sorted(levels)}

    def banner_lines(self):
        return [f"futures grid: {GRID_LEVELS} levels × {LEVEL_UNITS:g} units each side, "
                f"step {GRID_STEP:g}, first {GRID_FIRST_OFFSET or GRID_STEP:g}, "
                f"take-profit {GRID_TAKE_PROFIT or GRID_STEP:g}; caps {MAX_LONG:g} long / "
                f"{MAX_SHORT:g} short; centre {GRID_CENTER:+g} − carry "
                f"({CARRY_ANNUAL_PCT:g} %/yr to {CARRY_EXPIRY})"]
