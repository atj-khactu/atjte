"""The venue's funding RATES over the last 7 days — what the perp has actually
been charging, beside the current rate the ticker carries.

Why: OKX's EEA X-Perp (``XAU/USD:USD-310502``) publishes its CURRENT
period's rate as 0 until the period settles, while every period of the 4
days before 2026-11-20 settled between 0 and +0.022 % per 8 h (about
+12.6 %/yr, longs paying). The current figure alone said "funding costs
nothing"; the history says what the position pays.

:func:`poll` reads the venue's own ``fetch_funding_rate_history`` through the
gateway (a public read) every :data:`POLL_S`, and :func:`summarize` turns the
rows into the heartbeat's ``funding_hist`` block, every rate PER HOUR (the
unit the engine and the panel use for funding). Pure apart from the read.
"""
from __future__ import annotations

import statistics
import time
from typing import Any, Callable, Optional

#: how often the history is re-read (a period settles every 1-8 h)
POLL_S = 1800.0
#: the window the block summarizes
WINDOW_S = 7 * 86400.0
#: rows asked for: OKX serves at most 100 a call — 33 days at 8 h, 4 at 1 h
LIMIT = 100


def _f(v: Any) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def interval_hours(stamps_ms: list[int], default: float = 8.0) -> float:
    """The funding period, from the gaps between settlements (their median,
    rounded to the hour); ``default`` with fewer than two."""
    s = sorted(set(int(t) for t in stamps_ms))
    gaps = [(b - a) / 3_600_000.0 for a, b in zip(s, s[1:]) if b > a]
    if not gaps:
        return default
    h = round(statistics.median(gaps))
    return float(h) if h >= 1 else default


def summarize(rows: list[dict], now_ms: Optional[int] = None,
              window_s: float = WINDOW_S) -> Optional[dict]:
    """CCXT funding-rate-history rows (``timestamp``, ``fundingRate`` per
    period) -> ``{"avg_h", "min_h", "max_h", "last_h", "n", "interval_h",
    "since_ms", "rates": [[ms, rate per period], ...]}`` over the window,
    oldest first; None with no row in it."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    start = now_ms - int(window_s * 1000)
    pts = sorted({int(r["timestamp"]): _f(r.get("fundingRate"))
                  for r in rows or ()
                  if r.get("timestamp") and _f(r.get("fundingRate")) is not None
                  and start <= int(r["timestamp"]) <= now_ms}.items())
    if not pts:
        return None
    ih = interval_hours([t for t, _ in pts])
    per_h = [r / ih for _, r in pts]
    return {"avg_h": sum(per_h) / len(per_h), "min_h": min(per_h), "max_h": max(per_h),
            "last_h": per_h[-1], "n": len(pts), "interval_h": ih,
            "since_ms": pts[0][0], "rates": [[t, r] for t, r in pts]}


def poll(bot: Any, now: float, symbol: str, log: Callable[[str, str], None]) -> None:
    """Refresh ``bot.funding_hist`` (the heartbeat's block) when it is due.
    Perpetual / future markets on a venue whose CCXT class has the read only;
    a failed read keeps the last block and says so once."""
    if not getattr(bot, "is_perp", False):
        return
    if now - float(getattr(bot, "_frates_t", 0.0) or 0.0) < POLL_S:
        return
    bot._frates_t = now
    ex = bot.venue.exchange
    if not (getattr(ex, "has", {}) or {}).get("fetchFundingRateHistory"):
        return
    try:
        rows = ex.fetch_funding_rate_history(symbol, limit=LIMIT)
    except Exception as e:                                  # noqa: BLE001
        log("funding_rates", f"warning: funding-rate history not read "
                             f"({type(e).__name__}: {e})")
        return
    block = summarize(rows or [], int(now * 1000))
    if block is not None:
        bot.funding_hist = block
