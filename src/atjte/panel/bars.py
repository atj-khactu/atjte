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
import math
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


#: the kinds of line a strategy may draw (the chart colours them)
LINE_KINDS = ("high", "level", "low", "stop")
#: at most this many lines from one strategy
MAX_LINES = 40
#: a heartbeat older than this is a stopped bot: its lines are its LAST run's
LINES_FRESH_S = 120.0


def chart_lines(s: data.Strategy) -> tuple[list[dict], bool]:
    """``(lines, live)``: the horizontal price lines the strategy publishes
    in its heartbeat (``state()["chart_lines"]``: ``{price, label, kind}``
    each), checked; *live* when the heartbeat is fresh (else they are the
    last run's)."""
    age, st = data.heartbeat(s)
    raw = ((st.get("custom") or {}).get("chart_lines") if isinstance(st, dict) else None) or []
    out = []
    for x in raw[:MAX_LINES] if isinstance(raw, list) else []:
        if not isinstance(x, dict):
            continue
        try:
            price = float(x.get("price"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        kind = x.get("kind") if x.get("kind") in LINE_KINDS else "level"
        out.append({"price": price, "label": str(x.get("label") or "")[:24], "kind": kind})
    return out, age is not None and age <= LINES_FRESH_S


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def positions(s: data.Strategy) -> dict:
    """The strategy's position in each of its markets (its own, then every
    extra leg the bot reports) and the totals: ``{"rows", "totals", "live",
    "unit"}``. Size and mark from the bot's heartbeat while it runs (else
    the fills on file and no mark); the average entry, realized PnL and fees
    from each market's fills."""
    age, hb = data.heartbeat(s)
    hb = hb if isinstance(hb, dict) else {}
    live = age is not None and age <= LINES_FRESH_S
    v = hb.get("venue") or {}
    markets = [("", s.symbol or v.get("symbol") or "", s.dir, hb.get("pos_units"),
                v.get("bid"), v.get("ask"))]
    for name, lg in (hb.get("legs") or {}).items():
        if isinstance(lg, dict):
            markets.append((str(name), str(lg.get("symbol") or ""), s.dir / "legs" / str(name),
                            lg.get("pos_units"), lg.get("bid"), lg.get("ask")))
    known = {m[0] for m in markets}
    legs_dir = s.dir / "legs"
    if legs_dir.is_dir():                     # a leg of an earlier run (the bot is stopped)
        for d in sorted(legs_dir.iterdir()):
            if d.is_dir() and d.name not in known:
                markets.append((d.name, "", d, None, None, None))
    rows = []
    for leg, sym, folder, hb_pos, bid, ask in markets:
        bid, ask = _num(bid), _num(ask)
        mark = (bid + ask) / 2.0 if live and bid and ask else None
        try:
            rep = reporting.Report(folder).position(mark)
        except Exception:                                    # noqa: BLE001
            rep = {}
        size = _num(hb_pos) if live and _num(hb_pos) is not None else _num(rep.get("pos"))
        size = size or 0.0
        rep_pos = _num(rep.get("pos")) or 0.0
        # the fills and the venue's position agree up to a fee taken in the
        # coin (OKX: a spot buy's fee comes off the BTC bought)
        agrees = (abs(rep_pos - size) <= max(1e-9, abs(size) * FEE_SLACK)
                  and rep_pos * size > 0)
        avg = _num(rep.get("avg_price")) if agrees and size else None
        upnl = (mark - avg) * size if avg is not None and mark is not None else None
        rows.append({"leg": leg or "main", "symbol": sym,
                     "side": "long" if size > 0 else "short" if size < 0 else "flat",
                     "size": size, "avg": avg, "mark": mark,
                     "value": size * mark if mark is not None else None, "upnl": upnl,
                     "realized": _num(rep.get("realized")), "fees": _num(rep.get("fees")),
                     "fills": int(rep.get("fills") or 0)})
    bases = {r["symbol"].split("/")[0] for r in rows if r["symbol"]}
    tot = {"net_size": sum(r["size"] for r in rows) if len(bases) == 1 else None,
           "value": None, "gross": None, "upnl": None,
           "realized": sum(r["realized"] or 0.0 for r in rows),
           "fees": sum(r["fees"] or 0.0 for r in rows)}
    if all(r["value"] is not None for r in rows):
        tot["value"] = sum(r["value"] for r in rows)
        tot["gross"] = sum(abs(r["value"]) for r in rows)
    if all(r["upnl"] is not None or not r["size"] for r in rows) and live:
        tot["upnl"] = sum(r["upnl"] or 0.0 for r in rows)
    return {"rows": rows, "totals": tot, "live": live, "unit": s.unit_label}


#: the most of today's fills sent (newest first); the page shows them 10 at a time
#: fills and position may differ by this fraction (a fee paid in the coin)
FEE_SLACK = 0.005
MAX_FILLS_TODAY = 2000


def open_orders(s: data.Strategy) -> dict:
    """The bot's working orders in every market, from its heartbeat (none
    while it is stopped): ``{"rows", "live"}``."""
    age, hb = data.heartbeat(s)
    hb = hb if isinstance(hb, dict) else {}
    live = age is not None and age <= LINES_FRESH_S
    rows: list[dict] = []
    if live:
        sym = s.symbol or (hb.get("venue") or {}).get("symbol") or ""
        books = [("main", sym, hb.get("orders"))]
        books += [(str(n), str(lg.get("symbol") or ""), lg.get("orders"))
                  for n, lg in (hb.get("legs") or {}).items() if isinstance(lg, dict)]
        for leg, symbol, orders in books:
            for o in orders or []:
                if not isinstance(o, dict):
                    continue
                price, size = _num(o.get("price")), _num(o.get("size"))
                rows.append({"leg": leg, "symbol": symbol, "side": str(o.get("side") or ""),
                             "price": price, "size": size,
                             "value": price * size if price and size else None,
                             "purpose": str(o.get("purpose") or ""),
                             "id": str(o.get("id") or "")})
    return {"rows": rows, "live": live}


def fills_today(s: data.Strategy, now: Optional[float] = None) -> dict:
    """Today's fills (since 00:00 UTC, the engine's day) in every market,
    newest first: ``{"rows", "since", "more"}``."""
    now = time.time() if now is None else now
    since = float(int(now // 86400) * 86400)
    folders = [("main", s.dir)]
    legs_dir = s.dir / "legs"
    if legs_dir.is_dir():
        folders += [(d.name, d) for d in sorted(legs_dir.iterdir()) if d.is_dir()]
    rows: list[dict] = []
    for leg, folder in folders:
        try:
            fills = reporting.Report(folder).fills(since)
        except Exception:                                    # noqa: BLE001
            continue
        for f in fills:
            price, amt = _num(f.get("price")), _num(f.get("amount"))
            rows.append({"ts": _num(f.get("ts")), "leg": leg,
                         "symbol": str(f.get("symbol") or (s.symbol if leg == "main" else "")),
                         "side": str(f.get("side") or "").lower(), "price": price,
                         "size": abs(amt) if amt is not None else None,
                         "value": abs(price * amt) if price and amt else None,
                         "fee": _num(f.get("fee_usd")), "purpose": str(f.get("purpose") or ""),
                         "maker": str(f.get("taker_or_maker") or "")})
    rows.sort(key=lambda r: r["ts"] or 0.0, reverse=True)
    return {"rows": rows[:MAX_FILLS_TODAY], "since": since,
            "more": max(0, len(rows) - MAX_FILLS_TODAY), "total": len(rows)}


#: the newest history rows a line panel gets (about two weeks at one a minute)
HISTORY_ROWS = 20_000


def strategy_tabs(s: data.Strategy, since_ts: float) -> dict:
    """The strategy type's own tabs (:mod:`atjte.strategy_tabs`) with what
    they show: ``{"tabs", "values": {key: value now}, "history": {key:
    [[ts, v], ...]}}`` — values from the heartbeat, history from the
    engine's ``state_history.jsonl`` since *since_ts*."""
    from .. import strategy_tabs as st
    tabs = list(getattr(s.manifest, "tabs", None) or []) if s.manifest is not None else []
    if not tabs:
        return {"tabs": [], "values": {}, "history": {}}
    _age, hb = data.heartbeat(s)
    hb = hb if isinstance(hb, dict) else {}
    values = {k: st.lookup(hb, k) for k in sorted(st.keys(tabs))}
    want = {sr["key"] for tb in tabs for pn in tb["panels"] for sr in pn.get("series") or []}
    history: dict[str, list] = {k: [] for k in want}
    f = reporting.report_dir(s.dir) / "state_history.jsonl"
    if want and f.is_file():
        try:
            lines = f.read_text(encoding="utf-8").splitlines()[-HISTORY_ROWS:]
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
                ts, vals = float(row["ts"]), row.get("v") or {}
            except (ValueError, KeyError, TypeError):
                continue
            if ts < since_ts:
                continue
            for k in want:
                v = vals.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    history[k].append([int(ts), v])
    return {"tabs": tabs, "values": values, "history": history}


def vwap_row(fills: list[dict], label: str) -> dict:
    """Bought and sold, each at its volume-weighted price, and the nets:
    ``net_size`` = bought − sold (base units), ``net_cash`` = sold − bought
    notional (quote currency), ``spread_bps`` = sell VWAP over buy VWAP − 1."""
    out = {"label": label, "fills": 0}
    for side in ("buy", "sell"):
        q = n = 0.0
        for f in fills:
            if str(f.get("side") or "").lower() != side:
                continue
            px, amt = _num(f.get("price")), _num(f.get("amount"))
            if px is None or amt is None:
                continue
            q += abs(amt)
            n += abs(amt) * px
            out["fills"] += 1
        out[side + "_size"] = q
        out[side + "_notional"] = n
        out[side + "_vwap"] = n / q if q > 0 else None
    out["net_size"] = out["buy_size"] - out["sell_size"]
    out["net_cash"] = out["sell_notional"] - out["buy_notional"]
    b, a = out["buy_vwap"], out["sell_vwap"]
    out["spread_bps"] = (a / b - 1.0) * 1e4 if a and b else None
    return out


def vwaps(s: data.Strategy, now: Optional[float] = None) -> dict:
    """The strategy's own market: today's fills (since 00:00 UTC, the
    engine's day) and every fill on file, each as a :func:`vwap_row`."""
    now = time.time() if now is None else now
    try:
        every = reporting.Report(s.dir).fills()
    except Exception:                                        # noqa: BLE001
        every = []
    every = [f for f in every if not f.get("symbol") or f.get("symbol") == s.symbol]
    today = float(int(now // 86400) * 86400)
    return {"symbol": s.symbol, "unit": s.unit_label,
            "rows": [vwap_row([f for f in every if (_num(f.get("ts")) or 0) >= today], "Today"),
                     vwap_row(every, "All fills")]}


#: a strategy type priced off the ATJ Feed names its gateway's port so
FEED_PORT_INPUT, FEED_SYMBOL_INPUT = "FEED_GATEWAY_PORT", "FEED_SYMBOL"


def feed_of(s: data.Strategy) -> Optional[dict]:
    """``{"port", "symbol"}`` of the ATJ Feed gateway the strategy prices
    off (its type has a FEED_GATEWAY_PORT input), else None."""
    m = s.manifest
    if m is None or m.input(FEED_PORT_INPUT) is None:
        return None
    from .. import literals
    vals = literals.read_literals(s.settings_file, names={FEED_PORT_INPUT, FEED_SYMBOL_INPUT})
    out = {}
    for name, key in ((FEED_PORT_INPUT, "port"), (FEED_SYMBOL_INPUT, "symbol")):
        v = vals.get(name)
        inp = m.input(name)
        if v is None and inp is not None and inp.has_default:
            v = inp.default
        out[key] = v
    try:
        out["port"] = int(out["port"])
    except (TypeError, ValueError):
        return None
    return out


def rough_price(ws, s: data.Strategy, feed_usd=None) -> Optional[tuple[float, str]]:
    """A price of one unit of the strategy's coin, for the settings' rough
    USD figures: ``(price, where from)``. The bot's own quote while it runs,
    else the ATJ Feed's fair value (*feed_usd*, a callable), else the last
    cached candle; None when there is none. A USD-pegged quote (USDC, USDT)
    counts as USD: the figures are rough."""
    age, hb = data.heartbeat(s)
    v = (hb or {}).get("venue") or {} if isinstance(hb, dict) else {}
    bid, ask = _num(v.get("bid")), _num(v.get("ask"))
    if age is not None and age <= LINES_FRESH_S and bid and ask:
        return (bid + ask) / 2.0, f"{s.exchange} mid"
    if feed_usd is not None:
        try:
            px = feed_usd()
        except Exception:                                    # noqa: BLE001
            px = None
        if px:
            return float(px), "ATJ Feed"
    for tf in TIMEFRAMES:
        doc = read_cache(ws, s, tf)
        if doc and doc["bars"]:
            px = _num(doc["bars"][-1].get("close"))
            if px:
                return px, f"last {tf} candle"
    return None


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
    lines, lines_live = chart_lines(s)
    return {"lines": lines, "lines_live": lines_live, "positions": positions(s),
            "orders": open_orders(s), "fills_today": fills_today(s), "vwap": vwaps(s),
            "feed": feed_of(s),
            "key": s.key, "label": s.label, "market": s.market, "symbol": s.symbol,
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
