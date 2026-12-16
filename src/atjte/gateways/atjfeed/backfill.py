"""The day's minute history the feed missed (it was not running), rebuilt
from the venues' public 1 m candles.

Every market the feed reads (its venues' markets for its coins, and the
USDT/USD, USDC/USD rate legs) is fetched as 1 m candles through ccxt's
public REST API, from the start of the UTC day. Each missing minute is then
aggregated exactly as the live feed is: every market's close goes through
its venue's own :meth:`Venue.upd` (a market listed upside down is turned
over, its volume put in the coin) into a fresh :class:`Aggregator` with the
feed's settings, whose snapshot is the minute's row. So a backfilled row
differs from a live one only in what a candle cannot say:

- a market's bid and ask are both its close (no spread);
- a market's weight is its volume over the day so far, scaled to 24 h (the
  live feed takes the venue's rolling 24 h figure);
- a market without a trade in a minute keeps its last close for up to
  :data:`CARRY_S`.

The daemon runs it at start and then every :data:`EVERY_S`, so a gap in
the day (every venue down for a while, the machine asleep) is filled too.
The last :data:`RECENT_S` are left to the live feed, and a minute the
candles cannot fill is tried :data:`TRIES` times at most.

Nothing here touches the live feed but the merge (the upstream's own lock).
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .aggregate import Aggregator
from .venues import ALL_VENUES

#: our venue name -> ccxt's exchange id (public endpoints only)
CCXT_IDS = {"binance": "binance", "okx": "okx", "bybit": "bybit",
            "coinbase": "coinbaseexchange", "bitget": "bitget", "kraken": "kraken",
            "gate": "gate", "htx": "htx", "hyperliquid": "hyperliquid",
            "bitstamp": "bitstamp"}
#: candles a request asks for
PAGE = {"binance": 1000, "bitstamp": 1000, "kraken": 720, "okx": 300}
MINUTE_MS = 60_000
#: a market's last close stands in for a minute without a trade this long
CARRY_S = 300
#: a minute's bid / ask around its close (the aggregate needs bid < ask)
_EPS = 1e-9
#: how often the daemon looks for gaps
EVERY_S = 300
#: the latest minutes, left to the live feed (it may still record them)
RECENT_S = 120
#: attempts at a minute the candles do not fill (no market traded, a venue down)
TRIES = 3
#: gaps closer than this are fetched as one span
JOIN_MS = 30 * MINUTE_MS

#: venue -> its ccxt exchange, markets loaded (kept between runs)
_EXCHANGES: dict = {}


def day_start_ms(now: float) -> int:
    return int(now // 86400 * 86400 * 1000)


def _ccxt_symbol(ex, native: str) -> Optional[str]:
    """ccxt's unified symbol for a venue's native (websocket) symbol."""
    by_id = getattr(ex, "markets_by_id", None) or {}
    for key in (native, native.upper(), native.lower(), native.replace("/", "")):
        hit = by_id.get(key)
        if isinstance(hit, list) and hit:
            hit = hit[0]
        if isinstance(hit, dict) and hit.get("symbol"):
            return hit["symbol"]
    for sym, m in (ex.markets or {}).items():
        info = m.get("info") or {}
        if native in (info.get("wsname"), info.get("altname")) and m.get("spot", True):
            return sym
    sym = native.replace("-", "/")
    return sym if sym in (ex.markets or {}) else None


def fetch_candles(venue: str, natives: list[str], since_ms: int, until_ms: int,
                  log: Callable[[str], None]) -> dict[str, list]:
    """``{native: [[t_ms, o, h, l, c, v], ...]}`` from *since_ms* (a market
    ccxt cannot place is left out, and said)."""
    out: dict[str, list] = {}
    ex = _EXCHANGES.get(venue)
    if ex is None:
        import ccxt
        ex = getattr(ccxt, CCXT_IDS[venue])({"enableRateLimit": True, "timeout": 15000})
        try:
            ex.load_markets()
        except Exception as e:                               # noqa: BLE001
            log(f"backfill: {venue}: markets not loaded ({type(e).__name__}: {e})")
            return out
        _EXCHANGES[venue] = ex
    page = PAGE.get(venue, 300)
    for native in natives:
        sym = _ccxt_symbol(ex, native)
        if sym is None:
            log(f"backfill: {venue} {native}: not a market ccxt lists")
            continue
        rows, since = [], since_ms
        try:
            while since < until_ms:
                batch = ex.fetch_ohlcv(sym, "1m", since=since, limit=page)
                batch = [b for b in batch or [] if b and b[0] >= since]
                if not batch:
                    break
                rows += batch
                nxt = batch[-1][0] + MINUTE_MS
                if nxt <= since:
                    break
                since = nxt
        except Exception as e:                               # noqa: BLE001
            log(f"backfill: {venue} {sym}: {type(e).__name__}: {e}")
        if rows:
            out[native] = rows
    return out


def build_rows(base: str, venues: dict, candles: dict, minutes: list[int], *,
               stale_s: float, outlier_bps: float, min_vol_usd: float) -> list[tuple]:
    """The feed's history rows ``(t_ms, price_usd, rates, books, n_used)``
    for *minutes* (their open times, ms), from ``candles[(venue, native)]``.
    Pure (unit-tested)."""
    # each market's close by minute, and its day's volume scaled to 24 h
    closes: dict[tuple, dict[int, float]] = {}
    vol24: dict[tuple, float] = {}
    for key, rows in candles.items():
        rows = [r for r in rows if r and r[4]]
        if not rows:
            continue
        closes[key] = {int(r[0]) // MINUTE_MS * MINUTE_MS: float(r[4]) for r in rows}
        span = max(rows[-1][0] - rows[0][0] + MINUTE_MS, 3600_000)
        vol24[key] = sum(float(r[5] or 0.0) for r in rows) * 86400_000 / span
    out = []
    for t in minutes:
        end = t + MINUTE_MS - 1000
        agg = Aggregator([base], stale_s=stale_s, outlier_bps=outlier_bps,
                         min_vol_usd=min_vol_usd, clock=lambda: end / 1000)
        for (vname, native), by_min in closes.items():
            px = by_min.get(t)
            if px is None:                      # no trade this minute: the last close, briefly
                for back in range(1, CARRY_S // 60 + 1):
                    px = by_min.get(t - back * MINUTE_MS)
                    if px is not None:
                        break
            if px is None:
                continue
            v = venues[vname]
            agg.on_state(vname, True)
            u = v.upd(native, px * (1 - _EPS), px * (1 + _EPS), vol24.get((vname, native)))
            if u is None:
                continue
            agg.on_update(u)
        snap = agg.snapshot(base)
        if not snap.get("price"):
            continue
        books = {f"{r['venue']}|{r['symbol']}": (r["bid"], r["ask"])      # as the live feed keeps them
                 for r in snap["markets"]
                 if r["bid"] and r["ask"] and r["status"] not in ("disconnected", "stale", "no quote")}
        rates = {q: float(r.get("rate") or 1.0) for q, r in (snap.get("rates") or {}).items()}
        out.append((end, snap["price"], rates, books, snap["n_used"]))
    return out


def missing_minutes(have_ms: list[int], start_ms: int, now_ms: int,
                    recent_ms: int = 0) -> list[int]:
    """The minutes of [start, now − recent) — the one under way excluded —
    with no row."""
    have = {t // MINUTE_MS * MINUTE_MS for t in have_ms}
    last = (now_ms - recent_ms) // MINUTE_MS * MINUTE_MS
    return [t for t in range(start_ms, last, MINUTE_MS) if t not in have]


def spans(minutes: list[int], join_ms: int = JOIN_MS) -> list[list[int]]:
    """*minutes* (sorted) in runs: a new run where the gap passes *join_ms*."""
    out: list[list[int]] = []
    for t in minutes:
        if out and t - out[-1][-1] <= join_ms:
            out[-1].append(t)
        else:
            out.append([t])
    return out


def run(up, log: Callable[[str], None], now: Optional[float] = None,
        tries: Optional[dict] = None, recent_s: float = 0.0) -> int:
    """Fill the feed's minute history for the UTC day so far: the minutes it
    has no row for (but the last *recent_s*). *tries* ((coin, minute) -> attempts,
    kept by the caller between runs) skips a minute tried :data:`TRIES`
    times. Returns the rows added."""
    now = time.time() if now is None else now
    start, now_ms = day_start_ms(now), int(now * 1000)
    tries = {} if tries is None else tries
    for k in [k for k in tries if k[1] < start]:           # yesterday's: forgotten
        del tries[k]
    added = 0
    for base in up.bases:
        with up._lock:
            have = [r[0] for r in up._min[base]]
        minutes = [t for t in missing_minutes(have, start, now_ms, int(recent_s * 1000))
                   if tries.get((base, t), 0) < TRIES]
        if not minutes:
            continue
        venues = {n: ALL_VENUES[n]([base], log) for n in up.venue_names if n in CCXT_IDS}
        rows: list[tuple] = []
        n_markets = 0
        for run_min in spans(minutes):
            candles: dict[tuple, list] = {}
            lead = run_min[0] - CARRY_S * 1000              # the last close before the gap
            for vname, v in venues.items():
                natives = [n for n, (b, _s, q) in v.markets.items() if b == base or q == "RATE"]
                for native, got in fetch_candles(vname, natives, lead, run_min[-1] + MINUTE_MS,
                                                 log).items():
                    candles[(vname, native)] = got
            n_markets = max(n_markets, len(candles))
            rows += build_rows(base, venues, candles, run_min, stale_s=up.agg.stale_s,
                               outlier_bps=up.agg.outlier_bps, min_vol_usd=up.agg.min_vol_usd)
        filled = {r[0] // MINUTE_MS * MINUTE_MS for r in rows}
        for t in minutes:
            if t not in filled:
                tries[(base, t)] = tries.get((base, t), 0) + 1
        if rows:
            with up._lock:
                merged = {r[0] // MINUTE_MS: r for r in rows}
                merged.update({r[0] // MINUTE_MS: r for r in up._min[base]})    # live rows win
                q = up._min[base]
                keep = sorted(merged.values(), key=lambda r: r[0])[-q.maxlen:]
                q.clear()
                q.extend(keep)
        added += len(rows)
        log(f"backfill: {base}: {len(rows)} of {len(minutes)} missing minute(s) of today "
            f"rebuilt from {n_markets} market(s)' 1 m candles")
    return added
