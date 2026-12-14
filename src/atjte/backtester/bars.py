"""BAR SETS: the history a backtest runs on, as files in the workspace.

A bar set is one JSON document, ``[ms, open, high, low, close, volume]``
rows (the open time in ms) — the same shape as the Strategy Panel's chart
cache, whose files are listed here too::

    <workspace>/data/backtester/bars/<exchange>_<symbol>_<tf>.json   (this tool's)
    <workspace>/data/strategy_panel/bars/*.json                       (the panel's)

Where they come from:

- **a gateway** (:func:`fetch`): the venue's candles through one of the
  workspace's gateways on a READ-ONLY lease
  (:func:`atjte.spread_history.venue_client`), paged forward — never the
  venue directly; it runs in a process of its own::

      python -m atjte.backtester.bars fetch --gateway KIND/NAME --symbol S
             [--timeframe 1h] [--days 90]

  (the gateway must be running; a Databento gateway's fetch may cost money
  and is not offered here);
- **a CSV file** (:func:`import_csv`): a header naming time / open / high /
  low / close [/ volume] (any case; ``timestamp``, ``date``, ``datetime``
  also name the time, in ms, s or ISO-8601 UTC).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import spread_history as sh

TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")
FOLDER = ("backtester", "bars")
PANEL_FOLDER = ("strategy_panel", "bars")
FETCH_TIMEOUT_S = 300
MAX_ROWS = 400_000


@dataclass
class BarSet:
    id: str               # the file's stem
    path: Path
    exchange: str
    symbol: str
    timeframe: str
    rows: int
    first_ts: Optional[float]
    last_ts: Optional[float]
    source: str           # backtester | panel

    def summary(self) -> dict:
        def day(ts):
            return None if ts is None else datetime.fromtimestamp(
                ts, timezone.utc).strftime("%Y-%m-%d %H:%M")
        return {"id": self.id, "exchange": self.exchange, "symbol": self.symbol,
                "timeframe": self.timeframe, "bars": self.rows, "from": day(self.first_ts),
                "to": day(self.last_ts), "source": self.source}


def folder(ws) -> Path:
    return Path(ws.data_dir).joinpath(*FOLDER)


def slug(*parts: str) -> str:
    raw = "_".join(p for p in parts if p)
    return re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-") or "bars"


def read(path: Path) -> Optional[dict]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("bars"), list) else None


def _set(path: Path, source: str) -> Optional[BarSet]:
    doc = read(path)
    if doc is None:
        return None
    rows = doc["bars"]
    return BarSet(path.stem if source == "backtester" else f"panel:{path.stem}", path,
                  str(doc.get("exchange") or ""), str(doc.get("symbol") or ""),
                  str(doc.get("timeframe") or ""), len(rows),
                  rows[0][0] / 1000.0 if rows else None, rows[-1][0] / 1000.0 if rows else None,
                  source)


def bar_sets(ws) -> list[BarSet]:
    out = []
    for parts, source in ((FOLDER, "backtester"), (PANEL_FOLDER, "panel")):
        d = Path(ws.data_dir).joinpath(*parts)
        for p in sorted(d.glob("*.json")) if d.is_dir() else []:
            s = _set(p, source)
            if s is not None:
                out.append(s)
    return out


def find(ws, set_id: str) -> Optional[BarSet]:
    for s in bar_sets(ws):
        if s.id == set_id:
            return s
    return None


def write(ws, *, exchange: str, symbol: str, timeframe: str, rows: list,
          source: str, name: Optional[str] = None) -> BarSet:
    rows = sorted({int(r[0]): r for r in rows}.values(), key=lambda r: r[0])
    if not rows:
        raise ValueError("no bars")
    path = folder(ws) / f"{slug(name) if name else slug(exchange, symbol, timeframe)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    sh.write_atomic(path, {"exchange": exchange, "symbol": symbol, "timeframe": timeframe,
                           "source": source, "t": time.time(), "bars": rows})
    s = _set(path, "backtester")
    assert s is not None
    return s


# ── CSV ──────────────────────────────────────────────────────────────────────
_TIME = ("time", "timestamp", "date", "datetime", "open_time", "ts")


def _ts_ms(v: str) -> int:
    v = v.strip()
    try:
        x = float(v)
        return int(x if x > 1e11 else x * 1000)          # ms or s
    except ValueError:
        pass
    d = datetime.fromisoformat(v.replace("Z", "+00:00").replace("/", "-"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def parse_csv(text: str) -> list[list]:
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rd = csv.reader(text.splitlines(), dialect)
    head = [h.strip().lower() for h in next(rd, [])]

    def col(*names):
        for n in names:
            if n in head:
                return head.index(n)
        return None
    it = col(*_TIME)
    io_, ih, il, ic = col("open", "o"), col("high", "h"), col("low", "l"), col("close", "c")
    iv = col("volume", "vol", "v")
    if None in (it, io_, ih, il, ic):
        raise ValueError("the CSV needs a header with time, open, high, low and close")
    rows = []
    for r in rd:
        if not r or len(r) <= max(it, io_, ih, il, ic):
            continue
        try:
            rows.append([_ts_ms(r[it]), float(r[io_]), float(r[ih]), float(r[il]),
                         float(r[ic]), float(r[iv]) if iv is not None and iv < len(r)
                         and r[iv].strip() else 0.0])
        except ValueError:
            continue
        if len(rows) > MAX_ROWS:
            raise ValueError(f"more than {MAX_ROWS:,} bars: resample it first")
    if len(rows) < 2:
        raise ValueError("fewer than two bars read from the CSV")
    return rows


def timeframe_of(rows: list) -> str:
    gaps = sorted(b[0] - a[0] for a, b in zip(rows, rows[1:]) if b[0] > a[0])
    if not gaps:
        return ""
    g = gaps[len(gaps) // 2] / 1000
    for tf, s in sh.TIMEFRAMES.items():
        if abs(s - g) < 1:
            return tf
    return f"{g:g}s"


def import_csv(ws, path: Path, *, exchange: str = "", symbol: str = "",
               name: Optional[str] = None) -> BarSet:
    path = Path(path)
    rows = parse_csv(path.read_text(encoding="utf-8-sig"))
    rows.sort(key=lambda r: r[0])
    return write(ws, exchange=exchange or "csv", symbol=symbol or path.stem,
                 timeframe=timeframe_of(rows), rows=rows, source=f"csv:{path.name}",
                 name=name or slug("csv", symbol or path.stem))


# ── a gateway ────────────────────────────────────────────────────────────────
def gateway_of(ws, ref: str):
    """``kind/name`` (or a unique name) → the panel's :class:`Gateway`."""
    from ..panel import data
    gws = data.gateways(ws)
    kind, _, name = ref.partition("/") if "/" in ref else ("", "", ref)
    hits = [g for g in gws if g.name == name and (not kind or g.kind == kind)]
    if len(hits) != 1:
        raise ValueError(f"no gateway {ref!r}" if not hits else
                         f"{ref!r} names several gateways: give kind/name")
    return hits[0]


def venue_gateways(ws) -> list[dict]:
    from ..panel import data
    out = []
    for g in data.gateways(ws):
        if g.kind in ("databento", "sim") or g.port is None:
            continue
        mk = g.markets()
        out.append({"gateway": f"{g.kind}/{g.name}", "exchange": g.exchange, "port": g.port,
                    "running": g.running,
                    "markets": None if mk is None else [m.get("symbol") for m in mk][:200]})
    return out


def fetch(ws, gateway: str, symbol: str, timeframe: str = "1h", days: int = 90,
          log=print) -> BarSet:
    """Candles of *symbol* through *gateway* (read-only), written as a bar
    set (merged with what the set already holds)."""
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"timeframe {timeframe!r}: one of {', '.join(TIMEFRAMES)}")
    g = gateway_of(ws, gateway)
    if g.port is None:
        raise ValueError(f"{gateway} has no listen_port")
    step_ms = sh.TIMEFRAMES[timeframe] * 1000
    now_ms = int(time.time() * 1000)
    since = now_ms - int(days) * 86400 * 1000
    account = (g.accounts[0] if g.accounts else "main")
    venue = sh.venue_client(g.exchange, symbol, gateway_port=g.port, account=account,
                            network=g.network if g.kind == "ibkr" else "")
    kw = {"params": {"timeout_s": sh.IBKR_HIST_TIMEOUT_S}} if g.exchange == "ibkr" else {}
    try:
        page = sh.page_venue(lambda since_ms, limit: venue.exchange.fetch_ohlcv(
            symbol, timeframe, since=since_ms, limit=limit, **kw), since, now_ms, step_ms,
            log=log)
    finally:
        sh._close(venue)
    rows = [[int(r[0])] + [float(v) for v in r[1:5]]
            + [float(r[5]) if len(r) > 5 and r[5] is not None else 0.0]
            for r in page if len(r) >= 5 and all(v is not None for v in r[1:5])]
    name = slug(g.exchange, symbol, timeframe)
    old = read(folder(ws) / f"{name}.json")
    if old:
        rows = old["bars"] + rows
    return write(ws, exchange=g.exchange, symbol=symbol, timeframe=timeframe, rows=rows,
                 source=f"gateway:{g.kind}/{g.name}")


def fetch_in_process(ws, gateway: str, symbol: str, timeframe: str, days: int,
                     timeout_s: float = FETCH_TIMEOUT_S) -> tuple[bool, str]:
    """:func:`fetch` in a process of its own (the app holds no lease):
    ``(ok, its output's last lines)``."""
    env = dict(os.environ, PYTHONUTF8="1", ATJTE_HOME=str(ws.root))
    try:
        p = subprocess.run([sys.executable, "-m", "atjte.backtester.bars", "fetch",
                            "--gateway", gateway, "--symbol", symbol, "--timeframe", timeframe,
                            "--days", str(int(days))], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace", timeout=timeout_s,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, f"the fetch took longer than {timeout_s:.0f} s"
    out = "\n".join(((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-8:])
    return p.returncode == 0, out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m atjte.backtester.bars")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="candles through a gateway (read-only)")
    f.add_argument("--gateway", required=True, help="KIND/NAME of a workspace gateway")
    f.add_argument("--symbol", required=True)
    f.add_argument("--timeframe", default="1h", choices=TIMEFRAMES)
    f.add_argument("--days", type=int, default=90)
    c = sub.add_parser("import", help="a CSV file as a bar set")
    c.add_argument("file")
    c.add_argument("--exchange", default="")
    c.add_argument("--symbol", default="")
    sub.add_parser("list", help="the workspace's bar sets")
    a = ap.parse_args(argv)
    from .. import workspace
    ws = workspace.current()
    try:
        if a.cmd == "fetch":
            s = fetch(ws, a.gateway, a.symbol, a.timeframe, a.days)
            print(json.dumps(s.summary()))
        elif a.cmd == "import":
            s = import_csv(ws, Path(a.file), exchange=a.exchange, symbol=a.symbol)
            print(json.dumps(s.summary()))
        else:
            for s in bar_sets(ws):
                print(json.dumps(s.summary()))
    except Exception as e:                                   # noqa: BLE001
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
