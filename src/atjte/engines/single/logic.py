"""The single-exchange engine's PURE decisions (unit-tested, no I/O):

- :func:`clamp` — the engine's risk limits applied to the orders a strategy
  wants: the position caps (counting EVERY resting order of a side as if it
  all filled), close-only, the venue minimum;
- :func:`diff` — what to place, amend and cancel to turn the resting book
  into the wanted one, keyed by the strategy's order keys;
- :func:`marketable` — on a MARKET-order venue (MT5), whether a wanted
  order fires now;
- :class:`DayBook` — the risk day's mark-to-market PnL and traded notional.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Optional

EPS = 1e-9


@dataclass(frozen=True)
class Quote:
    """One order a strategy wants resting: ``price`` an absolute limit price,
    ``size`` in base units. ``purpose`` 'exit' says the strategy means it to
    reduce the position (it is the order close-only keeps). ``leg`` names
    the market: "" the strategy's own (the project's SYMBOL_VENUE), else one
    of its extra legs (:meth:`SingleExchangeEngine.extra_legs`). ``ioc``: a
    taker order sent once (see :attr:`ioc`), never rested."""
    key: str
    side: str                  # 'buy' | 'sell'
    price: float
    size: float
    purpose: str = "entry"     # 'entry' | 'exit'
    post_only: bool = True
    leg: str = ""
    #: sent ONCE as an immediate-or-cancel limit (a taker order: it takes
    #: what the book holds at ``price`` or better, the rest is cancelled at
    #: once) instead of resting; the market then waits for its fill
    #: (:class:`atjte.engines.single.single_engine.IocTracker`)
    ioc: bool = False


@dataclass
class Live:
    """One order of this bot resting at the venue."""
    key: str
    side: str
    price: float
    size: float                # what is still open (base units)
    order_id: str
    purpose: str = "entry"
    placed_ts: float = 0.0
    filled: float = 0.0


def check_quote(q) -> Optional[str]:
    """Why *q* is not a usable order (None = it is)."""
    if not isinstance(q, Quote):
        return f"{type(q).__name__} is not a Quote (build it with self.quote(...))"
    if q.side not in ("buy", "sell"):
        return f"{q.key}: side {q.side!r} is not 'buy' or 'sell'"
    if q.purpose not in ("entry", "exit"):
        return f"{q.key}: purpose {q.purpose!r} is not 'entry' or 'exit'"
    for name, v in (("price", q.price), ("size", q.size)):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not v == v or v <= 0:
            return f"{q.key}: {name} {v!r} must be a number > 0"
    return None


def clamp(quotes: list[Quote], pos: float, *, max_long: Optional[float],
          max_short: Optional[float], close_only: bool = False,
          min_size: float = 0.0) -> tuple[list[Quote], list[str]]:
    """*quotes* trimmed to the limits, in their order, and what was cut.

    All buys together may add at most ``max_long - pos`` (all sells at most
    ``max_short + pos``): every resting order of a side could fill, so a
    cap counts them all. Close-only: buys only while short, sells only
    while long, together at most the position. A trimmed order below
    ``min_size`` is dropped."""
    room = {"buy": float("inf"), "sell": float("inf")}
    if max_long is not None:
        room["buy"] = max(0.0, float(max_long) - pos)
    if max_short is not None:
        room["sell"] = max(0.0, float(max_short) + pos)
    if close_only:
        room["buy"] = min(room["buy"], max(0.0, -pos))
        room["sell"] = min(room["sell"], max(0.0, pos))
    out, notes = [], []
    for q in quotes:
        size = min(q.size, room[q.side])
        if size < q.size - EPS:
            why = "close-only" if close_only else ("long cap" if q.side == "buy" else "short cap")
            notes.append(f"{q.key}: {q.size:g} -> {size:g} ({why})")
        if size < max(min_size, EPS):
            continue
        room[q.side] -= size
        out.append(replace(q, size=size))
    return out, notes


def diff(wanted: list[Quote], live: dict[str, Live], *, price_tol: float = 0.0,
         size_tol: float = EPS, price_tol_bps: float = 0.0,
         ) -> tuple[list[Quote], list[tuple[Live, Quote]], list[Live]]:
    """``(place, amend, cancel)``. Same key, same side: amended when the
    price moved more than ``price_tol`` (price points) and more than
    ``price_tol_bps`` of the resting price, or the size changed; another side:
    cancelled and placed anew. A live key not wanted is cancelled."""
    place, amend, cancel = [], [], []
    want = {}
    for q in wanted:
        want.setdefault(q.key, q)          # a duplicate key: the first wins
    for key, lv in live.items():
        q = want.get(key)
        if q is None:
            cancel.append(lv)
        elif q.side != lv.side:
            cancel.append(lv)
            place.append(q)
        elif (abs(q.price - lv.price) > max(price_tol, abs(lv.price) * price_tol_bps / 1e4) + EPS
              or abs(q.size - lv.size) > size_tol):
            amend.append((lv, q))
    for key, q in want.items():
        if key not in live:
            place.append(q)
    return place, amend, cancel


def marketable(q: Quote, bid: Optional[float], ask: Optional[float]) -> bool:
    """On a venue that takes MARKET orders only (an MT5 symbol), a wanted
    order is not rested: it fires as one market order once the touch is at
    its price or better — a buy when the ask is at or below it, a sell when
    the bid is at or above it. So a limit through the touch fires at once
    and one away from it waits for the market to come to it."""
    if q.side == "buy":
        return ask is not None and ask > 0 and ask <= q.price + EPS
    return bid is not None and bid > 0 and bid >= q.price - EPS


@dataclass
class DayBook:
    """The risk day: its start position and mid, the fills since, the fees.

    PnL (quote currency) = cash flow of the day's fills − fees + position now
    × mid now − position at the start × mid at the start: the mark-to-market
    change of everything this bot traded or held over the day."""
    day: str
    pos0: float = 0.0
    mid0: Optional[float] = None
    cash: float = 0.0
    fees: float = 0.0
    notional: float = 0.0
    fills: int = 0
    halted: Optional[str] = None
    seen: list = field(default_factory=list)
    #: MAX_DAILY_DRAWDOWN_USD: the day's high PnL (held, not a blip) and the
    #: day's capital (quote ccy) a '1%' limit is a share of
    peak: Optional[float] = None
    capital: Optional[float] = None

    def fill(self, side: str, units: float, price: float, fee: float = 0.0) -> None:
        sign = 1.0 if side == "buy" else -1.0
        self.cash -= sign * units * price
        self.fees += fee
        self.notional += abs(units * price)
        self.fills += 1

    def pnl(self, pos: float, mid: Optional[float]) -> Optional[float]:
        if mid is None or self.mid0 is None:
            return None
        return self.cash - self.fees + pos * mid - self.pos0 * self.mid0

    def to_dict(self) -> dict:
        return {"day": self.day, "pos0": self.pos0, "mid0": self.mid0, "cash": self.cash,
                "fees": self.fees, "notional": self.notional, "fills": self.fills,
                "halted": self.halted, "peak": self.peak, "capital": self.capital}

    @classmethod
    def from_dict(cls, d: dict) -> "DayBook":
        return cls(day=str(d.get("day") or ""), pos0=float(d.get("pos0") or 0.0),
                   mid0=d.get("mid0"), cash=float(d.get("cash") or 0.0),
                   fees=float(d.get("fees") or 0.0), notional=float(d.get("notional") or 0.0),
                   fills=int(d.get("fills") or 0), halted=d.get("halted"),
                   peak=d.get("peak"), capital=d.get("capital"))


def day_totals(books: list[tuple[DayBook, float, Optional[float]]]) -> tuple[Optional[float], float]:
    """``(pnl, notional)`` of several markets' risk days together, from
    ``(book, position, mid)`` each: the PnL is None while any market's is."""
    pnl: Optional[float] = 0.0
    notional = 0.0
    for book, pos, mid in books:
        p = book.pnl(pos, mid)
        pnl = None if (pnl is None or p is None) else pnl + p
        notional += book.notional
    return pnl, notional


def drawdown_limit(setting, capital: Optional[float]) -> Optional[float]:
    """MAX_DAILY_DRAWDOWN_USD in the quote currency: a number as it is, or
    ``'1%'`` of the day's *capital* (None while that is unknown, or off)."""
    if setting is None or setting == "" or setting is False:
        return None
    text = str(setting).strip()
    if text.endswith("%"):
        pct = float(text[:-1])
        return None if not capital or pct <= 0 else capital * pct / 100.0
    v = float(text)
    return v if v > 0 else None


def limit_reasons(book: DayBook, pnl: Optional[float], *, max_loss: Optional[float],
                  max_volume: Optional[float], volume: Optional[float] = None) -> list[str]:
    """Why the day's limits stop new entries (empty = they do not).
    *volume*: the traded notional to check (default the book's own)."""
    out = []
    if max_loss is not None and pnl is not None and pnl <= -abs(float(max_loss)):
        out.append(f"daily loss {pnl:,.2f} reached MAX_DAILY_LOSS_USD {max_loss:,.2f}")
    notional = book.notional if volume is None else volume
    if max_volume is not None and notional >= float(max_volume):
        out.append(f"daily volume {notional:,.0f} reached MAX_DAILY_VOLUME_USD "
                   f"{max_volume:,.0f}")
    return out
