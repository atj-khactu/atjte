"""The Strategy Panel's chart data: the traded market's candles, the
strategy's fills on them, and its PnL by day.

CANDLES come from the strategy's OWN gateway — the one its project trades
through — on a READ-ONLY lease (:func:`atjte.spread_history.venue_client`,
the same path as the Spread History page), never from a venue directly.
The fetch runs in a process of its own::

    python -m atjte.panel.bars <strategy_dir> [--timeframe 1h] [--days 30]

and is kept in ``<workspace>/data/strategy_panel/bars/<exchange>_<symbol>_
<timeframe>.json`` (``[ms, open, high, low, close, volume]`` rows). A
refresh asks only for what is new (from the last bar less two), so a
watched chart costs one small page per :data:`STALE_S`; the cache keeps
:data:`KEEP_DAYS` days. The browser version's server starts it when the
cache is stale (:mod:`atjte.panel.web`).

FILLS and DAILY PnL are the bot's own ``report/`` (:mod:`atjte.reporting`):
:func:`payload` puts it all in one JSON document for the chart, the fills
grouped per (bar, side) into one arrow at their average price.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

from .. import reporting
from .. import spread_history as sh
from .. import workspace as _workspace
from . import data

#: the chart's timeframes and history windows (days)
TIMEFRAMES = ("15m", "1h", "4h", "1d")
DAYS = (7, 30, 90)
DEFAULT_TIMEFRAME, DEFAULT_DAYS = "1h", 30
#: a cache older than this is fetched again (seconds, per timeframe)
STALE_S = {"15m": 60, "1h": 180, "4h": 600, "1d": 1800}
#: how much history a cache keeps
KEEP_DAYS = 120
#: a fetch is refused after this long (the server kills it)
FETCH_TIMEOUT_S = 180


def bar_s(timeframe: str) -> int:
    return sh.TIMEFRAMES[timeframe]


def cache_file(ws, s: data.Strategy, timeframe: str) -> Path:
    raw = f"{s.exchange}_{s.symbol}_{timeframe}"
    name = "".join(c if c.isalnum() or c in "-_" else "-" for c in raw)
    return ws.data_dir / "strategy_panel" / "bars" / f"{name}.json"


def read_cache(ws, s: data.Strategy, timeframe: str) -> Optional[dict]:
    doc = sh.read(cache_file(ws, s, timeframe))
    return doc if isinstance(doc, dict) and isinstance(doc.get("bars"), list) else None


def needs_fetch(ws, s: data.Strategy, timeframe: str, days: int,
                now: Optional[float] = None) -> bool:
    """The cache is missing, older than :data:`STALE_S`, or does not reach
    back *days*."""
    now = time.time() if now is None else now
    doc = read_cache(ws, s, timeframe)
    if not doc or not doc["bars"]:
        return True
    if now - float(doc.get("t") or 0) > STALE_S.get(timeframe, 300):
        return True
    first = doc["bars"][0][0] / 1000.0
    return first > now - days * 86400 + 2 * bar_s(timeframe) and not doc.get("complete_from")


def _gateway_of(s: data.Strategy) -> dict:
    """The strategy's gateway, as its project names it."""
    proj = data._project_literals(s.project_dir)
    opts = proj.get("VENUE_CLIENT_OPTIONS") or {}
    port = opts.get("gateway_port")
    if not isinstance(port, int):
        raise RuntimeError(f"{s.project_dir.name}/project_settings.py names no gateway port")
    return {"gateway_port": port, "account": str(opts.get("account") or proj.get("ACCOUNT")
                                                   or "main"),
            "network": str(opts.get("network") or "")}


def fetch(ws, s: data.Strategy, timeframe: str = DEFAULT_TIMEFRAME,
          days: int = DEFAULT_DAYS, log=print) -> Path:
    """Fetch the candles the cache lacks through the strategy's gateway
    (read-only) and write the cache; returns its path."""
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"timeframe {timeframe!r} is not one of {', '.join(TIMEFRAMES)}")
    step_ms = bar_s(timeframe) * 1000
    now_ms = int(time.time() * 1000)
    want_from = now_ms - int(days) * 86400 * 1000
    prev = read_cache(ws, s, timeframe) or {}
    rows = {int(r[0]): r for r in prev.get("bars") or [] if r}
    if rows and min(rows) <= want_from + 2 * step_ms:
        since = max(rows) - 2 * step_ms                 # only what is new
    else:
        since = want_from                               # (more) history
    gw = _gateway_of(s)
    venue = sh.venue_client(s.exchange, s.symbol, **gw)
    # IBKR: the gateway may wait longer for TWS (as the Spread History
    # fetch); a CCXT gateway gets no params (it would pass them on)
    kw = {"params": {"timeout_s": sh.IBKR_HIST_TIMEOUT_S}} if s.exchange == "ibkr" else {}
    try:
        page = sh.page_venue(
            lambda since_ms, limit: venue.exchange.fetch_ohlcv(
                s.symbol, timeframe, since=since_ms, limit=limit, **kw),
            since, now_ms, step_ms, log=log)
    finally:
        sh._close(venue)
    for r in page:
        if len(r) >= 5 and all(v is not None for v in r[1:5]):
            rows[int(r[0])] = [int(r[0])] + [float(v) for v in r[1:5]] + [
                float(r[5]) if len(r) > 5 and r[5] is not None else 0.0]
    keep_from = now_ms - KEEP_DAYS * 86400 * 1000
    bars = [rows[k] for k in sorted(rows) if k >= keep_from]
    doc = {"exchange": s.exchange, "symbol": s.symbol, "timeframe": timeframe,
           "t": time.time(), "bars": bars,
           # the market has no older bars than these (a fetch from want_from
           # brought nothing before them): do not ask again
           "complete_from": (since == want_from and bool(bars)
                             and bars[0][0] > want_from + 2 * step_ms)
           or bool(prev.get("complete_from"))}
    path = cache_file(ws, s, timeframe)
    path.parent.mkdir(parents=True, exist_ok=True)
    sh.write_atomic(path, doc)
    return path


# ── the chart's document ─────────────────────────────────────────────────────
def markers(fills: list[dict], step_s: int, since_ts: float) -> list[dict]:
    """The fills, one arrow per (bar, side) at their average price, with the
    count and size for the chart's legend."""
    groups: dict[tuple[int, str], list] = {}
    for f in fills:
        try:
            ts, px, amt = float(f["ts"]), float(f["price"]), abs(float(f.get("amount") or 0))
        except (KeyError, TypeError, ValueError):
            continue
        side = str(f.get("side") or "").lower()
        if ts < since_ts or side not in ("buy", "sell") or px <= 0:
            continue
        g = groups.setdefault((int(ts // step_s) * step_s, side), [0, 0.0, 0.0])
        g[0] += 1
        g[1] += amt
        g[2] += px * (amt or 1.0)
    out = []
    for (t, side), (n, amt, pxw) in sorted(groups.items()):
        out.append({"time": t, "side": side, "n": n, "amount": amt,
                    "price": pxw / (amt if amt else n)})
    return out


def daily(s: data.Strategy, since_ts: float) -> list[dict]:
    """``[{date, net, cum}]``: realized PnL by day (the workspace's day), the
    cumulative counted from the strategy's first day, shown from *since_ts*."""
    try:
        rows = reporting.Report(s.dir).daily_pnl().get("days") or []
    except Exception:                                        # noqa: BLE001
        return []
    from .. import clock
    first = clock.day_key(since_ts)
    out, cum = [], 0.0
    for r in sorted((r for r in rows if r.get("date")), key=lambda r: r["date"]):
        net = float(r.get("net") or 0.0)
        cum += net
        if r["date"] >= first:
            out.append({"date": r["date"], "net": net, "cum": cum})
    return out


def payload(ws, s: data.Strategy, timeframe: str, days: int) -> dict:
    """Everything the chart draws, from files only."""
    from .. import clock
    since = time.time() - days * 86400
    doc = read_cache(ws, s, timeframe) or {}
    bars = [{"time": int(r[0] // 1000), "open": r[1], "high": r[2], "low": r[3],
             "close": r[4]} for r in doc.get("bars") or [] if r[0] / 1000.0 >= since]
    try:
        fills = reporting.Report(s.dir).fills(since)
    except Exception:                                        # noqa: BLE001
        fills = []
    fills = [f for f in fills if not f.get("symbol") or f.get("symbol") == s.symbol]
    return {"key": s.key, "label": s.label, "market": s.market, "symbol": s.symbol,
            "unit": s.unit_label, "timeframe": timeframe, "days": days,
            "tz": clock.zone_name(ws), "bars": bars,
            "bars_t": doc.get("t"), "markers": markers(fills, bar_s(timeframe), since),
            "fills": len(fills), "daily": daily(s, since)}


# ── the fetch process ────────────────────────────────────────────────────────
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m atjte.panel.bars",
                                 description="fetch a Single-Exchange strategy's candles "
                                             "through its gateway (read-only) into the "
                                             "Strategy Panel's cache")
    ap.add_argument("strategy_dir", type=Path)
    ap.add_argument("--timeframe", default=DEFAULT_TIMEFRAME, choices=TIMEFRAMES)
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, choices=DAYS)
    args = ap.parse_args(argv)
    ws = _workspace.find()
    target = args.strategy_dir.resolve()
    s = next((x for x in data.strategies(ws).values() if x.dir.resolve() == target), None)
    if s is None:
        print(f"{target} is not a Single-Exchange strategy of {ws.root}", file=sys.stderr)
        return 2
    try:
        path = fetch(ws, s, args.timeframe, args.days, log=lambda m: print(m, flush=True))
    except Exception as e:                                   # noqa: BLE001
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    doc = read_cache(ws, s, args.timeframe) or {}
    print(f"{len(doc.get('bars') or [])} bars in {path}")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
