"""CME maker (Single-Exchange): the live OKX USDC/EUR bot's own logic — the
atjte arb engine's ``bollinger_ladder_spot_bot`` with its hedge off, priced
off CME — with its MT5 EURUSD anchor replaced by the ATJ Feed (2026-12-15).

Ported rule for rule from that engine (``engines/arb/arb_bot.py``:
``_ref_quote``, ``_update_ref``, ``_maker_price``, ``_taker_price``,
``_safe_tick``; ``strategy_types/arb/bollinger_bot``: ``_bands``,
``_band_orders``; ``engines/common/grid_model``: the ladders, the zero rule,
``clamp_exit_levels``, ``one_per_side``). Everything is in the VENUE's
terms (OKX USDC/EUR: euros per USDC).

**The reference.** r = the CME future's mid (1 / it, bid and ask swapped,
when the venue market is listed the other way round: QUOTE_INVERTED) plus
an ADDITIVE offset: the median of (anchor mid − r) over OFFSET_WINDOW_S, one
sample a second while a session is open and CME is fresh, taken once the
samples span OFFSET_MIN_S. The anchor is the ATJ Feed's FEED_SYMBOL (its
volume-weighted spot mid, inverted the same way). The reference bid / ask is
that mid ∓ the anchor's own half spread.

**The band.** spread = venue mid − reference mid, in PRICE points, one
sample a second. The mean and the POPULATION σ of the newest
BB_PERIOD_MIN × 60 samples once that many exist within the window + 90 min;
until then of the last BB_PERIOD_MIN one-minute closes (the last sample of
each minute). σ never under BB_MIN_STD.

**The orders** (``grid_model``'s ladder): the long side's cap [0, cap] is cut
into BB_ENTRY_LADDER / BB_EXIT_LADDER slices ``[(cum fraction, σ mult)]``;
an entry slice is bid at mean − mult·σ, an exit slice offered at mean +
mult·σ (default: the whole cap in at BB_STD_MULT σ, out at BB_EXIT_STD_MULT
σ), each order one ORDER_SIZE_UNITS clip at most; the short side mirrors it
(BB_SHORT). The zero rule (BB_ZERO_RULE): a buy entry only while its level
is below +BB_ZERO_BAND, a sell entry only above −BB_ZERO_BAND. A sell exit
is never below −BB_EXIT_ZERO_LIMIT, a buy exit never above it (quoted at
the limit instead). ONE buy and ONE sell rest: the nearest the market.

**Prices.** A buy at reference bid + level, a sell at reference ask +
level, on the tick on the SAFE side (a buy never above its level, a sell
never below). ALLOW_TAKER_ENTRY / ALLOW_TAKER_EXIT: that purpose's order
sits at its level unclamped, a plain limit that takes when the market is
through it; else post-only, clamped inside the book.

**Sizes.** Each side's cap is the account's 50 / 50 split (the engine's
INVENTORY_TARGET 'balanced', held for the risk day) × ALLOCATION_PCT %:
short = the base inventory, long = the rest of the pair's value; None =
MAX_POSITION_UNITS both sides. Nothing is quoted until the balances have
been read, nor once the last good read is older than BALANCE_MAX_AGE_S
(no fallback cap). No order under MIN_ORDER_UNITS (an exit
closing the whole position still goes); each trimmed to the free balance
(a buy to the free quote / (price × SPOT_FUNDS_SAFETY), a sell to the free
base less KEEP_FREE_BASE_UNITS).

**When.** SESSION_MON..SUN ranges in SESSION_TZ ("HH:MM-HH:MM, ..."; None
= all day, "closed" = none): outside them nothing is quoted or sampled, and
nothing for SESSION_REOPEN_BLACKOUT_MIN after a session opens or CME starts
ticking again. Nothing rests while CME is stale (REF_STALE_S) or down, the
feed is stale, the offset or the band warms up, the reference is more than
MAX_BASIS_BPS from the feed, or more than MAX_FAIR_GAP_BPS from the venue.

**The ATJ Feed backup** (FEED_BACKUP, 2026-12-15). While CME cannot be used
(outside the sessions: the daily break, the weekend; CME stale or down; the
offset measuring; the reopen blackout) the reference is the ATJ Feed's own
mid, ∓ its half spread. That is the level the CME reference is held to (its
offset is the median of feed − CME), so the band goes on without a jump: its
samples are taken off the feed then. Orders are FEED_BACKUP_ORDER_SIZE_UNITS
(empty: ORDER_SIZE_UNITS) and σ is never under FEED_BACKUP_MIN_STD (empty:
BB_MIN_STD). The feed stale, or MAX_FAIR_GAP_BPS from the venue: nothing.
FEED_BACKUP_ONLY_CLOSED (2026-12-16): the backup only outside the sessions
(the daily break, the weekend); CME stale or down, the offset measuring or
the reopen blackout inside a session then rest nothing.

The offset samples, the 1 s spread samples and the 1-min closes are saved in
the strategy folder, so a restart within the windows quotes at once.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import time
from collections import deque
from typing import NamedTuple, Optional

from atjte import reporting as _reporting
from atjte.engines.single.single_engine import (EXCHANGE_ID, HISTORY_NAME, PROJECT_DIR,
                                                STRATEGY_DIR, SYMBOL_VENUE, _atomic_write)
from atjte.sdk.single_exchange import SingleExchangeBot, log, setting

# ── settings ─────────────────────────────────────────────────────────────────
REF_HOST = str(setting("REF_GATEWAY_HOST") or "127.0.0.1").strip() or "127.0.0.1"
REF_PORT = int(setting("REF_GATEWAY_PORT"))
REF_SYMBOL = str(setting("REF_SYMBOL")).strip()
REF_STALE_S = float(setting("REF_STALE_S"))

FEED_HOST = str(setting("FEED_GATEWAY_HOST") or "127.0.0.1").strip() or "127.0.0.1"
FEED_PORT = int(setting("FEED_GATEWAY_PORT"))
FEED_SYMBOL = str(setting("FEED_SYMBOL")).strip()
FEED_MAX_AGE_S = float(setting("FEED_MAX_AGE_S"))

OFFSET_WINDOW_S = float(setting("OFFSET_WINDOW_S"))
OFFSET_MIN_S = float(setting("OFFSET_MIN_S"))
MAX_BASIS = float(setting("MAX_BASIS_BPS")) / 1e4
MAX_GAP = float(setting("MAX_FAIR_GAP_BPS")) / 1e4

BB_PERIOD_MIN = int(round(float(setting("BB_PERIOD_MIN"))))
BB_STD_MULT = float(setting("BB_STD_MULT"))
BB_EXIT_STD_MULT = float(setting("BB_EXIT_STD_MULT", 0.0) or 0.0)
BB_MIN_STD = float(setting("BB_MIN_STD") or 0.0)
BB_ENTRY_LADDER = [tuple(map(float, r)) for r in
                   (setting("BB_ENTRY_LADDER") or [(1.0, BB_STD_MULT)])]
BB_EXIT_LADDER = [tuple(map(float, r)) for r in
                  (setting("BB_EXIT_LADDER") or [(1.0, BB_EXIT_STD_MULT)])]
BB_SHORT = bool(setting("BB_SHORT", True))
BB_ZERO_RULE = bool(setting("BB_ZERO_RULE", False))
BB_ZERO_BAND = float(setting("BB_ZERO_BAND") or 0.0)
_ezl = setting("BB_EXIT_ZERO_LIMIT")
BB_EXIT_ZERO_LIMIT = None if _ezl in (None, "") else abs(float(_ezl))

SIZE = float(setting("ORDER_SIZE_UNITS"))
MIN_ORDER_UNITS = float(setting("MIN_ORDER_UNITS") or 0.0)
ALLOW_TAKER_ENTRY = bool(setting("ALLOW_TAKER_ENTRY", False))
ALLOW_TAKER_EXIT = bool(setting("ALLOW_TAKER_EXIT", False))
SPOT_FUNDS_SAFETY = float(setting("SPOT_FUNDS_SAFETY") or 1.0)
#: base units no sell may dip into: left available on the account for others
#: (2026-12-16: 1000 USDC kept for the XAU X-Perp's margin, same OKX account)
KEEP_FREE_BASE_UNITS = max(float(setting("KEEP_FREE_BASE_UNITS") or 0.0), 0.0)
#: a fill booked this long before a balance read is still taken off it
FILL_READ_SLACK_S = 5.0
_ap = setting("ALLOCATION_PCT")
ALLOCATION_PCT = None if _ap in (None, "") else float(_ap)
MAX_POSITION_UNITS = setting("MAX_POSITION_UNITS")

FEED_BACKUP = bool(setting("FEED_BACKUP", False))
#: the backup only while the sessions are closed (the break, the weekend)
FEED_BACKUP_ONLY_CLOSED = bool(setting("FEED_BACKUP_ONLY_CLOSED", False))


def backup_allowed(is_open: bool) -> bool:
    """Whether the ATJ Feed backup may quote now (FEED_BACKUP, and with
    FEED_BACKUP_ONLY_CLOSED only outside the sessions)."""
    return FEED_BACKUP and not (FEED_BACKUP_ONLY_CLOSED and is_open)
_bs = setting("FEED_BACKUP_ORDER_SIZE_UNITS")
BACKUP_SIZE = SIZE if _bs in (None, "") else float(_bs)
_bm = setting("FEED_BACKUP_MIN_STD")
BACKUP_MIN_STD = BB_MIN_STD if _bm in (None, "") else float(_bm)

SESSION_TZ = str(setting("SESSION_TZ") or "America/New_York")
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
SESSION_REOPEN_BLACKOUT_S = float(setting("SESSION_REOPEN_BLACKOUT_MIN") or 0.0) * 60.0

SAMPLE_EVERY_S = 1.0
SAMPLES_PER_WINDOW = BB_PERIOD_MIN * 60
BAR_GRACE_MIN = 90
EPS = 1e-9
LEVEL_DP = 8

OFFSETS_FILE = STRATEGY_DIR / "cme_offsets.json"
OFFSETS_SAVE_S = 5.0
SPREAD_FILE = STRATEGY_DIR / "spread_1s.json"
#: for the panel's premium chart: the same 1 s samples, in bps of the reference
BAND_FILE = STRATEGY_DIR / "bb_samples.json"
SAVE_S = 30.0

_now = time.time
#: no quotes once the last good balance read is older than this (they are
#: read every POSITION_READ_S, 15 s: four missed reads)
BALANCE_MAX_AGE_S = 60.0


def _inverted(choice: str, venue_symbol: str, feed_symbol: str) -> bool:
    """yes / no, or auto: the venue market's QUOTE is the feed symbol's BASE
    (USDC/EUR against EUR/USDC)."""
    choice = str(choice or "auto").strip().lower()
    if choice in ("yes", "no"):
        return choice == "yes"
    if choice != "auto":
        raise RuntimeError(f"QUOTE_INVERTED {choice!r}: 'auto', 'yes' or 'no'")
    v_quote = venue_symbol.split("/")[-1].split(":")[0].upper()
    return bool(v_quote) and v_quote == feed_symbol.split("/")[0].upper()


INVERTED = _inverted(setting("QUOTE_INVERTED"), SYMBOL_VENUE, FEED_SYMBOL)


def venue_terms(bid: float, ask: float, inverted: bool = INVERTED) -> tuple[float, float]:
    """A quote in the venue's terms: 1 / it, bid and ask swapped, when inverted."""
    return (1.0 / ask, 1.0 / bid) if inverted else (bid, ask)


def _median(values) -> float:
    """The arb engine's ``_median``."""
    vals = sorted(values)
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


# ── sessions ─────────────────────────────────────────────────────────────────
def parse_session(text) -> Optional[list[tuple[int, int]]]:
    """``"HH:MM-HH:MM, ..."`` -> minute ranges; None = no limit that day;
    "closed" / "" = no trading. Raises on a mis-typed entry (at start)."""
    if text is None:
        return None
    t = str(text).strip().lower()
    if t in ("", "closed"):
        return []
    out = []
    for part in t.split(","):
        a, b = (x.strip() for x in part.split("-"))
        lo, hi = _minutes(a), _minutes(b)
        if hi <= lo:
            raise ValueError(f"range {part.strip()!r} ends before it starts")
        out.append((lo, hi))
    return out


def _minutes(s: str) -> int:
    h, m = s.split(":")
    v = int(h) * 60 + int(m)
    if not (0 <= int(m) < 60 and 0 <= v <= 24 * 60):
        raise ValueError(f"{s!r} is no HH:MM")
    return v


SESSIONS: dict = {}
for _d in DAYS:
    try:
        SESSIONS[_d] = parse_session(setting(f"SESSION_{_d}"))
    except Exception as _e:                                  # noqa: BLE001
        raise RuntimeError(f"SESSION_{_d} {setting(f'SESSION_{_d}')!r}: "
                           f"'HH:MM-HH:MM, ...', 'closed' or None ({_e})") from None


def session_open(now: float, tz: str = SESSION_TZ, sessions: Optional[dict] = None) -> bool:
    """Whether *now* falls in a session (the ranges in *tz* wall clock)."""
    sessions = SESSIONS if sessions is None else sessions
    from zoneinfo import ZoneInfo
    t = _dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    ranges = sessions.get(DAYS[t.weekday()])
    if ranges is None:
        return True
    m = t.hour * 60 + t.minute + t.second / 60.0
    return any(lo <= m < hi for lo, hi in ranges)


# ── the order math (engines/common/grid_model's, in substance) ───────────────
class DesiredOrder(NamedTuple):
    key: str
    side: str           # "buy" | "sell"
    purpose: str        # "entry" | "exit"
    level_index: int
    level: float        # spread level (price points)
    size: float


def _lvl(x: float) -> float:
    return round(float(x), LEVEL_DP)


def ladder_long(inv: float, mean: float, std: float, cap: float, clip: float,
                entry_ladder: list, exit_ladder: list, min_size: float = 0.0,
                zero_rule: bool = True, zero_band: float = 0.0) -> list[DesiredOrder]:
    """grid_model.bollinger_ladder_orders: exit slices offered top-down at
    mean + mult·σ, entry slices bid bottom-up at mean − mult·σ (zero rule:
    only while the level is below +zero_band), each one clip at most."""
    inv = max(0.0, inv)
    floor = max(min_size, EPS)
    out: list[DesiredOrder] = []
    prev = 0.0
    for i, (frac, mult) in enumerate(exit_ladder):
        lo, hi = prev * cap, frac * cap
        prev = frac
        held = (max(inv - lo, 0.0) if frac >= 1.0 - EPS
                else min(max(inv - lo, 0.0), hi - lo))
        size = min(held, clip)
        if size >= floor:
            out.append(DesiredOrder(f"boll-exit-L{i + 1}", "sell", "exit", i + 1,
                                    _lvl(mean + mult * std), round(size, 8)))
    prev = 0.0
    for i, (frac, mult) in enumerate(entry_ladder):
        lo, hi = prev * cap, frac * cap
        prev = frac
        size = min(min(max(hi - max(inv, lo), 0.0), hi - lo), clip)
        level = mean - mult * std
        if (level < zero_band or not zero_rule) and size >= floor:
            out.append(DesiredOrder(f"boll-entry-L{i + 1}", "buy", "entry", i + 1,
                                    _lvl(level), round(size, 8)))
    return out


def ladder_short(short: float, mean: float, std: float, cap: float, clip: float,
                 entry_ladder: list, exit_ladder: list, min_size: float = 0.0,
                 zero_rule: bool = True, zero_band: float = 0.0) -> list[DesiredOrder]:
    """grid_model.bollinger_short_ladder_orders: the mirror (entries SELL at
    mean + mult·σ only while above −zero_band, exits BUY back at mean −
    mult·σ)."""
    s = max(0.0, short)
    floor = max(min_size, EPS)
    out: list[DesiredOrder] = []
    prev = 0.0
    for i, (frac, mult) in enumerate(exit_ladder):
        lo, hi = prev * cap, frac * cap
        prev = frac
        held = (max(s - lo, 0.0) if frac >= 1.0 - EPS
                else min(max(s - lo, 0.0), hi - lo))
        size = min(held, clip)
        if size >= floor:
            out.append(DesiredOrder(f"boll-exit-S{i + 1}", "buy", "exit", i + 1,
                                    _lvl(mean - mult * std), round(size, 8)))
    prev = 0.0
    for i, (frac, mult) in enumerate(entry_ladder):
        lo, hi = prev * cap, frac * cap
        prev = frac
        size = min(min(max(hi - max(s, lo), 0.0), hi - lo), clip)
        level = mean + mult * std
        if (level > -zero_band or not zero_rule) and size >= floor:
            out.append(DesiredOrder(f"boll-entry-S{i + 1}", "sell", "entry", i + 1,
                                    _lvl(level), round(size, 8)))
    return out


def clamp_exit_levels(orders: list[DesiredOrder], limit: Optional[float]) -> list[DesiredOrder]:
    """A sell exit never below −limit, a buy exit never above +limit (quoted
    at the limit instead); entries untouched."""
    if limit is None:
        return orders
    lim = abs(float(limit))
    out = []
    for o in orders:
        if o.purpose == "exit":
            if o.side == "sell" and o.level < -lim:
                o = o._replace(level=-lim)
            elif o.side == "buy" and o.level > lim:
                o = o._replace(level=lim)
        out.append(o)
    return out


def one_per_side(orders: list[DesiredOrder]) -> list[DesiredOrder]:
    """The highest buy level and the lowest sell level (ties: the first
    listed — exits come before the other side's entries)."""
    buys = [o for o in orders if o.side == "buy"]
    sells = [o for o in orders if o.side == "sell"]
    out = []
    if buys:
        out.append(max(buys, key=lambda o: o.level))
    if sells:
        out.append(min(sells, key=lambda o: o.level))
    return out


def band_orders(pos: float, mean: float, std: float, cap_long: float,
                cap_short: float, min_size: float = 0.0,
                clip: Optional[float] = None) -> list[DesiredOrder]:
    """The live strategy's desired set (bollinger_bot._band_orders, then
    clamp_exit_levels, then one_per_side); *clip*: the order size (SIZE)."""
    clip = SIZE if clip is None else clip
    out = ladder_long(max(pos, 0.0), mean, std, cap=cap_long, clip=clip,
                      entry_ladder=BB_ENTRY_LADDER, exit_ladder=BB_EXIT_LADDER,
                      min_size=min_size, zero_rule=BB_ZERO_RULE, zero_band=BB_ZERO_BAND)
    if BB_SHORT and (cap_short or 0) > 0:
        out += ladder_short(max(-pos, 0.0), mean, std, cap=cap_short, clip=clip,
                            entry_ladder=BB_ENTRY_LADDER, exit_ladder=BB_EXIT_LADDER,
                            min_size=min_size, zero_rule=BB_ZERO_RULE,
                            zero_band=BB_ZERO_BAND)
    return one_per_side(clamp_exit_levels(out, BB_EXIT_ZERO_LIMIT))


def safe_tick(side: str, price: float, tick: Optional[float]) -> Optional[float]:
    """On the tick, rounded to the side's BETTER price (a buy down, a sell
    up): never past the level it came from. None when not positive."""
    if tick:
        n = price / tick
        price = round((math.floor(n + 1e-9) if side == "buy" else math.ceil(n - 1e-9)) * tick, 12)
    return price if price > 0 else None


# ── the models (pure: the clock is the caller's) ─────────────────────────────
class OffsetModel:
    """The rolling median of (anchor mid − reference mid), one sample a
    second: the arb engine's ``_update_ref`` (once taken, the offset is
    kept and re-taken with every sample)."""

    def __init__(self, window_s: float = OFFSET_WINDOW_S, min_s: float = OFFSET_MIN_S) -> None:
        self.window_s, self.min_s = float(window_s), float(min_s)
        self.samples: deque = deque()
        self.offset: Optional[float] = None
        self._last_t = 0.0

    def add(self, now: float, anchor_mid: float, ref_mid: float) -> bool:
        if now - self._last_t < SAMPLE_EVERY_S:
            return False
        self._last_t = now
        self.samples.append((now, float(anchor_mid) - float(ref_mid)))
        while self.samples and self.samples[0][0] < now - self.window_s:
            self.samples.popleft()
        if self.offset is not None or self.span_s() >= self.min_s:
            self.offset = _median(x for _t, x in self.samples)
        return True

    def span_s(self) -> float:
        return self.samples[-1][0] - self.samples[0][0] if self.samples else 0.0

    def problem(self) -> str:
        if self.offset is not None:
            return ""
        return (f"measuring the {REF_SYMBOL} -> {FEED_SYMBOL} offset "
                f"({self.span_s():.0f} of {self.min_s:g} s)")

    def identity(self) -> dict:
        return {"model": "diff", "ref_symbol": REF_SYMBOL, "feed_symbol": FEED_SYMBOL,
                "inverted": INVERTED}

    def dump(self) -> dict:
        return {**self.identity(), "samples": [[round(t, 3), x] for t, x in self.samples]}

    def load(self, doc, now: float) -> int:
        """At start: the samples saved within the window for this same
        reference; the offset taken when they span OFFSET_MIN_S."""
        if not isinstance(doc, dict) or any(doc.get(k) != v for k, v in self.identity().items()):
            return 0
        keep = deque()
        for row in doc.get("samples") or ():
            try:
                t, x = float(row[0]), float(row[1])
            except (TypeError, ValueError, IndexError):
                continue
            if now - self.window_s <= t <= now:
                keep.append((t, x))
        if not keep:
            return 0
        self.samples = keep
        self._last_t = keep[-1][0]
        if keep[-1][0] - keep[0][0] >= self.min_s:
            self.offset = _median(x for _t, x in keep)
        return len(keep)


class SpreadBand:
    """bollinger_bot._bands: the newest full window of fresh 1 s samples,
    else the last BB_PERIOD_MIN fresh 1-min closes; population σ, floored.
    Fresh = within the window + BAR_GRACE_MIN."""

    def __init__(self, period_min: int = BB_PERIOD_MIN, min_std: float = BB_MIN_STD) -> None:
        self.period_min, self.min_std = int(period_min), float(min_std)
        self.need = self.period_min * 60
        self.samples: deque = deque(maxlen=self.need)        # (t, spread)
        self.bars: deque = deque(maxlen=self.period_min + BAR_GRACE_MIN + 60)
        self._s = self._s2 = 0.0
        self._n_add = 0
        self._last_t = 0.0
        self.source: Optional[str] = None
        self.std_raw: Optional[float] = None

    def cutoff(self, now: float) -> float:
        return now - (self.period_min + BAR_GRACE_MIN) * 60.0

    def add(self, now: float, x: float) -> bool:
        if now - self._last_t < SAMPLE_EVERY_S or x != x:
            return False
        self._last_t = now
        if len(self.samples) == self.samples.maxlen:
            old = self.samples[0][1]
            self._s -= old
            self._s2 -= old * old
        self.samples.append((now, x))
        self._s += x
        self._s2 += x * x
        self._n_add += 1
        if self._n_add % 600 == 0:
            self._resum()                    # no float drift in the running sums
        minute = float(int(now // 60) * 60)
        if self.bars and self.bars[-1][0] == minute:
            self.bars[-1][1] = x             # the forming bar's close
        else:
            self.bars.append([minute, x])
        return True

    def _resum(self) -> None:
        self._s = math.fsum(x for _t, x in self.samples)
        self._s2 = math.fsum(x * x for _t, x in self.samples)

    def stats(self, now: float) -> Optional[tuple[float, float]]:
        """(mean, σ) or None while warming up."""
        cut = self.cutoff(now)
        n = len(self.samples)
        if n >= self.need and self.samples[0][0] >= cut:
            mean = self._s / n
            var = max(0.0, self._s2 / n - mean * mean)
            self.source = "1s"
        else:
            vals = [c for ts, c in self.bars if ts >= cut][-self.period_min:]
            if len(vals) < self.period_min:
                self.source = None
                return None
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            self.source = "1m"
        std = math.sqrt(var)
        self.std_raw = std
        if self.min_std and std < self.min_std:
            std = self.min_std
        return mean, std

    def problem(self, now: float) -> str:
        cut = self.cutoff(now)
        f1s = sum(1 for ts, _ in self.samples if ts >= cut)
        f1m = sum(1 for ts, _ in self.bars if ts >= cut)
        return (f"bollinger warm-up ({f1s}/{self.need} fresh 1 s samples, "
                f"{f1m}/{self.period_min} fresh one-minute closes)")

    def dump(self) -> dict:
        return {"samples": [[round(t, 3), x] for t, x in self.samples],
                "bars": [[t, x] for t, x in self.bars]}

    def load(self, doc, now: float) -> int:
        if not isinstance(doc, dict):
            return 0
        cut = self.cutoff(now)
        for row in doc.get("bars") or ():
            try:
                t, x = float(row[0]), float(row[1])
            except (TypeError, ValueError, IndexError):
                continue
            if cut <= t <= now and (not self.bars or t > self.bars[-1][0]):
                self.bars.append([t, x])
        for row in doc.get("samples") or ():
            try:
                t, x = float(row[0]), float(row[1])
            except (TypeError, ValueError, IndexError):
                continue
            if cut <= t <= now and t > self._last_t:
                self.samples.append((t, x))
                self._last_t = t
        self._resum()
        return len(self.samples)


def backfill_closes(doc, base: str, quote: str, candles, since: float, until: float,
                    inverted: bool = INVERTED) -> list[tuple[float, float]]:
    """The band's 1-min closes before the bot's own samples, as the live bot
    backfills them: the venue's own 1-min candle close (``[t_ms, o, h, l, c,
    v]``, the market the bot trades) less the anchor at that minute, the ATJ
    Feed's fair value from its minute history (a row is ``[t_ms, fair_usd,
    {ccy: usd}, ...]``). ``[(minute, spread)]`` in the venue's terms, oldest
    first. (The feed's own per-venue rows are NOT used: they are another
    market's book, about a pip off the one traded.)"""
    fair_at = {}
    for r in ((doc or {}).get("rows") or {}).get(base) or []:
        try:
            fair, rate = float(r[1]), float((r[2] or {}).get(quote))
        except (TypeError, ValueError, IndexError):
            continue
        if fair > 0 and rate > 0:
            fair_at[int(float(r[0]) / 1000.0 // 60) * 60] = fair / rate    # quote per base
    out = []
    for c in candles or ():
        try:
            minute, close = int(float(c[0]) / 1000.0 // 60) * 60, float(c[4])
        except (TypeError, ValueError, IndexError):
            continue
        anchor = fair_at.get(minute)
        if anchor is None or close <= 0 or not (since <= minute < until):
            continue
        out.append((float(minute), close - (1.0 / anchor if inverted else anchor)))
    return out


#: a stretch of the bot's minute history longer than this without a row (the
#: bot was stopped) is rebuilt at start, as far back as HISTORY_FILL_MAX_S
HISTORY_GAP_S = 180.0
HISTORY_FILL_MAX_S = 86400.0


def fair_by_minute(doc, base: str, quote: str) -> dict:
    """``{minute: fair}`` from the ATJ Feed's minute history: the feed's
    *base* in *quote* (quote per base), as :func:`backfill_closes` reads it."""
    out = {}
    for r in ((doc or {}).get("rows") or {}).get(base) or []:
        try:
            fair, rate = float(r[1]), float((r[2] or {}).get(quote))
        except (TypeError, ValueError, IndexError):
            continue
        if fair > 0 and rate > 0:
            out[int(float(r[0]) / 1000.0 // 60) * 60] = fair / rate
    return out


def gap_rows(doc, base: str, quote: str, candles, after: float, until: float,
             inverted: bool = INVERTED) -> list[dict]:
    """The bot's minute-history rows (``state_history.jsonl``) for the minutes
    strictly after *after* and before *until* that it did not run: the venue's
    1-min candle close against the ATJ Feed's fair value of that minute — the
    figures the panel's charts read (``fair``, ``spread``: the premium is
    spread / fair), marked ``backfill``. The fair value is the feed's, which
    is the bot's own on the feed backup and what its CME reference is pinned
    to (the offset); no band, no orders: it was not running."""
    fair_at = fair_by_minute(doc, base, quote)
    out = []
    for c in candles or ():
        try:
            minute, close = int(float(c[0]) / 1000.0 // 60) * 60, float(c[4])
        except (TypeError, ValueError, IndexError):
            continue
        anchor = fair_at.get(minute)
        if anchor is None or close <= 0 or not (after < minute + 30 < until):
            continue
        fair = 1.0 / anchor if inverted else anchor
        out.append({"ts": float(minute + 30), "v": {
            "fair": fair, "spread": close - fair, "feed": anchor, "inverted": bool(inverted),
            "backfill": 1}})
    return out


class CmeMakerBot(SingleExchangeBot):

    # ── start / stop ─────────────────────────────────────────────────────────
    def startup(self) -> None:
        super().startup()
        from atjte.engines.arb.ref_feed import DatabentoRefFeed
        from atjte.gateways.atjfeed.client import FeedReference
        now = _now()
        client = f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}"
        self.offset = OffsetModel()
        n = self.offset.load(self._read(OFFSETS_FILE), now)
        if n:
            log(f"offset: {n} sample(s) of the last {OFFSET_WINDOW_S:g} s reloaded "
                f"({self.offset.span_s():.0f} s span)")
        self.band = SpreadBand()
        n = self.band.load(self._read(SPREAD_FILE), now)
        if n or self.band.bars:
            log(f"band: {n} 1 s spread sample(s) and {len(self.band.bars)} 1-min close(s) "
                f"reloaded")
        if self.band.stats(now) is None:
            self._backfill(now)
        self._fill_history(now)
        self._premium = deque()
        self._was_live = None             # unknown: a start is no reopen
        self._blackout_until = 0.0
        self.cme = DatabentoRefFeed(REF_SYMBOL, host=REF_HOST, port=REF_PORT, client=client,
                                    on_ticker=self._wake.set, log=log)
        self.cme.connect()
        self.ref = FeedReference(FEED_SYMBOL, host=FEED_HOST, port=FEED_PORT, client=client,
                                 on_quote=self._wake.set, log=log)
        self.ref.connect()
        ent = ", ".join(f"{f:g} of the cap at -/+{m:g} sigma" for f, m in BB_ENTRY_LADDER)
        exi = ", ".join(f"{f:g} at +/-{m:g} sigma" for f, m in BB_EXIT_LADDER)
        log(f"reference: CME {REF_SYMBOL} ({REF_HOST}:{REF_PORT})"
            + (" inverted" if INVERTED else "")
            + f" + the median of (ATJ Feed {FEED_SYMBOL} - it) over {OFFSET_WINDOW_S:g} s, "
              f"-/+ the feed's half spread; CME stale after {REF_STALE_S:g} s: no quotes")
        log(f"bands: {BB_PERIOD_MIN} min of 1 s spread samples (venue mid - reference, price "
            f"points), sigma >= {BB_MIN_STD:g}; entries {ent}; exits {exi}; clip {SIZE:g}"
            + (f"; zero rule (+/-{BB_ZERO_BAND:g})" if BB_ZERO_RULE else "")
            + (f"; exits within {BB_EXIT_ZERO_LIMIT:g} of 0"
               if BB_EXIT_ZERO_LIMIT is not None else "")
            + f"; taker allowed: entries {ALLOW_TAKER_ENTRY}, exits {ALLOW_TAKER_EXIT}"
            + f"; sessions in {SESSION_TZ}")
        if FEED_BACKUP:
            log(f"ATJ Feed backup: while CME cannot be used (the daily break, the weekend, "
                f"stale, the reopen blackout) the reference is the feed's {FEED_SYMBOL} mid; "
                f"clip {BACKUP_SIZE:g}, sigma >= {BACKUP_MIN_STD:g}")

    def teardown(self) -> None:
        try:
            super().teardown()
        finally:
            for name in ("cme", "ref"):
                lease = getattr(self, name, None)
                if lease is not None:
                    try:
                        lease.disconnect()
                    except Exception:                       # noqa: BLE001
                        pass
            self._save(force=True)

    def _feed_minutes(self):
        """The ATJ Feed gateway's saved minute history (on this machine),
        None without one."""
        if FEED_HOST not in ("127.0.0.1", "localhost"):
            return None
        root = PROJECT_DIR.parent.parent / "gateways" / "atjfeed"
        for g in sorted(root.glob("*/gateway.json")) if root.is_dir() else ():
            cfg = self._read(g) or {}
            if int(cfg.get("listen_port") or 0) == FEED_PORT:
                return self._read(g.parent / "history_1m.json")
        return None

    def _fill_history(self, now: float) -> None:
        """At start: the minutes the bot was not running (its minute history
        has no row for over HISTORY_GAP_S) rebuilt from the venue's 1-min
        candles and the ATJ Feed's minute history, so the panel's charts have
        no hole there (:func:`gap_rows`). Never fatal."""
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        last = None
        try:
            with f.open("rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 65536))
                for ln in fh.read().decode("utf-8", "replace").splitlines():
                    try:
                        last = float(json.loads(ln)["ts"])
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass
        since = max(last if last is not None else 0.0, now - HISTORY_FILL_MAX_S)
        if now - since < HISTORY_GAP_S:
            return
        doc = self._feed_minutes()
        if not doc:
            log("history gap: no ATJ Feed minute history on this machine - not filled")
            return
        candles, start = [], int(since // 60 * 60 * 1000)
        try:
            while start < now * 1000 and len(candles) < 2000:
                page = self.venue.exchange.fetch_ohlcv(SYMBOL_VENUE, "1m", since=start,
                                                       limit=300) or []
                page = [c for c in page if c[0] >= start]
                if not page:
                    break
                candles += page
                start = int(page[-1][0]) + 60_000
        except Exception as e:                               # noqa: BLE001
            log(f"history gap: no {SYMBOL_VENUE} candles ({e}) - not filled")
            if not candles:
                return
        base, quote = (x.split(":")[0] for x in FEED_SYMBOL.split("/"))
        rows = gap_rows(doc, base.upper(), quote.upper(), candles, since, now - 60)
        if not rows:
            log("history gap: the feed's minute history does not cover it - not filled")
            return
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps({"ts": round(r["ts"], 1), "v": r["v"]}) + "\n")
        except OSError as e:
            log(f"history gap: cannot write {HISTORY_NAME}: {e}")
            return
        span = (rows[-1]["ts"] - rows[0]["ts"]) / 60.0 + 1
        log(f"history gap: {len(rows)} minute(s) over {span:.0f} min filled from "
            f"{EXCHANGE_ID} {SYMBOL_VENUE} 1-min candles and the ATJ Feed's fair value")

    def _backfill(self, now: float) -> None:
        """No full band saved: 1-min closes for the minutes before the first
        one kept, from the venue's own 1-min candles less the ATJ Feed's fair
        value at that minute (its gateway's minute history, on this machine)."""
        doc = self._feed_minutes()
        if not doc:
            log("bollinger backfill: no ATJ Feed minute history on this machine - "
                "warming up from live samples")
            return
        band = self.band
        since = band.cutoff(now)
        # every minute of the window but the one running: the bot's own closes
        # win where it has one (2026-12-17: up to its OLDEST saved close only,
        # and after a 2 h stop that close was older than the window - 0 filled,
        # an hour's warm-up)
        until = (now // 60) * 60
        try:
            candles = self.venue.exchange.fetch_ohlcv(SYMBOL_VENUE, "1m",
                                                      since=int(since * 1000), limit=300)
        except Exception as e:                               # noqa: BLE001
            log(f"bollinger backfill: no {SYMBOL_VENUE} candles ({e}) - "
                f"warming up from live samples")
            return
        base, quote = (x.split(":")[0] for x in FEED_SYMBOL.split("/"))
        rows = backfill_closes(doc, base.upper(), quote.upper(), candles, since, until)
        merged = {t: x for t, x in rows}
        merged.update({t: x for t, x in band.bars})
        band.bars.clear()
        band.bars.extend([t, merged[t]] for t in sorted(merged)[-band.bars.maxlen:])
        log(f"bollinger backfill: {len(rows)} 1-min closes ({EXCHANGE_ID} {SYMBOL_VENUE} "
            f"candle close - the ATJ Feed's fair value)")

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write(self, path, doc) -> None:
        try:
            _atomic_write(path, doc)
        except Exception as e:                              # noqa: BLE001
            self.log_once(f"save:{path.name}", f"{path.name} not saved ({e})")

    def _save(self, force: bool = False) -> None:
        now = _now()
        if force or now - self.__dict__.get("_off_saved_t", 0.0) >= OFFSETS_SAVE_S:
            self._off_saved_t = now
            off = self.__dict__.get("offset")
            if off is not None:
                self._write(OFFSETS_FILE, off.dump())
        if force or now - self.__dict__.get("_band_saved_t", 0.0) >= SAVE_S:
            self._band_saved_t = now
            band = self.__dict__.get("band")
            if band is not None:
                self._write(SPREAD_FILE, band.dump())
            prem = self.__dict__.get("_premium")
            if prem is not None:
                cut = now - BB_PERIOD_MIN * 60.0
                while prem and prem[0][0] < cut:
                    prem.popleft()
                self._write(BAND_FILE, {"samples": [[round(t, 3), round(x, 6)]
                                                    for t, x in prem]})

    # ── the inputs ───────────────────────────────────────────────────────────
    def _cme(self) -> tuple[Optional[tuple[float, float]], str]:
        """CME's bid / ask in the venue's terms, or (None, why not)."""
        cme = self.__dict__.get("cme")
        if cme is None:
            return None, f"CME {REF_SYMBOL} not connected"
        if cme.public_reason:
            return None, f"CME {REF_SYMBOL} down: {cme.public_reason}"
        tk = cme.get_ticker()
        if tk is None or not tk.bid or not tk.ask:
            return None, f"no CME {REF_SYMBOL} quote yet"
        if cme.ticker_age_s > REF_STALE_S:
            return None, (f"CME {REF_SYMBOL} unchanged for > {REF_STALE_S:g} s "
                          f"(its daily break or the weekend?)")
        # the quote the gateway hands over at a (re)connect is its LAST one,
        # however old (the break, the weekend), and looks fresh: CME counts
        # only once it has changed since
        now_q = (float(tk.bid), float(tk.ask))
        first = self.__dict__.get("_cme_first")
        if first is None or first[0] is not cme:
            self._cme_first = first = (cme, now_q, False)
        if not first[2]:
            if now_q == first[1]:
                return None, f"CME {REF_SYMBOL} not ticking since the connect"
            self._cme_first = (cme, now_q, True)
        return venue_terms(*now_q), ""

    def _anchor(self) -> tuple[Optional[tuple[float, float]], str]:
        """The ATJ Feed's bid / ask in the venue's terms (its price on both
        sides when it publishes no book), or (None, why)."""
        ref = self.__dict__.get("ref")
        if ref is None:
            return None, "the ATJ Feed is not connected"
        px = ref.price(FEED_MAX_AGE_S)
        if px is None:
            why = ref.problem(FEED_MAX_AGE_S)
            if " old " in why:
                why = f"the feed's {FEED_SYMBOL} quote is stale (> {FEED_MAX_AGE_S:g} s)"
            return None, why
        q = ref.quote() or {}
        try:
            bid, ask = float(q.get("bid")), float(q.get("ask"))
            if not 0 < bid <= ask:
                raise ValueError
        except (TypeError, ValueError):
            bid = ask = float(px)
        return venue_terms(bid, ask), ""

    # ── the model ────────────────────────────────────────────────────────────
    def model(self) -> dict:
        """One look at the inputs (samples the offset): the reference bid /
        ask / mid in the venue's terms, or the problem."""
        now = _now()
        is_open = session_open(now)
        cme, cme_why = self._cme()
        anc, anc_why = self._anchor()
        out = {"bid": None, "ask": None, "mid": None, "problem": "", "session": is_open,
               "cme": cme, "anchor": anc, "cme_problem": cme_why, "feed_problem": anc_why}
        live = is_open and cme is not None
        backup = backup_allowed(is_open)
        if live and self.__dict__.get("_was_live", True) is False and SESSION_REOPEN_BLACKOUT_S:
            self._blackout_until = now + SESSION_REOPEN_BLACKOUT_S
            log(f"reopen: no quotes off CME for {SESSION_REOPEN_BLACKOUT_S / 60:g} min "
                f"(SESSION_REOPEN_BLACKOUT_MIN)"
                + ("; the ATJ Feed backup meanwhile" if backup else ""))
        self._was_live = live
        out["mode"] = None
        # why CME cannot price now ("" = it can)
        no_cme = (f"outside the trading sessions ({SESSION_TZ})" if not is_open
                  else cme_why if cme is None else "")
        if no_cme and not backup:
            out["problem"] = no_cme
            return out
        if anc is None:
            out["problem"] = anc_why
            return out
        anc_mid = (anc[0] + anc[1]) / 2.0
        half = (anc[1] - anc[0]) / 2.0
        if not no_cme:
            src_mid = (cme[0] + cme[1]) / 2.0
            off = self.__dict__.get("offset")
            if off is None:
                off = self.offset = OffsetModel()
            if off.add(now, anc_mid, src_mid):
                self._save()
            if off.offset is None:
                no_cme = off.problem()
            elif backup and now < self.__dict__.get("_blackout_until", 0.0):
                no_cme = "the CME reopen blackout"
            else:
                mid = src_mid + off.offset
                out.update(bid=mid - half, ask=mid + half, mid=mid, mode="cme")
                if abs(mid / anc_mid - 1.0) > MAX_BASIS:
                    out["problem"] = (f"the CME reference is more than {MAX_BASIS * 1e4:g} "
                                      f"bps from the ATJ Feed (state: basis_bps)")
                return out
            if not backup:
                out["problem"] = no_cme
                return out
        # the backup: the feed's own mid, the level the CME reference is held to
        out.update(bid=anc_mid - half, ask=anc_mid + half, mid=anc_mid, mode="feed",
                   backup_reason=no_cme)
        return out

    def signal(self) -> tuple[Optional[dict], str]:
        """The reference and the band (samples the spread once a second), or
        (None, why not quoting)."""
        now = _now()
        m = self.model()
        if m["mid"] is None:
            return None, m["problem"]
        vmid = self.mid()
        if vmid is None:
            return None, "no venue quote"
        x = vmid - m["mid"]
        band = self.__dict__.get("band")
        if band is None:
            band = self.band = SpreadBand()
        if band.add(now, x):
            self.__dict__.setdefault("_premium", deque()).append((now, x / m["mid"] * 1e4))
            self._save()
        if m["problem"]:
            return None, m["problem"]
        if abs(vmid / m["mid"] - 1.0) > MAX_GAP:
            return None, (f"the reference is more than {MAX_GAP * 1e4:g} bps from the "
                          f"venue's mid (state: fair_vs_venue_bps)")
        left = self.__dict__.get("_blackout_until", 0.0) - now
        if left > 0 and m.get("mode") != "feed":
            return None, f"reopen blackout ({left:.0f} s left)"
        bands = band.stats(now)
        if bands is None:
            return None, band.problem(now)
        mean, std = bands
        if m.get("mode") == "feed" and BACKUP_MIN_STD and std < BACKUP_MIN_STD:
            std = BACKUP_MIN_STD
        return {**m, "spread": x, "mean": mean, "std": std}, ""

    # ── caps and funds ───────────────────────────────────────────────────────
    def caps(self) -> tuple[Optional[float], Optional[float]]:
        """(long, short): the day's 50 / 50 split x ALLOCATION_PCT (short =
        the base inventory, long = the rest of the pair's value), else
        MAX_POSITION_UNITS on both sides."""
        v = self.__dict__.get("venue")
        if ALLOCATION_PCT is not None:
            # the split or nothing: no fallback while the balances are unknown
            if self.balances_problem():
                return None, None
            inv, value = float(v.base_inventory), float(v.balance_value)
            pct = ALLOCATION_PCT / 100.0
            return max(0.0, value - inv) * pct, max(0.0, inv) * pct
        cap = None if MAX_POSITION_UNITS is None else float(MAX_POSITION_UNITS)
        return cap, cap

    def balances_problem(self) -> str:
        """Why the account's balances cannot be trusted now ("" = they can):
        never read, the day's 50 / 50 split not taken, or the last good read
        older than BALANCE_MAX_AGE_S."""
        v = self.__dict__.get("venue")
        t = getattr(v, "balances_t", None)
        if t is None:
            return "the balances have not been read yet"
        age = _now() - float(t)
        if age > BALANCE_MAX_AGE_S:
            return f"the balances were last read {age:.0f} s ago (> {BALANCE_MAX_AGE_S:g} s)"
        if ALLOCATION_PCT is not None:
            value = getattr(v, "balance_value", None)
            if not value or value <= 0 or getattr(v, "base_inventory", None) is None:
                return "the day's 50 / 50 split is not known yet"
        return ""

    def position_caps(self, leg: Optional[str] = None):
        if leg:
            return super().position_caps(leg)
        return self.caps()

    def _free(self, side: str, price: float, key: str = "") -> Optional[float]:
        """What the account funds of a *side* order at *price*, in base units
        (None = not known), worked out from the TOTAL balance of the last
        read, so nothing is counted twice:

            total of the coin it spends
            - what this bot's fills of that side spent since the read
            - what its other resting orders of that side lock now

        (the order *key* itself is being placed or re-sized, so it is left
        out), less what the account locks for something else: at the read,
        the total less the free less ALL this bot's resting orders of the side
        (another market's margin: the leftover XAU X-Perp's 12 USDC had every
        whole-balance sell refused once KEEP_FREE_BASE_UNITS was 0,
        2026-12-18). The free balance plus the resting orders counted back was wrong
        between two reads: an order placed after the read was counted both in
        the free balance and as resting, and a fill since the read was not
        taken off at all — the bot bought EUR it had spent (2026-12-16)."""
        v = self.__dict__.get("venue")
        if v is None:
            return None
        read_t = getattr(v, "balances_t", None)
        # a fill booked up to FILL_READ_SLACK_S before the read may not be in
        # it yet: taken off too (erring small)
        since = (read_t or 0.0) - FILL_READ_SLACK_S
        fills = [f for f in (self.__dict__.get("_fills") or []) if f[0] >= since]
        others = [lv for k, lv in (self.__dict__.get("live") or {}).items()
                  if lv.side == side and k != key]
        mine = [lv for lv in (self.__dict__.get("live") or {}).values() if lv.side == side]

        def elsewhere(total, free, own) -> float:
            # locked at the read by no order of this bot's (erring small: an
            # order of ours gone since the read is counted as someone else's
            # until the next read)
            if free is None:
                return 0.0
            return max(float(total) - float(free) - own, 0.0)
        if side == "buy":
            total = getattr(v, "quote_balance", None)
            if total is None:
                return None
            spent = sum(u * px for t, sd, u, px in fills if sd == "buy")
            locked = sum(lv.size * lv.price for lv in others)
            held = elsewhere(total, getattr(v, "free_quote", None),
                             sum(lv.size * lv.price for lv in mine))
            return max(float(total) - spent - locked - held, 0.0) / (price * SPOT_FUNDS_SAFETY)
        total = getattr(v, "base_balance", None)
        if total is None:
            return None
        spent = sum(u for t, sd, u, px in fills if sd == "sell")
        locked = sum(lv.size for lv in others)
        held = elsewhere(total, getattr(v, "free_base", None), sum(lv.size for lv in mine))
        return max(float(total) - spent - locked - held - KEEP_FREE_BASE_UNITS, 0.0)

    def on_fill(self, side: str, units: float, price: float, key: str) -> None:
        """Each fill, for :meth:`_free` (kept until the next balance read
        covers it)."""
        now = _now()
        v = self.__dict__.get("venue")
        read_t = getattr(v, "balances_t", None) or 0.0
        keep = [f for f in (self.__dict__.get("_fills") or [])
                if f[0] >= read_t - FILL_READ_SLACK_S]
        keep.append((now, side, float(units), float(price)))
        self._fills = keep

    # ── quoting ──────────────────────────────────────────────────────────────
    def quotes(self):
        s, why = self.signal()
        if s is None:
            # logged once per reason: the counts in brackets change every second
            self.log_once("fair", f"not quoting: {why.split(' (')[0]}")
            return []
        bal = self.balances_problem()
        if bal:
            self.log_once("fair", f"not quoting: {bal.split(' (')[0]}")
            return []
        cap_long, cap_short = self.caps()
        if cap_long is None or cap_short is None:
            self.log_once("fair", "not quoting: no position cap")
            return []
        if s.get("mode") == "feed":
            self.log_once("fair", "ATJ Feed backup: quoting off the feed - CME not used: "
                          + str(s.get("backup_reason") or "").split(" (")[0])
        else:
            self.log_once("fair", "reference live: quoting")
        pos = self.position()
        venue_min = self.min_order_size()
        tick = self.tick_size
        out = []
        clip = BACKUP_SIZE if s.get("mode") == "feed" else SIZE
        for d in band_orders(pos, s["mean"], s["std"], cap_long, cap_short, venue_min, clip):
            taker = ALLOW_TAKER_EXIT if d.purpose == "exit" else ALLOW_TAKER_ENTRY
            px = safe_tick(d.side, (s["bid"] if d.side == "buy" else s["ask"]) + d.level, tick)
            if px is None:
                continue
            if not taker:                               # post-only: inside the book
                bid, ask, t = self.best_bid(), self.best_ask(), tick or 0.0
                if d.side == "buy" and ask is not None and px >= ask:
                    px = round(ask - t, 12)
                elif d.side == "sell" and bid is not None and px <= bid:
                    px = round(bid + t, 12)
            size = d.size
            room = self._free(d.side, px, d.key)
            if room is not None:
                size = min(size, room)
            whole_exit = d.purpose == "exit" and abs(size - abs(pos)) < 1e-6
            if size < max(MIN_ORDER_UNITS, venue_min) and not whole_exit:
                continue
            out.append(self.quote(d.side, px, size, key=d.key, purpose=d.purpose,
                                  post_only=not taker))
        return out

    def price_age_s(self):
        if self.__dict__.get("_mode") == "feed":
            ref = self.__dict__.get("ref")
            return None if ref is None else ref.age_s()
        cme = self.__dict__.get("cme")
        if cme is None:
            return None
        age = cme.ticker_age_s
        return None if age == float("inf") else age

    def state(self):
        now = _now()
        m = self.model()
        band = self.__dict__.get("band")
        bands = band.stats(now) if band is not None else None
        mid, ref = self.mid(), m["mid"]
        cme = self.__dict__.get("cme")
        age = cme.ticker_age_s if cme is not None else None
        anc = m.get("anchor")
        off = self.__dict__.get("offset")
        cap_long, cap_short = self.caps()
        bps = (lambda x: None if x is None or not ref else x / ref * 1e4)
        mean, std = bands if bands else (None, None)
        feed_mode = m.get("mode") == "feed"
        self._mode = m.get("mode")
        if feed_mode and std is not None and BACKUP_MIN_STD and std < BACKUP_MIN_STD:
            std = BACKUP_MIN_STD
        k = BB_ENTRY_LADDER[0][1]
        lower = None if mean is None else mean - k * std
        upper = None if mean is None else mean + k * std
        problem = m["problem"] or ("" if bands or band is None else band.problem(now))
        if not problem and not feed_mode and now < self.__dict__.get("_blackout_until", 0.0):
            problem = "reopen blackout"
        inv = (lambda b, a: 2.0 / (b + a)) if INVERTED else (lambda b, a: (b + a) / 2.0)
        return {"fair": ref, "ref_bid": m["bid"], "ref_ask": m["ask"],
                "source": m.get("mode") if ref else None, "problem": problem,
                "feed_backup": FEED_BACKUP, "backup_reason": m.get("backup_reason"),
                "session_open": m["session"],
                "spread": None if mid is None or ref is None else mid - ref,
                "bb_mean": mean, "bb_std": std, "bb_lower": lower, "bb_upper": upper,
                "bb_std_raw": band.std_raw if band is not None else None,
                "bb_source": band.source if band is not None else None,
                "bb_mean_bps": bps(mean), "bb_std_bps": bps(std),
                "bb_lower_bps": bps(lower), "bb_upper_bps": bps(upper),
                "bb_samples": len(band.samples) if band is not None else 0,
                "bb_samples_need": SAMPLES_PER_WINDOW,
                "bb_bars": len(band.bars) if band is not None else 0,
                "bb_std_mult": BB_STD_MULT, "bb_exit_std_mult": BB_EXIT_STD_MULT,
                "bb_period_min": BB_PERIOD_MIN,
                "cap_long_units": cap_long, "cap_short_units": cap_short,
                "cme_symbol": REF_SYMBOL,
                "cme_mid": None if m["cme"] is None else inv(*m["cme"]),
                "cme_age_s": None if age in (None, float("inf")) else age,
                "cme_problem": m.get("cme_problem"),
                "feed_symbol": FEED_SYMBOL,
                "feed": None if anc is None else inv(*anc),
                "feed_problem": m.get("feed_problem"),
                "offset": None if off is None else off.offset,
                "offset_bps": None if off is None else bps(off.offset),
                "offset_samples": 0 if off is None else len(off.samples),
                "offset_span_s": 0.0 if off is None else off.span_s(),
                "basis_bps": None if anc is None or ref is None
                else (ref / ((anc[0] + anc[1]) / 2.0) - 1.0) * 1e4,
                "fair_vs_venue_bps": None if mid is None or ref is None
                else (ref / mid - 1.0) * 1e4,
                "inverted": INVERTED, "position": self.position()}
