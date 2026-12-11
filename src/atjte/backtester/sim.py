"""The backtest SIMULATOR: a Single-Exchange strategy's ``quotes()`` replayed
bar by bar (pure: no I/O, no strategy import; :mod:`.harness` wraps a real
template class for it).

On each bar's CLOSE the strategy sees a ticker (the close ± the half
spread, :attr:`SimConfig.half_spread_bps`) and its position, and returns
the orders that should rest. They go through the live engine's OWN rules
(:mod:`atjte.engines.single.logic`): :func:`check_quote`, rounding to the
market's tick / lot, the daily loss / volume limits (:class:`DayBook`,
:func:`limit_reasons`: reached = close-only until the next UTC day),
:func:`clamp` (the position caps counting every resting order of a side as
filled, close-only, the venue minimum). What is left rests until the next
bar, replacing whatever rested before (the engine's amend / cancel turns
the book into the wanted one the same way).

FILLS, during the NEXT bar:

- a resting (post-only) buy fills at its own price when the bar trades
  THROUGH it (``low < price``; ``fill = 'touch'``: ``low <= price``), a sell
  when ``high > price``; whole, no partials, no queue, the MAKER fee;
- a post-only order that would cross the ticker when placed is REFUSED, as
  the venue refuses it (counted in ``post_only_refused``);
- ``post_only=False`` through the ticker fills at once at the ask / bid,
  the TAKER fee;
- ``market_orders=True`` (an MT5 symbol: the engine rests nothing) fires a
  wanted order as a market order at the close's touch when
  :func:`marketable`, at most one per bar, the taker fee.

So a backtest is optimistic where a queue would have kept an order unfilled
and pessimistic where a gap would have filled it better: both are stated in
the results' ``assumptions``.

Results (:func:`metrics`) are in the market's QUOTE currency for the sizes
the strategy asked: net (realised + open, after fees), gross, fees, the
round trips matched first-in first-out, win rate, max drawdown, Sharpe on
daily equity changes (365 days a year), exposure and turnover.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from atjte.engines.single.logic import (DayBook, Quote, check_quote, clamp, limit_reasons,
                                        marketable)

EPS = 1e-12
#: equity points a result keeps (evenly thinned beyond)
MAX_CURVE_POINTS = 2000
#: fills / trades a result keeps (the newest beyond)
MAX_FILLS = 5000
FILLS = ("through", "touch")


@dataclass
class SimConfig:
    half_spread_bps: float = 1.0       # the ticker: close ± this (bps of the close)
    maker_fee_bps: float = 1.5         # a resting order's fill
    taker_fee_bps: float = 4.5         # an order through the touch / a market order
    fill: str = "through"              # 'through' (low < price) | 'touch' (low <= price)
    market_orders: bool = False        # an MT5-style venue: nothing rests
    max_long: Optional[float] = None   # MAX_POSITION_UNITS
    max_short: Optional[float] = None  # MAX_SHORT_UNITS (None = max_long)
    close_only: bool = False           # CLOSE_ONLY
    max_daily_loss: Optional[float] = None    # MAX_DAILY_LOSS_USD
    max_daily_volume: Optional[float] = None  # MAX_DAILY_VOLUME_USD
    min_size: float = 0.0              # the venue minimum (base units)
    tick: Optional[float] = None       # price step
    lot: Optional[float] = None        # amount step
    capital: Optional[float] = None    # for return % (quote currency)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "SimConfig":
        names = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in (d or {}).items() if k in names})

    def errors(self) -> list[str]:
        out = []
        if self.fill not in FILLS:
            out.append(f"fill {self.fill!r}: one of {', '.join(FILLS)}")
        for name in ("half_spread_bps", "maker_fee_bps", "taker_fee_bps"):
            v = getattr(self, name)
            if not isinstance(v, (int, float)) or v != v or abs(v) > 1000:
                out.append(f"{name} {v!r}: a number of basis points")
        if self.half_spread_bps < 0:
            out.append("half_spread_bps must be >= 0")
        return out


@dataclass
class Bar:
    ts: float          # the bar's OPEN time (epoch seconds)
    o: float
    h: float
    l: float           # noqa: E741
    c: float
    v: float = 0.0


def bars_from_rows(rows: list) -> list[Bar]:
    """``[ms, o, h, l, c, v]`` rows (the bar caches' shape) → bars, sorted,
    one per time, rows with a missing price dropped."""
    out = {}
    for r in rows or []:
        try:
            ts = float(r[0]) / 1000.0
            o, h, l, c = (float(x) for x in r[1:5])
            v = float(r[5]) if len(r) > 5 and r[5] is not None else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
            continue
        out[ts] = Bar(ts, o, max(h, o, c, l), min(l, o, c, h), c, v)
    return [out[k] for k in sorted(out)]


def bar_seconds(bars: list[Bar]) -> float:
    """The bar size: the most common gap between bars."""
    if len(bars) < 2:
        return 60.0
    gaps: dict[float, int] = {}
    for a, b in zip(bars, bars[1:]):
        g = round(b.ts - a.ts, 3)
        if g > 0:
            gaps[g] = gaps.get(g, 0) + 1
    return max(gaps, key=gaps.get) if gaps else 60.0


def _round_to(x: float, step: Optional[float], mode: str = "nearest") -> float:
    if not step or step <= 0:
        return x
    n = x / step
    n = math.floor(n + 1e-9) if mode == "floor" else round(n)
    return round(n * step, 12)


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


@dataclass
class Resting:
    q: Quote
    placed_ts: float


@dataclass
class Fill:
    ts: float
    side: str
    units: float
    price: float
    fee: float
    key: str
    purpose: str
    maker: bool
    position: float      # after the fill

    def to_list(self) -> list:
        return [round(self.ts, 3), self.side, self.units, self.price, round(self.fee, 10),
                self.key, self.purpose, "maker" if self.maker else "taker", self.position]


FILL_COLUMNS = ["ts", "side", "units", "price", "fee", "key", "purpose", "liquidity", "position"]
TRADE_COLUMNS = ["open_ts", "close_ts", "side", "units", "entry", "exit", "gross", "fees", "net"]


class Lots:
    """The open position as first-in first-out lots: a closing fill is
    matched against the oldest, each match one ROUND TRIP."""

    def __init__(self) -> None:
        self.lots: deque = deque()          # [sign, units, price, ts, fee_per_unit]
        self.trades: list[list] = []

    def fill(self, f: Fill) -> None:
        sign = 1 if f.side == "buy" else -1
        left = f.units
        fee_u = f.fee / f.units if f.units > EPS else 0.0
        while left > EPS and self.lots and self.lots[0][0] != sign:
            lot = self.lots[0]
            n = min(left, lot[1])
            gross = (f.price - lot[2]) * n * lot[0]
            fees = (lot[4] + fee_u) * n
            self.trades.append([round(lot[3], 3), round(f.ts, 3),
                                "long" if lot[0] > 0 else "short", n, lot[2], f.price,
                                gross, fees, gross - fees])
            lot[1] -= n
            left -= n
            if lot[1] <= EPS:
                self.lots.popleft()
        if left > EPS:
            self.lots.append([sign, left, f.price, f.ts, fee_u])


@dataclass
class Result:
    bar_s: float
    first_ts: float
    last_ts: float
    first_close: float
    last_close: float
    #: [[ts, equity, position, close]] after each bar (thinned)
    curve: list = field(default_factory=list)
    fills: list = field(default_factory=list)
    trades: list = field(default_factory=list)
    counters: dict = field(default_factory=dict)
    days_halted: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    #: the strategy's state() at the end
    state: dict = field(default_factory=dict)
    final_position: float = 0.0
    fees: float = 0.0
    notional: float = 0.0
    max_abs_position: float = 0.0
    bars_in_market: int = 0
    bars: int = 0
    #: the per-day equity at each UTC day's last bar
    daily: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class Simulator:
    """Runs one strategy over *bars*. The strategy object must have:

    - ``bt_set(ts, bid, ask, last)``: the clock and the ticker for this bar,
    - ``pos_units`` (set by the simulator before each ``quotes()``),
    - ``quotes()`` → a list of :class:`Quote`,
    - optionally ``on_fill(side, units, price, key)`` and ``state()``."""

    def __init__(self, bars: list[Bar], cfg: Optional[SimConfig] = None) -> None:
        self.bars = bars
        self.cfg = cfg or SimConfig()
        errs = self.cfg.errors()
        if errs:
            raise ValueError("; ".join(errs))
        self.pos = 0.0
        self.cash = 0.0              # quote currency, fees taken off
        self.fees = 0.0
        self.notional = 0.0
        self.resting: list[Resting] = []
        self.fills: list[Fill] = []
        self.lots = Lots()
        self.book: Optional[DayBook] = None
        self.counters = {"quotes_calls": 0, "orders_wanted": 0, "orders_rested": 0,
                         "clamped": 0, "post_only_refused": 0, "strategy_errors": 0,
                         "bad_orders": 0, "fills": 0, "maker_fills": 0, "taker_fills": 0}
        self.errors: list[str] = []
        self.days_halted: list[str] = []

    # ── one fill ─────────────────────────────────────────────────────────────
    def _fill(self, strategy, ts: float, q: Quote, price: float, maker: bool) -> None:
        units = q.size
        fee = abs(units * price) * (self.cfg.maker_fee_bps if maker
                                    else self.cfg.taker_fee_bps) / 1e4
        sign = 1.0 if q.side == "buy" else -1.0
        self.pos += sign * units
        if abs(self.pos) < 1e-12:
            self.pos = 0.0
        self.cash -= sign * units * price + fee
        self.fees += fee
        self.notional += abs(units * price)
        if self.book is not None:
            self.book.fill(q.side, units, price, fee)
        f = Fill(ts, q.side, units, price, fee, q.key, q.purpose, maker, self.pos)
        self.fills.append(f)
        self.lots.fill(f)
        self.counters["fills"] += 1
        self.counters["maker_fills" if maker else "taker_fills"] += 1
        strategy.pos_units = self.pos
        hook = getattr(strategy, "on_fill", None)
        if hook is not None:
            try:
                hook(q.side, units, price, q.key)
            except Exception as e:                           # noqa: BLE001
                self._error(f"on_fill(): {type(e).__name__}: {e}")

    def _error(self, msg: str) -> None:
        self.counters["strategy_errors"] += 1
        if len(self.errors) < 20 and msg not in self.errors:
            self.errors.append(msg)

    # ── the resting book against one bar ─────────────────────────────────────
    def _cross_bar(self, strategy, bar: Bar) -> None:
        touch = self.cfg.fill == "touch"
        keep = []
        for r in self.resting:
            q = r.q
            if q.side == "buy":
                hit = bar.l <= q.price if touch else bar.l < q.price
            else:
                hit = bar.h >= q.price if touch else bar.h > q.price
            if hit:
                # the strategy saw no ticker inside the bar: fill time = the bar's close
                self._fill(strategy, bar.ts, q, q.price, maker=True)
            else:
                keep.append(r)
        self.resting = keep

    # ── the run ──────────────────────────────────────────────────────────────
    def run(self, strategy) -> Result:
        bars = self.bars
        if len(bars) < 2:
            raise ValueError("a backtest needs at least two bars")
        cfg = self.cfg
        bar_s = bar_seconds(bars)
        curve, daily = [], []
        max_abs = 0.0
        in_market = 0
        for i, bar in enumerate(bars):
            if i > 0 and not cfg.market_orders:
                self._cross_bar(strategy, bar)
            close_ts = bar.ts + bar_s
            half = bar.c * cfg.half_spread_bps / 1e4
            bid, ask = bar.c - half, bar.c + half
            day = _day(close_ts)
            if self.book is None or self.book.day != day:
                self.book = DayBook(day=day, pos0=self.pos, mid0=bar.c)
            strategy.pos_units = self.pos
            strategy.bt_set(close_ts, bid, ask, bar.c)
            self.counters["quotes_calls"] += 1
            try:
                wanted = list(strategy.quotes() or [])
            except Exception as e:                           # noqa: BLE001
                self._error(f"quotes(): {type(e).__name__}: {e}")
                wanted = []
            bad = [w for w in (check_quote(q) for q in wanted) if w]
            if bad:
                self.counters["bad_orders"] += 1
                self._error("quotes() returned bad orders: " + "; ".join(bad[:3]))
                wanted = []
            self.counters["orders_wanted"] += len(wanted)
            rounded = []
            for q in wanted:
                price = _round_to(q.price, cfg.tick)
                size = _round_to(q.size, cfg.lot, "floor")
                if price > 0 and size > 0:
                    rounded.append(Quote(q.key, q.side, price, size, q.purpose, q.post_only))
            reasons = limit_reasons(self.book, self.book.pnl(self.pos, bar.c),
                                    max_loss=cfg.max_daily_loss,
                                    max_volume=cfg.max_daily_volume)
            if reasons and not self.book.halted:
                self.book.halted = "; ".join(reasons)
                self.days_halted.append(day)
            max_short = cfg.max_short if cfg.max_short is not None else cfg.max_long
            final, notes = clamp(rounded, self.pos, max_long=cfg.max_long, max_short=max_short,
                                 close_only=cfg.close_only or bool(self.book.halted),
                                 min_size=cfg.min_size)
            self.counters["clamped"] += len(notes)
            rest = []
            if cfg.market_orders:
                for q in final:
                    if marketable(q, bid, ask):
                        self._fill(strategy, close_ts, q, ask if q.side == "buy" else bid,
                                   maker=False)
                        break                        # one market order a turn, as live
            else:
                seen = set()
                for q in final:
                    if q.key in seen:
                        continue                     # a duplicate key: the first wins
                    seen.add(q.key)
                    crosses = q.price >= ask if q.side == "buy" else q.price <= bid
                    if crosses and q.post_only:
                        self.counters["post_only_refused"] += 1
                        continue
                    if crosses:
                        self._fill(strategy, close_ts, q, ask if q.side == "buy" else bid,
                                   maker=False)
                        continue
                    rest.append(Resting(q, close_ts))
                self.counters["orders_rested"] += len(rest)
            self.resting = rest
            equity = self.cash + self.pos * bar.c
            curve.append([close_ts, equity, self.pos, bar.c])
            max_abs = max(max_abs, abs(self.pos))
            if abs(self.pos) > EPS:
                in_market += 1
            nxt = bars[i + 1] if i + 1 < len(bars) else None
            if nxt is None or _day(nxt.ts + bar_s) != day:
                daily.append([day, equity])
        state = {}
        hook = getattr(strategy, "state", None)
        if hook is not None:
            try:
                state = dict(hook() or {})
            except Exception as e:                           # noqa: BLE001
                self._error(f"state(): {type(e).__name__}: {e}")
        return Result(
            bar_s=bar_s, first_ts=bars[0].ts, last_ts=bars[-1].ts + bar_s,
            first_close=bars[0].c, last_close=bars[-1].c,
            curve=thin(curve, MAX_CURVE_POINTS),
            fills=[f.to_list() for f in self.fills[-MAX_FILLS:]],
            trades=self.lots.trades[-MAX_FILLS:], counters=dict(self.counters),
            days_halted=self.days_halted, errors=self.errors, state=_jsonable(state),
            final_position=self.pos, fees=self.fees, notional=self.notional,
            max_abs_position=max_abs, bars_in_market=in_market, bars=len(bars), daily=daily)


def thin(rows: list, n: int) -> list:
    """At most *n* rows, evenly spread, the first and last kept."""
    if len(rows) <= n:
        return rows
    step = (len(rows) - 1) / (n - 1)
    return [rows[round(i * step)] for i in range(n)]


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, (str, int, bool)) or v is None:
        return v
    return str(v)


# ── the figures ──────────────────────────────────────────────────────────────
def max_drawdown(values: list[float]) -> float:
    """The largest fall from a running peak (>= 0)."""
    peak, dd = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        dd = max(dd, peak - v)
    return dd


def sharpe(daily_equity: list[float], per_year: float = 365.0) -> Optional[float]:
    """Mean / sample st. dev. of the day-by-day equity change × √per_year
    (no risk-free rate, on the quote currency, not on capital)."""
    ch = [b - a for a, b in zip(daily_equity, daily_equity[1:])]
    if len(ch) < 2:
        return None
    mean = sum(ch) / len(ch)
    var = sum((x - mean) ** 2 for x in ch) / (len(ch) - 1)
    if var <= 0:
        return None
    return mean / math.sqrt(var) * math.sqrt(per_year)


def metrics(r: Result, cfg: Optional[SimConfig] = None) -> dict:
    """The headline figures of a run (JSON values)."""
    cfg = cfg or SimConfig()
    eq = [p[1] for p in r.curve] or [0.0]
    net = eq[-1]
    trades = r.trades
    wins = [t[8] for t in trades if t[8] > 0]
    losses = [t[8] for t in trades if t[8] <= 0]
    daily = [0.0] + [d[1] for d in r.daily]
    days = max((r.last_ts - r.first_ts) / 86400.0, 1e-9)
    out = {
        "net": net,
        "gross": net + r.fees,
        "fees": r.fees,
        "fills": r.counters.get("fills", 0),
        "round_trips": len(trades),
        "win_rate": (len(wins) / len(trades)) if trades else None,
        "avg_trade": (sum(t[8] for t in trades) / len(trades)) if trades else None,
        "profit_factor": (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else None,
        "max_drawdown": max_drawdown([0.0] + eq),
        "sharpe": sharpe(daily),
        "final_position": r.final_position,
        "max_abs_position": r.max_abs_position,
        "time_in_market": r.bars_in_market / r.bars if r.bars else 0.0,
        "turnover": r.notional,
        "days": days,
        "market_change_pct": (r.last_close / r.first_close - 1.0) * 100.0 if r.first_close else None,
        "post_only_refused": r.counters.get("post_only_refused", 0),
        "strategy_errors": r.counters.get("strategy_errors", 0),
        "days_halted": len(r.days_halted),
    }
    if cfg.capital:
        out["return_pct"] = net / cfg.capital * 100.0
        out["max_drawdown_pct"] = out["max_drawdown"] / cfg.capital * 100.0
    return out


ASSUMPTIONS = (
    "Orders are placed at each bar's close against a ticker of close ± the half spread; "
    "a resting order fills whole at its own price when the next bar trades through it "
    "(no queue, no partial fills, no slippage); a post-only order that would cross is "
    "refused; fees are the maker / taker rates given; no funding, no latency, no outages.")
