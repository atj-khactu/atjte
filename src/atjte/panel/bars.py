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
from . import hl_ctx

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


#: one Report a folder, kept: its fills are read again only when the file
#: grows (a new Report each request re-read every fill: 2026-12-16, 5 reads
#: of 55k lines a chart request on the USDC/EUR bot)
_REPORTS: dict = {}


def _report(folder) -> "reporting.Report":
    key = str(folder)
    rep = _REPORTS.get(key)
    if rep is None:
        rep = _REPORTS[key] = reporting.Report(Path(folder))
    return rep


#: folder -> (signature, rows): the realized PnL by day replays every fill,
#: so it is kept until the trades file changes or the day turns
_DAILY: dict = {}


def _daily_rows(folder, today: str) -> list:
    f = Path(folder) / reporting.TRADES_FILE
    try:
        st = f.stat()
        sig = (st.st_size, st.st_mtime_ns, today)
    except OSError:
        sig = (None, None, today)
    hit = _DAILY.get(str(folder))
    if hit is not None and hit[0] == sig:
        return hit[1]
    rows = _report(folder).daily_pnl().get("days") or []
    _DAILY[str(folder)] = (sig, rows)
    return rows


def daily(s: data.Strategy, since_ts: float) -> list[dict]:
    """``[{date, net, cum}]``: realized PnL by day (the workspace's day), the
    cumulative counted from the strategy's first day, shown from *since_ts*."""
    from .. import clock
    try:
        rows = _daily_rows(s.dir, clock.day_key())
    except Exception:                                        # noqa: BLE001
        return []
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


#: CME month codes (F = January … Z = December)
MONTH_CODES = "FGHJKMNQUVXZ"
#: equity index futures: they settle to the opening print of the third
#: Friday of the contract month, 09:30 New York (MES, ES, NQ …)
THIRD_FRIDAY_ROOTS = {"ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM", "EMD", "NKD", "MNK"}
#: COMEX gold: trading ends the third-last business day of the contract
#: month (GC, MGC), or of the month BEFORE it (1OZ: True). Business days
#: here are Monday-Friday: an exchange holiday in those days moves the real
#: date a day earlier.
GOLD_ROOTS = {"GC": False, "MGC": False, "1OZ": True}
#: closer than this to expiry the implied rate is noise: not shown
IMPLIED_MIN_DAYS = 0.5


def future_expiry(symbol: str, today=None):
    """An equity index or COMEX gold future's expiry moment (UTC) from its
    symbol: the CME code (``ESH7``, ``MESH27``, ``1OZG7``) or IBKR's hedge
    name (``MES202703``, ``1OZ202702``); None for any other contract (its
    expiry rule is not known here)."""
    import datetime as dt
    import re
    from zoneinfo import ZoneInfo
    sym = str(symbol or "").strip().upper()
    m = re.fullmatch(r"([A-Z0-9]*?[A-Z])(\d{4})(\d{2})", sym)
    if m:
        root, year, month = m.group(1), int(m.group(2)), int(m.group(3))
    else:
        m = re.fullmatch(r"([A-Z0-9]*?[A-Z])([FGHJKMNQUVXZ])(\d{1,2})", sym)
        if not m:
            return None
        root, month = m.group(1), MONTH_CODES.index(m.group(2)) + 1
        today = today or dt.datetime.now(dt.timezone.utc).date()
        d = int(m.group(3))
        year = 2000 + d if len(m.group(3)) == 2 else today.year // 10 * 10 + d
        if year < today.year - 1:
            year += 10
    if not 1 <= month <= 12:
        return None
    if root in GOLD_ROOTS:
        # the third-last business day of the contract month (1OZ: of the
        # month BEFORE it), at COMEX gold's 13:30 New York settlement
        if GOLD_ROOTS[root]:
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)
        day = dt.date(year + month // 12, month % 12 + 1, 1)
        left = 3
        while left:
            day -= dt.timedelta(days=1)
            if day.weekday() < 5:
                left -= 1
        t = dt.datetime(day.year, day.month, day.day, 13, 30,
                        tzinfo=ZoneInfo("America/New_York"))
        return t.astimezone(dt.timezone.utc)
    if root not in THIRD_FRIDAY_ROOTS:
        return None
    first = dt.date(year, month, 1)
    friday = first + dt.timedelta(days=(4 - first.weekday()) % 7 + 14)
    t = dt.datetime(friday.year, friday.month, friday.day, 9, 30,
                    tzinfo=ZoneInfo("America/New_York"))
    return t.astimezone(dt.timezone.utc)


def implied_rate(future: float, spot: float, expiry, now: Optional[float] = None
                 ) -> Optional[dict]:
    """The future's ANNUAL implied rate over the index, its cost of carry:
    ``(future / spot − 1) × 365 / days to expiry`` (a fraction; interest
    less dividends for an equity index). None without prices, or in the
    last :data:`IMPLIED_MIN_DAYS`."""
    if not future or not spot or future <= 0 or spot <= 0 or expiry is None:
        return None
    now = time.time() if now is None else now
    days = (expiry.timestamp() - now) / 86400.0
    if days < IMPLIED_MIN_DAYS:
        return None
    return {"rate": (future / spot - 1.0) * 365.0 / days, "days": days,
            "basis": future - spot}


def carry_of(s: data.Strategy, hb: dict, hl: Optional[dict]) -> Optional[dict]:
    """The implied rate of the future a strategy prices off (its state's
    ``future_symbol`` / ``future_mid``, else a Cross-Exchange strategy's
    hedge), over the index: the Hyperliquid perp's oracle, else the bot's
    own ``oracle``, else the perp's own mid."""
    c = hb.get("custom") if isinstance(hb.get("custom"), dict) else {}
    sym, fut = c.get("future_symbol"), _num(c.get("future_mid"))
    h = hb.get("mt5")
    if (not sym or fut is None) and isinstance(h, dict):
        # a Cross-Exchange strategy hedged on a future (MES on IBKR): its hedge
        sym, fut = h.get("symbol"), _num(h.get("mid"))
    if not sym or fut is None:
        return None
    v = hb.get("venue") if isinstance(hb.get("venue"), dict) else {}
    bid, ask = _num(v.get("bid")), _num(v.get("ask"))
    spot, src = (hl or {}).get("oracle"), "the index (Hyperliquid's oracle)"
    if not spot and _num(c.get("oracle")):
        spot, src = _num(c.get("oracle")), "the index (the bot's oracle)"
    if not spot and bid and ask:
        # Hyperliquid unread: the perp's own mid, a few bp off the index
        spot, src = (bid + ask) / 2.0, "the perp's mid"
    exp = future_expiry(str(sym))
    r = implied_rate(fut, spot, exp)
    if r is None:
        return None
    r.update(symbol=str(sym), future=fut, spot=spot, spot_source=src,
             expiry=exp.date().isoformat())
    return r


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
    h = hb.get("mt5")
    hedge_leg = None
    if s.cross and isinstance(h, dict) and h.get("symbol"):
        # the hedge (2026-12-18): its position in the strategy's own units
        # (mt5_net_units: the arb engine's), so the total is the net exposure
        hedge_leg = ("hedge", str(h["symbol"]), None, hb.get("mt5_net_units"),
                     h.get("bid"), h.get("ask"))
        markets.append(hedge_leg)
    known = {m[0] for m in markets}
    legs_dir = s.dir / "legs"
    if legs_dir.is_dir():                     # a leg of an earlier run (the bot is stopped)
        for d in sorted(legs_dir.iterdir()):
            if d.is_dir() and d.name not in known:
                markets.append((d.name, "", d, None, None, None))
    # the perp's current funding rate and its oracle (Hyperliquid's public
    # figures, 2026-12-18), and the reference future's implied rate
    hl = (hl_ctx.get(s.symbol) if s.exchange == "hyperliquid" and ":" in (s.symbol or "")
          else None)
    carry = carry_of(s, hb, hl) if live else None
    rows = []
    for leg, sym, folder, hb_pos, bid, ask in markets:
        bid, ask = _num(bid), _num(ask)
        mark = (bid + ask) / 2.0 if live and bid and ask else None
        try:
            if folder is None:
                raise LookupError("no fills of its own on file")
            report = _report(folder)
            rep = report.position(mark)
            # the venue's funding payments the bot booked (the engine's
            # _read_funding): + received, - paid; and when the record begins
            fund_rows = report.funding()
            funding = sum(float(f.get("usd") or 0.0) for f in fund_rows) if fund_rows else None
            fills = report.fills()
            since = float(fills[0]["ts"]) if fills else None
        except Exception:                                    # noqa: BLE001
            rep, funding, since = {}, None, None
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
                     "funding": funding, "since": since,
                     "fills": int(rep.get("fills") or 0),
                     "funding_rate": None, "implied": None})
    if rows and hl is not None:
        rows[0]["funding_rate"] = {"yr": hl["funding_yr"], "h": hl["funding_h"]}
    if rows and carry is not None:
        rows[0]["implied"] = carry
    bases = {r["symbol"].split("/")[0] for r in rows if r["symbol"] and r["leg"] != "hedge"}
    tot = {"net_size": sum(r["size"] for r in rows) if len(bases) == 1 else None,
           "value": None, "gross": None, "upnl": None,
           "realized": sum(r["realized"] or 0.0 for r in rows),
           "fees": sum(r["fees"] or 0.0 for r in rows),
           "funding": (sum(r["funding"] or 0.0 for r in rows)
                       if any(r["funding"] is not None for r in rows) else None),
           "since": min((r["since"] for r in rows if r["since"]), default=None)}
    if all(r["value"] is not None for r in rows):
        tot["value"] = sum(r["value"] for r in rows)
        tot["gross"] = sum(abs(r["value"]) for r in rows)
    if all(r["upnl"] is not None or not r["size"] for r in rows) and live:
        tot["upnl"] = sum(r["upnl"] or 0.0 for r in rows)
    return {"rows": rows, "totals": tot, "live": live, "unit": s.unit_label}


#: a strategy type's own Overview options (its manifest's ``"panel"`` object),
#: each off unless the type names it:
#:   "holdings": "assets"   the ASSETS pane (both currencies' balances) in
#:                          place of POSITIONS: a spot maker whose two
#:                          currencies are both its inventory
#:   "book_sizes": "k"      the order book's sizes in thousands (9.5k)
#:   "even_charts": true    the fair value charts at even heights
#:   "band": "bollinger"    the bot's Bollinger band (its heartbeat's bb_*)
#:                          drawn on the fair value charts
PANEL_OPTIONS = {"holdings": ("assets",), "book_sizes": ("k",), "even_charts": (True,),
                 "band": ("bollinger", "fair")}


def panel_options(s: data.Strategy) -> dict:
    """The type's Overview options it names, of :data:`PANEL_OPTIONS`."""
    raw = getattr(getattr(s, "manifest", None), "raw", None) or {}
    opts = raw.get("panel") if isinstance(raw, dict) else None
    if not isinstance(opts, dict):
        return {}
    return {k: v for k, v in opts.items() if v in PANEL_OPTIONS.get(k, ())}


def holds_assets(s: data.Strategy) -> bool:
    """The strategy's type shows ASSETS instead of positions."""
    return panel_options(s).get("holdings") == "assets"


#: the account's balances count as live while the gateway wrote them this recently
ASSETS_FRESH_S = 120.0


def assets(ws, s: data.Strategy, gws: Optional[list] = None,
           now: Optional[float] = None) -> Optional[dict]:
    """The balances of the strategy's two currencies on its account, as its
    gateway publishes them (``account_state.json``): ``{"rows": [{"ccy",
    "total", "free", "used", "value", "share"}], "totals": {"value"},
    "quote", "mark", "live", "age_s", "account", "gateway"}``, every value
    in the QUOTE currency at the bot's mid (None while it is stopped). None
    when the strategy has no symbol or its gateway publishes no account."""
    if not s.symbol or "/" not in s.symbol:
        return None
    base, quote = s.symbol.split("/")[0], s.symbol.split("/")[1].split(":")[0]
    gws = data.gateways(ws) if gws is None else gws
    g = next((g for g in data.for_venue(gws, s.exchange)
              if g.serves(getattr(s, "gateway_host", "127.0.0.1"), s.gateway_port)), None)
    doc = (g.accounts_doc if g is not None else None) or {}
    name = s.account or "main"
    acc = next((a for a in doc.get("accounts") or [] if (a.get("account") or "main") == name),
               None)
    if acc is None:
        return None
    now = time.time() if now is None else now
    t = _num(doc.get("t"))
    age = now - t if t else None
    hb_age, hb = data.heartbeat(s)
    v = (hb or {}).get("venue") or {} if isinstance(hb, dict) else {}
    bid, ask = _num(v.get("bid")), _num(v.get("ask"))
    mark = (bid + ask) / 2.0 if hb_age is not None and hb_age <= LINES_FRESH_S and bid and ask \
        else None
    bals = {str(b.get("currency") or "").upper(): b for b in acc.get("balances") or []}
    rows = []
    for ccy, px in ((base.upper(), mark), (quote.upper(), 1.0)):
        b = bals.get(ccy) or {}
        total = _num(b.get("total")) or 0.0
        used = _num(b.get("used")) or 0.0
        free = _num(b.get("free"))
        rows.append({"ccy": ccy, "total": total, "free": total - used if free is None else free,
                     "used": used, "value": total * px if px is not None else None})
    tot = sum(r["value"] for r in rows) if all(r["value"] is not None for r in rows) else None
    for r in rows:
        r["share"] = r["value"] / tot if tot and r["value"] is not None else None
    return {"rows": rows, "totals": {"value": tot}, "quote": quote.upper(), "mark": mark,
            "live": age is not None and age <= ASSETS_FRESH_S, "age_s": age,
            "account": name, "gateway": g.name if g is not None else "",
            # the whole account's NAV over the UTC day, net of transfers
            # (:mod:`atjte.gateways.nav_day`), where its gateway keeps it
            "nav_day": acc.get("nav_day") if isinstance(acc.get("nav_day"), dict) else None,
            "nav_history": [r for r in acc.get("nav_history") or [] if isinstance(r, dict)]}


def nav_days(a: Optional[dict], since_ts: float) -> Optional[dict]:
    """The PnL tab's days from the account's NAV (:mod:`atjte.gateways.nav_day`):
    each closed day, then today so far. ``{"currency", "days": [{"date",
    "pnl", "nav0", "nav_close", "flows_net", "midnight", "since", "live",
    "usd_per_eur"}]}``; None when the gateway keeps no NAV."""
    if not a or not isinstance(a.get("nav_day"), dict):
        return None
    today = a["nav_day"]
    rows = []
    for r in a.get("nav_history") or []:
        rows.append({"date": r.get("day"), "pnl": _num(r.get("pnl")), "nav0": _num(r.get("nav0")),
                     "nav_close": _num(r.get("nav_close")), "flows_net": _num(r.get("flows_net")),
                     "midnight": bool(r.get("midnight")), "since": _num(r.get("since")),
                     "live": False, "usd_per_eur": _num((r.get("usd_per") or {}).get("EUR"))})
    rows = [r for r in rows if r["date"] != today.get("day")]
    rows.append({"date": today.get("day"), "pnl": _num(today.get("pnl")),
                 "nav0": _num(today.get("nav0")), "nav_close": _num(today.get("nav")),
                 "flows_net": _num(today.get("flows_net")), "midnight": bool(today.get("midnight")),
                 "since": _num(today.get("since")), "live": True,
                 "usd_per_eur": _num((today.get("usd_per") or {}).get("EUR"))})
    # no rate from the gateway (one started before it kept them): a USD
    # stablecoin's mark in EUR is the rate, near enough
    mark = _num(a.get("mark"))
    base = str((a.get("rows") or [{}])[0].get("ccy") or "").upper()
    if rows[-1]["usd_per_eur"] is None and mark and a.get("quote") == "EUR" \
            and base in ("USDC", "USDT", "USD"):
        rows[-1]["usd_per_eur"] = 1.0 / mark
    cut = time.strftime("%Y-%m-%d", time.gmtime(since_ts))
    rows = sorted((r for r in rows if r["date"] and r["date"] >= cut), key=lambda r: r["date"])
    return {"currency": today.get("currency") or "USD", "tz": today.get("tz") or "UTC",
            "days": rows}


#: the most of today's fills sent (newest first); the page shows them 10 at a time
#: fills and position may differ by this fraction (a fee paid in the coin)
FEE_SLACK = 0.005
MAX_FILLS_TODAY = 2000


def risk_limits(s: data.Strategy) -> Optional[dict]:
    """The day's risk limits from the bot's heartbeat (None while it is
    stopped or reports none): each limit, where the day stands, and what is
    left before it trips. ``{"rows": [{"name", "now", "limit", "left",
    "used_pct", "note"}], "ccy", "halted", "disabled"}``."""
    age, hb = data.heartbeat(s)
    if not isinstance(hb, dict) or age is None or age > LINES_FRESH_S:
        return None
    r = hb.get("risk") if isinstance(hb.get("risk"), dict) else {}
    if not r:
        return None
    pnl, rows = _num(r.get("pnl")), []
    ccy = str(r.get("quote_ccy") or "")
    dd_lim, peak = _num(r.get("drawdown_limit")), _num(r.get("drawdown_peak"))
    if r.get("max_daily_drawdown") not in (None, "", 0, False):
        dd = None if pnl is None else max(0.0, (peak if peak is not None else 0.0) - pnl)
        setting = r.get("max_daily_drawdown")
        rows.append({"name": "Trailing daily loss (drawdown from today's high)",
                     "now": dd, "limit": dd_lim,
                     "left": None if dd is None or dd_lim is None else dd_lim - dd,
                     "used_pct": None if dd is None or not dd_lim else 100.0 * dd / dd_lim,
                     "note": f"{setting} of {_num(r.get('drawdown_capital')) or 0:,.0f} {ccy}"
                             f" · high {0.0 if peak is None else peak:+,.2f} · halts trading"
                     if dd_lim else f"{setting}: the day's capital not known yet"})
    loss = _num(r.get("max_daily_loss"))
    if loss:
        now = None if pnl is None else max(0.0, -pnl)
        rows.append({"name": "Daily loss", "now": now, "limit": loss,
                     "left": None if now is None else loss - now,
                     "used_pct": None if now is None else 100.0 * now / loss,
                     "note": f"PnL today {0.0 if pnl is None else pnl:+,.2f} · close-only"})
    vol_cap = _num(r.get("max_daily_volume"))
    if vol_cap:
        vol = _num(r.get("cap_volume"))
        vol = _num(r.get("volume")) if vol is None else vol
        rows.append({"name": "Volume traded", "now": vol, "limit": vol_cap,
                     "left": None if vol is None else vol_cap - vol,
                     "used_pct": None if vol is None else 100.0 * vol / vol_cap,
                     "note": "stops trading" if r.get("daily_volume_action") == "stop"
                             else "close-only"})
    return {"rows": rows, "ccy": ccy, "day": r.get("day"), "halted": r.get("halted"),
            "disabled": r.get("trading_disabled")}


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
            fills = _report(folder).fills(since)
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
        every = _report(s.dir).fills()
    except Exception:                                        # noqa: BLE001
        every = []
    every = [f for f in every if not f.get("symbol") or f.get("symbol") == s.symbol]
    today = float(int(now // 86400) * 86400)
    return {"symbol": s.symbol, "unit": s.unit_label,
            "rows": [vwap_row([f for f in every if (_num(f.get("ts")) or 0) >= today], "Today"),
                     vwap_row(every, "All fills")]}


#: a strategy type priced off the ATJ Feed names its gateway's port so
FEED_PORT_INPUT, FEED_SYMBOL_INPUT = "FEED_GATEWAY_PORT", "FEED_SYMBOL"
FEED_HOST_INPUT = "FEED_GATEWAY_HOST"
#: a type that can price off something else than the feed says which in this
#: input; only its "atj_feed" value makes it a feed strategy (its symbol then
#: in ORACLE_SYMBOL when it has no FEED_SYMBOL)
ORACLE_SOURCE_INPUT, ORACLE_SYMBOL_INPUT = "ORACLE_SOURCE", "ORACLE_SYMBOL"


def feed_of(s: data.Strategy) -> Optional[dict]:
    """``{"port", "symbol"}`` of the ATJ Feed gateway the strategy prices
    off (its type has a FEED_GATEWAY_PORT input, and, if it has an
    ORACLE_SOURCE one, that is "atj_feed"), else None."""
    m = s.manifest
    if m is None or m.input(FEED_PORT_INPUT) is None:
        return None
    from .. import literals
    vals = literals.read_literals(s.settings_file,
                                  names={FEED_PORT_INPUT, FEED_SYMBOL_INPUT, FEED_HOST_INPUT,
                                         ORACLE_SOURCE_INPUT, ORACLE_SYMBOL_INPUT})

    def value(name):
        v = vals.get(name)
        inp = m.input(name)
        if v is None and inp is not None and inp.has_default:
            v = inp.default
        return v

    oracle = m.input(ORACLE_SOURCE_INPUT) is not None
    if oracle and str(value(ORACLE_SOURCE_INPUT) or "").strip().lower() != "atj_feed":
        return None                     # priced off something else (an OKX index)
    out = {}
    for name, key in ((FEED_PORT_INPUT, "port"), (FEED_SYMBOL_INPUT, "symbol"),
                      (FEED_HOST_INPUT, "host")):
        out[key] = value(name)
    if oracle and m.input(FEED_SYMBOL_INPUT) is None:
        out["symbol"] = value(ORACLE_SYMBOL_INPUT)
    try:
        out["port"] = int(out["port"])
    except (TypeError, ValueError):
        return None
    out["host"] = str(out.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    return out


def own_model(s: data.Strategy) -> Optional[dict]:
    """``{"symbol", "label"}`` of the oracle a strategy prices off ITSELF
    (its type has an ORACLE_SOURCE input that is not "atj_feed": a
    Hyperliquid or OKX oracle the bot reads), else None. Its Overview draws
    the fair value charts from the bot's own state, not from a feed."""
    m = s.manifest
    if m is None or m.input(ORACLE_SOURCE_INPUT) is None:
        return None
    from .. import literals
    vals = literals.read_literals(s.settings_file,
                                  names={ORACLE_SOURCE_INPUT, ORACLE_SYMBOL_INPUT})

    def value(name):
        v = vals.get(name)
        inp = m.input(name)
        if v is None and inp is not None and inp.has_default:
            v = inp.default
        return v

    src = str(value(ORACLE_SOURCE_INPUT) or "").strip().lower()
    if not src or src == "atj_feed":
        return None
    sym = str(value(ORACLE_SYMBOL_INPUT) or "").strip()
    names = {"hyperliquid": f"Hyperliquid {sym} oracle", "okx_index": f"OKX {sym} index"}
    return {"symbol": sym, "label": names.get(src, f"{src} {sym}")}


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
        fills = _report(s.dir).fills(since)
    except Exception:                                        # noqa: BLE001
        fills = []
    fills = [f for f in fills if not f.get("symbol") or f.get("symbol") == s.symbol]
    lines, lines_live = chart_lines(s)
    acct = assets(ws, s) if holds_assets(s) else None
    return {"lines": lines, "lines_live": lines_live, "positions": positions(s),
            "assets": acct, "nav": nav_days(acct, since),
            "panel": panel_options(s),
            "orders": open_orders(s), "fills_today": fills_today(s), "vwap": vwaps(s),
            "risk": risk_limits(s), "feed": feed_of(s) or own_model(s),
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
