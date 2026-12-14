"""A strategy on Main, replayed over its market's history (pure + the run).

:func:`job_for` turns a panel strategy (:class:`atjte.panel.data.Strategy`)
into a backtest job: its template's folder (the installed type), the
values it runs with (:func:`atjte.panel.data.resolved`, only the template's
inputs and the engine limits the simulator applies), its market and a bar
file. :func:`run` runs it (:func:`atjte.backtester.harness.run`, a process
of its own) and keeps the result as the strategy's last replay
(``<ws>/data/simulator/<project>__<strategy>.json``).

:class:`Timeline` is the replay's playback: a cursor over the run's equity
curve, what the strategy held, earned and filled up to it.
"""
from __future__ import annotations

import bisect
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from atjte import custom_types as ct
from atjte.backtester import bars as bt_bars
from atjte.backtester import harness
from atjte.panel import bars as panel_bars
from atjte.panel import data

TIMEFRAMES = bt_bars.TIMEFRAMES               # 1m 5m 15m 1h 4h 1d
DAYS = (7, 30, 90)
DEFAULT_TIMEFRAME = "1h"
DEFAULT_DAYS = 30
FOLDER = ("simulator",)
#: the simulator's own settings a replay may change (bps)
SIM_FIELDS = ("half_spread_bps", "maker_fee_bps", "taker_fee_bps")


class ReplayError(ValueError):
    """Why a strategy cannot be replayed (said to the user as it is)."""


def template_dir(ws, s: data.Strategy) -> Path:
    if not ct.is_custom(s.type_ref):
        raise ReplayError(f"{s.project}: not an imported Single-Exchange template "
                          f"({s.type_ref or 'no STRATEGY_TYPE'})")
    inst = ct.installed(ws).get(ct.name_of(s.type_ref))
    if inst is None:
        raise ReplayError(f"{s.project}: its template {ct.name_of(s.type_ref)} is not "
                          f"installed in this workspace")
    if inst.manifest.base != "single_exchange":
        raise ReplayError(f"{s.project}: {inst.manifest.label} is not a Single-Exchange "
                          f"template")
    return Path(inst.path)


def values_for(s: data.Strategy, overrides: Optional[dict] = None) -> dict:
    """What the strategy runs with on Main: its template's inputs and the
    engine limits the simulator applies (unset = the template's default),
    then *overrides* (this replay's own values, never written back)."""
    m = s.manifest
    wanted = set(harness.LIMITS) | ({i.name for i in m.inputs} if m else set())
    out = {}
    for k, v in data.resolved(s).items():
        if k in wanted and v is not None:
            out[k] = v
    for k, v in (overrides or {}).items():
        if k in wanted:
            out[k] = v
    return out


def missing(s: data.Strategy, overrides: Optional[dict] = None) -> list[str]:
    """The required inputs neither the strategy nor *overrides* sets."""
    if s.manifest is None:
        return []
    vals = values_for(s, overrides)
    return [i.name for i in s.manifest.inputs if i.required and vals.get(i.name) is None]


def default_timeframe(s: data.Strategy) -> str:
    """The strategy's own TIMEFRAME when it has one the replay offers."""
    tf = str(data.resolved(s).get("TIMEFRAME") or "")
    return tf if tf in TIMEFRAMES else DEFAULT_TIMEFRAME


def bars_file(ws, s: data.Strategy, timeframe: str) -> Optional[Path]:
    """The bars a replay of *s* reads: the set the Simulator fetched for its
    market and timeframe, else the panel's chart cache, else a Backtester
    bar set (an imported CSV) of the same market and timeframe."""
    if s.symbol and s.exchange:
        own = bt_bars.folder(ws) / f"{bt_bars.slug(s.exchange, s.symbol, timeframe)}.json"
        if own.is_file():
            return own
        if timeframe in panel_bars.TIMEFRAMES:
            p = panel_bars.cache_file(ws, s, timeframe)
            if p.is_file():
                return p
    for b in bt_bars.bar_sets(ws):
        if (b.source == "backtester" and b.symbol == s.symbol and b.timeframe == timeframe
                and (not s.exchange or b.exchange in ("", s.exchange))):
            return b.path
    return None


def covers(path: Optional[Path], days: int, now: Optional[float] = None) -> bool:
    """The bar file reaches back *days* and up to about now."""
    doc = bt_bars.read(path) if path else None
    if not doc or not doc.get("bars"):
        return False
    now = time.time() if now is None else now
    rows = doc["bars"]
    step = harness.TF_S.get(str(doc.get("timeframe") or ""), 3600)
    first, last = rows[0][0] / 1000.0, rows[-1][0] / 1000.0
    return ((first <= now - days * 86400 + 2 * step or bool(doc.get("complete_from")))
            and last >= now - max(3 * step, 6 * 3600))


def gateway_ref(ws, s: data.Strategy) -> Optional[str]:
    """``kind/name`` of the gateway the strategy's project leases."""
    if not s.assigned:
        return None
    gws = data.gateways(ws)
    name = data.strategy_gateways({s.key: s}, gws).get(s.key)
    g = next((g for g in gws if g.name == name), None)
    return f"{g.kind}/{g.name}" if g else None


def fetch(ws, s: data.Strategy, timeframe: str, days: int) -> str:
    """The market's candles through the strategy's gateway (READ-ONLY, a
    process of its own), kept as the Simulator's bar set; its output's last
    line, or raises ReplayError."""
    ref = gateway_ref(ws, s)
    if ref is None:
        raise ReplayError(f"{s.project} has no gateway: pick one on the Strategy Panel "
                          f"first (or import a CSV of its market in the Backtester)")
    ok, out = bt_bars.fetch_in_process(ws, ref, s.symbol, timeframe, int(days))
    last = out.strip().splitlines()[-1] if out.strip() else ""
    if not ok:
        raise ReplayError(f"bars through {ref}: {last or 'the fetch failed'}")
    return last


def job_for(ws, s: data.Strategy, timeframe: str = DEFAULT_TIMEFRAME,
            days: int = DEFAULT_DAYS, sim: Optional[dict] = None,
            overrides: Optional[dict] = None) -> dict:
    """The backtest job replaying *s* over the last *days* of its bars (up
    to the newest bar the file holds)."""
    folder = template_dir(ws, s)
    need = missing(s, overrides)
    if need:
        raise ReplayError(f"{s.project} has no value for {', '.join(need)}: set it on the "
                          f"Strategy Panel, or for this replay only (Values…)")
    path = bars_file(ws, s, timeframe)
    if path is None:
        raise ReplayError(f"no {timeframe} bars of {s.symbol or s.project}'s market yet")
    doc = bt_bars.read(path)
    if not doc or not doc.get("bars"):
        raise ReplayError(f"{path.name} holds no bars")
    end = doc["bars"][-1][0] / 1000.0 + harness.TF_S.get(timeframe, 0)
    return {"template_dir": str(folder), "inputs": values_for(s, overrides),
            "bars_file": str(path),
            "since": end - int(days) * 86400, "exchange": s.exchange, "symbol": s.symbol,
            "market_kind": "auto", "timeframe": timeframe,
            # an MT5 symbol: nothing rests, a wanted order fires at market
            "market": {"market_orders": s.exchange == "mt5"},
            "sim": {k: float(v) for k, v in (sim or {}).items() if k in SIM_FIELDS}}


def last_path(ws, s: data.Strategy) -> Path:
    name = "".join(c if c.isalnum() or c in "-_" else "-" for c in f"{s.project}__{s.dir.name}")
    return Path(ws.data_dir).joinpath(*FOLDER) / f"{name}.json"


def load_last(ws, s: data.Strategy) -> Optional[dict]:
    try:
        doc = json.loads(last_path(ws, s).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("ok") else None


def run(ws, s: data.Strategy, timeframe: str = DEFAULT_TIMEFRAME, days: int = DEFAULT_DAYS,
        sim: Optional[dict] = None, overrides: Optional[dict] = None) -> dict:
    """One replay of *s* (its result document, ``ok`` False with ``error``
    when the strategy failed); kept as its last replay when it ran."""
    try:
        job = job_for(ws, s, timeframe, days, sim, overrides=overrides)
    except ReplayError as e:
        return {"ok": False, "error": str(e)}
    out = harness.run(job)
    if out.get("ok"):
        out.update(strategy=s.key, days=int(days), overrides=dict(overrides or {}),
                   t=time.strftime("%Y-%m-%d %H:%M:%S"))
        p = last_path(ws, s)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, default=str), encoding="utf-8")
        os.replace(tmp, p)
    return out


# ── playback ─────────────────────────────────────────────────────────────────
@dataclass
class Frame:
    ts: float
    equity: float
    position: float
    close: float
    fills: int            # fills up to here
    trades: int           # round trips closed up to here


class Timeline:
    """A replay's cursor: index *i* into the run's curve (``[ts, equity,
    position, close]`` per bar, thinned)."""

    def __init__(self, result: dict) -> None:
        res = result.get("result") or {}
        self.curve = [p for p in res.get("curve") or [] if len(p) >= 4]
        self.fills = sorted(res.get("fills") or [], key=lambda f: f[0])
        self.trades = sorted(res.get("trades") or [], key=lambda t: t[1])
        self._fill_ts = [f[0] for f in self.fills]
        self._trade_ts = [t[1] for t in self.trades]
        self.i = len(self.curve) - 1

    def __len__(self) -> int:
        return len(self.curve)

    @property
    def at_end(self) -> bool:
        return self.i >= len(self.curve) - 1

    def seek(self, i: int) -> None:
        self.i = max(0, min(len(self.curve) - 1, int(i)))

    def step(self, n: int = 1) -> None:
        self.seek(self.i + n)

    def frame(self) -> Optional[Frame]:
        if not self.curve:
            return None
        ts, eq, pos, close = self.curve[self.i][:4]
        return Frame(ts, eq, pos, close, bisect.bisect_right(self._fill_ts, ts),
                     bisect.bisect_right(self._trade_ts, ts))

    def upto(self) -> tuple[list, list]:
        """``(curve, fills)`` up to the cursor."""
        if not self.curve:
            return [], []
        f = self.frame()
        assert f is not None
        return self.curve[:self.i + 1], self.fills[:f.fills]
