"""A TEMPLATE's real strategy class, backtested: the same code the Strategy
Panel runs (:mod:`atjte.sdk.single_exchange`), driven by :mod:`.sim`.

A backtest runs in a PROCESS OF ITS OWN, like a bot (the engine binds its
strategy's settings when imported, one strategy per interpreter)::

    python -m atjte.backtester.harness <job.json> <result.json>

The job names the template's folder, the input values, the market, the
bars and the simulator's settings. The process writes a throw-away project
in a temporary folder (``project_settings.py`` + the strategy's
``strategy_settings.py``, LIVE_TRADING False), puts it first on
``sys.path``, imports the template's entry module
(:func:`atjte.custom_types.load_entry_at`) and instantiates its bot class.
The ENGINE BASE is replaced in this process only: its ``__init__`` opens no
gateway, ``ticker()`` / ``now()`` return the simulated bar's, the venue's
minimum and tick come from the job. Everything the strategy wrote itself
(``__init__``, ``quotes``, ``on_fill``, ``state``, helpers) runs unchanged.

A SWEEP (``sweep: {NAME: [values]}``, at most :data:`MAX_RUNS` runs) runs
every combination in the same process: the settings module's values are
replaced and the entry module executed again for each, so module-level
constants (``SIZE = setting(...)``) take the run's values. The best run
(by net) is kept whole; the others as their figures.

The engine's own settings a template may declare as inputs
(``MAX_POSITION_UNITS``, ``MAX_SHORT_UNITS``, ``CLOSE_ONLY``,
``MAX_DAILY_LOSS_USD``, ``MAX_DAILY_VOLUME_USD``) are the simulator's limits,
as the live engine applies them.

A strategy that reads its own CANDLES (``self.venue.exchange.fetch_ohlcv``,
as the live gateway serves them) gets them built from the run's bars:
only the candles CLOSED at the bar's clock (no look-ahead), of the
timeframe asked when it is the bars' or a multiple of it (a finer one is
refused, as an unreadable read). The ``time`` module the template's own
modules imported runs on the bar's clock (``time.time()`` /
``time.monotonic()``; the rest is the real module).

What a backtest cannot replay: one that samples ``mid()`` per loop turn
sees one sample per BAR (the live loop turns every ``POLL_INTERVAL_S``),
and ``from time import time`` keeps the wall clock. Said in the result's
``notes`` when the code shows them.
"""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from atjte import custom_types as ct

from . import sim

MAX_RUNS = 60
#: a job is stopped after this long (seconds)
TIMEOUT_S = 600
LOG_LINES = 200
#: engine settings → the simulator's limits
LIMITS = {"MAX_POSITION_UNITS": "max_long", "MAX_SHORT_UNITS": "max_short",
          "CLOSE_ONLY": "close_only", "MAX_DAILY_LOSS_USD": "max_daily_loss",
          "MAX_DAILY_VOLUME_USD": "max_daily_volume"}


class JobError(ValueError):
    """A job that cannot run (the message says what to change)."""


# ── in the APP's process: start a job and read its answer ────────────────────
def run(job: dict, *, timeout_s: float = TIMEOUT_S, python: Optional[str] = None) -> dict:
    """Run *job* in a process of its own; its result document. Never raises
    for the strategy's own errors: ``{"ok": False, "error": ...}``."""
    with tempfile.TemporaryDirectory(prefix="atjte_bt_") as tmp:
        jp, rp = Path(tmp) / "job.json", Path(tmp) / "result.json"
        jp.write_text(json.dumps(job, default=str), encoding="utf-8")
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        try:
            p = subprocess.run([python or sys.executable, "-m", "atjte.backtester.harness",
                                str(jp), str(rp)], cwd=tmp, env=env, capture_output=True,
                               stdin=subprocess.DEVNULL,   # never the session's (web: its pipe)
                               text=True, encoding="utf-8", errors="replace",
                               timeout=timeout_s,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"the backtest took longer than {timeout_s:.0f} s"}
        if rp.is_file():
            try:
                return json.loads(rp.read_text(encoding="utf-8"))
            except ValueError:
                pass
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-6:]
        return {"ok": False, "error": "the backtest process failed: " + " | ".join(tail)}


# ── in the JOB's process ─────────────────────────────────────────────────────
def _literal(v: Any) -> str:
    r = repr(v)
    if "inf" in r or "nan" in r:
        raise JobError(f"{v!r} is not a finite number")
    return r


def write_project(root: Path, m: ct.Manifest, values: dict, *, exchange: str,
                  symbol: str, market_kind: str) -> Path:
    """The throw-away project: its strategy folder (on sys.path)."""
    proj = root / "bt_project"
    sdir = proj / "strategies" / m.name
    sdir.mkdir(parents=True, exist_ok=True)
    (proj / "project_settings.py").write_text(
        "# a backtest's throw-away project (atjte.backtester)\n"
        "ENGINE = 'single'\n"
        f"EXCHANGE_ID = {exchange or 'backtest'!r}\n"
        f"SYMBOL_VENUE = {symbol or 'BACKTEST'!r}\n"
        f"MARKET_KIND = {market_kind or 'auto'!r}\n"
        "LIVE_TRADING = False\n", encoding="utf-8")
    lines = [f"STRATEGY_TYPE = {ct.type_ref(m.name)!r}", "LIVE_TRADING = False"]
    lines += [f"{k} = {_literal(v)}" for k, v in values.items()]
    (sdir / "strategy_settings.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sdir


#: the bar's clock (set with each bar's ticker): the strategy's time.time()
_CLOCK = [0.0]

TF_S = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
        "2h": 7200, "4h": 14400, "6h": 21600, "12h": 43200, "1d": 86400}


class _SimTime:
    """The ``time`` module the template's modules see: the bar's clock."""

    def __init__(self, real) -> None:
        self._real = real

    def time(self) -> float:
        return _CLOCK[0]

    def monotonic(self) -> float:
        return _CLOCK[0]

    def __getattr__(self, name):
        return getattr(self._real, name)


def _clock_modules(folder: Path) -> None:
    """The template's own modules read the bar's clock through ``time``."""
    import time as real
    root = str(folder.resolve()).lower()
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and str(Path(f).resolve()).lower().startswith(root) and \
                getattr(mod, "time", None) is real:
            mod.time = _SimTime(real)


class _History:
    """``self.venue.exchange`` in a backtest: candles from the run's bars,
    only those closed at the bar's clock."""

    def __init__(self, bars: list, bar_s: float, symbol: str) -> None:
        self.bars = bars
        self.bar_s = float(bar_s or 0) or (bars[1].ts - bars[0].ts if len(bars) > 1 else 60.0)
        self.symbol = symbol
        self._agg: dict[int, tuple[list, list]] = {}

    def market(self, symbol=None) -> dict:
        return {"symbol": symbol or self.symbol, "precision": {}, "limits": {}}

    def _candles(self, tf_s: int) -> tuple[list, list]:
        """``(closes_at, rows)`` of *tf_s* candles, ``rows`` = ``[ms, o, h, l, c, v]``."""
        if tf_s not in self._agg:
            rows, ends = [], []
            cur = None
            for b in self.bars:
                start = int(b.ts // tf_s * tf_s)
                if cur is None or cur[0] != start * 1000:
                    if cur is not None:
                        rows.append(cur)
                        ends.append(cur[0] / 1000.0 + tf_s)
                    cur = [start * 1000, b.o, b.h, b.l, b.c, b.v]
                else:
                    cur[2], cur[3] = max(cur[2], b.h), min(cur[3], b.l)
                    cur[4], cur[5] = b.c, cur[5] + b.v
            if cur is not None:
                rows.append(cur)
                ends.append(cur[0] / 1000.0 + tf_s)
            self._agg[tf_s] = (ends, rows)
        return self._agg[tf_s]

    def fetch_ohlcv(self, symbol=None, timeframe="1m", since=None, limit=None, params=None):
        import bisect
        tf_s = TF_S.get(str(timeframe))
        if tf_s is None:
            raise ValueError(f"timeframe {timeframe!r} is not known")
        if tf_s < self.bar_s - 1e-6 or tf_s % round(self.bar_s) != 0:
            raise ValueError(f"the run's bars are {self.bar_s / 60:g} min: no {timeframe} "
                             f"candles (run it on {timeframe} bars, or finer)")
        ends, rows = self._candles(tf_s)
        n = bisect.bisect_right(ends, _CLOCK[0] + 1e-6)     # closed at the clock
        out = rows[:n]
        if since is not None and since / 1000.0 <= _CLOCK[0]:
            lo = bisect.bisect_left([r[0] for r in out], int(since))
            out = out[lo:]
        if limit:
            out = out[-int(limit):] if since is None or since / 1000.0 > _CLOCK[0] \
                else out[:int(limit)]
        return [list(r) for r in out]

    def fetch_ticker(self, symbol=None):
        raise ValueError("a backtest has no venue: use self.ticker()")


class _Venue:
    """What a strategy may ask of ``self.venue`` in a backtest."""

    def __init__(self, market: dict) -> None:
        self.amount_min = float(market.get("min_size") or 0.0)
        self._tick = market.get("tick")
        self._lot = market.get("lot")
        self.symbol = market.get("symbol") or ""
        self.exchange = market.get("history")
        self.entry_px = None

    def price_to_precision(self, p):
        return sim._round_to(float(p), self._tick)

    def amount_to_precision(self, a):
        return sim._round_to(float(a), self._lot, "floor")

    def to_units(self, a):
        return float(a)


def patch_engine(market: dict) -> None:
    """Replace the engine base's I/O for this process (see the module)."""
    from atjte.engines.single.single_engine import SingleExchangeEngine as E

    def __init__(self) -> None:                              # noqa: N807
        self.venue = _Venue(market)
        self.feed = None
        self.reporter = None
        self.live = {}
        self.intended = []
        self.pos_units = 0.0
        self.start_ts = 0.0
        self.gate_reason = None
        self.limit_reasons = []
        self.clamp_notes = []
        self.last_error = ""
        self.message = ""
        self.market_mode = bool(market.get("market_orders"))
        self._last_msgs = {}
        self._bt_t = 0.0
        self._bt_ticker = None
        self.counters = {"placed": 0, "amended": 0, "cancelled": 0, "fills": 0,
                         "rejected": 0, "errors": 0}

    def bt_set(self, ts, bid, ask, last):
        self._bt_t = _CLOCK[0] = float(ts)
        self._bt_ticker = SimpleNamespace(
            bid=bid, ask=ask, last=last, close=last, symbol=market.get("symbol") or "",
            timestamp=datetime.fromtimestamp(ts, timezone.utc))

    def remember(self, key, value):
        self.__dict__.setdefault("_bt_memory", {})[key] = value

    def recall(self, key, default=None):
        return self.__dict__.get("_bt_memory", {}).get(key, default)

    E.__init__ = __init__
    E.bt_set = bt_set
    E.remember = remember                # a backtest keeps nothing on disk
    E.recall = recall
    E.now = lambda self: self._bt_t
    E.ticker = lambda self: self._bt_ticker
    E.min_order_size = lambda self: max(float(market.get("min_size") or 0.0), 1e-9)
    E.tick_size = property(lambda self: market.get("tick"))
    E.run = lambda self: (_ for _ in ()).throw(RuntimeError("run() is not available in a backtest"))


def _purge(folder: Path, name: str) -> None:
    """Forget the template's modules, so the next import runs its code again."""
    root = str(folder.resolve()).lower()
    for k, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if k == f"atjte_custom_{name}" or (f and str(Path(f).resolve()).lower().startswith(root)):
            sys.modules.pop(k, None)


def _bind(values: dict) -> None:
    S = sys.modules.get("strategy_settings")
    if S is None:
        import strategy_settings as S                        # noqa: N812
    for k in [k for k in vars(S) if k.isupper() and k not in ("STRATEGY_TYPE",
                                                              "LIVE_TRADING")]:
        delattr(S, k)
    for k, v in values.items():
        setattr(S, k, v)


def _sim_config(base: dict, values: dict) -> sim.SimConfig:
    d = dict(base)
    for name, field in LIMITS.items():
        if name in values and field not in base:
            d[field] = values[name]
    return sim.SimConfig.from_dict(d)


CODE_NOTES = (
    (re.compile(r"^\s*from\s+time\s+import\b", re.M), "its code imports from time "
     "directly: those calls read the wall clock, not the bar's (use self.now())"),
)


def code_notes(folder: Path, m: ct.Manifest) -> list[str]:
    try:
        text = (folder / m.entry).read_text(encoding="utf-8")
    except OSError:
        return []
    return [note for rx, note in CODE_NOTES if rx.search(text)]


def combos(sweep: dict) -> list[dict]:
    if not sweep:
        return []
    if not isinstance(sweep, dict) or not all(isinstance(v, list) and v for v in sweep.values()):
        raise JobError("sweep: {SETTING: [values, ...]}")
    if len(sweep) > 3:
        raise JobError("sweep: at most 3 settings at once")
    names = list(sweep)
    out = [dict(zip(names, vs)) for vs in itertools.product(*(sweep[n] for n in names))]
    if len(out) > MAX_RUNS:
        raise JobError(f"sweep: {len(out)} runs, at most {MAX_RUNS}")
    return out


def run_job(job: dict, work: Path) -> dict:
    folder = Path(job["template_dir"])
    m = ct.load_manifest(folder)
    if m.base != "single_exchange":
        raise JobError(f"{m.name} is a {ct.BASE_LABELS.get(m.base, m.base)} template: the "
                       f"backtester runs Single-Exchange templates")
    values = {**ct.defaults(m), **dict(job.get("inputs") or {})}
    values = {k: v for k, v in values.items() if v is not None}
    errs = ct.check_values(m, values)
    if errs:
        raise JobError("; ".join(errs))
    rows = job.get("bars")
    if rows is None and job.get("bars_file"):
        doc = json.loads(Path(job["bars_file"]).read_text(encoding="utf-8"))
        rows = doc.get("bars")
    bars = sim.bars_from_rows(rows or [])
    since, until = job.get("since"), job.get("until")
    if since is not None:
        bars = [b for b in bars if b.ts >= float(since)]
    if until is not None:
        bars = [b for b in bars if b.ts < float(until)]
    if len(bars) < 2:
        raise JobError("no bars to run on (fetch or import a bar set first)")
    market = dict(job.get("market") or {})
    base_sim = dict(job.get("sim") or {})
    for k in ("min_size", "tick", "lot", "market_orders"):
        if k in market and k not in base_sim:
            base_sim[k] = market[k]
    runs = combos(job.get("sweep") or {})
    for c in runs:
        bad = ct.check_values(m, {**values, **c})
        if bad:
            raise JobError("sweep: " + "; ".join(bad))
    sdir = write_project(work, m, values, exchange=str(job.get("exchange") or ""),
                         symbol=str(job.get("symbol") or ""),
                         market_kind=str(job.get("market_kind") or "auto"))
    sys.path.insert(0, str(sdir))
    market.setdefault("symbol", str(job.get("symbol") or ""))
    bar_s = TF_S.get(str(job.get("timeframe") or ""), 0) or (
        bars[1].ts - bars[0].ts if len(bars) > 1 else 60.0)
    market["history"] = _History(bars, bar_s, market["symbol"])
    patch_engine(market)
    log = io.StringIO()

    def one(vals: dict) -> tuple[sim.Result, sim.SimConfig]:
        _bind(vals)
        _purge(folder, m.name)
        with contextlib.redirect_stdout(log):
            mm, mod = ct.load_entry_at(folder)
            _clock_modules(folder)
            cls = ct.bot_class_of(mm, mod)
            bot = cls()
            cfg = _sim_config(base_sim, vals)
            return sim.Simulator(bars, cfg).run(bot), cfg

    started = time.time()
    if runs:
        rows_out, best = [], None
        for c in runs:
            vals = {**values, **c}
            res, cfg = one(vals)
            met = sim.metrics(res, cfg)
            rows_out.append({"inputs": c, "metrics": met})
            if best is None or met["net"] > best[2]["net"]:
                best = (vals, (res, cfg), met, c)
        rows_out.sort(key=lambda r: r["metrics"]["net"], reverse=True)
        values, (res, cfg), met, picked = best
    else:
        rows_out, picked = [], None
        res, cfg = one(values)
        met = sim.metrics(res, cfg)
    tail = log.getvalue().splitlines()[-LOG_LINES:]
    return {"ok": True, "template": {"name": m.name, "label": m.label, "base": m.base,
                                     "version": m.metadata.version,
                                     "code_hash": ct.code_hash(folder), "path": str(folder)},
            "inputs": values, "sim": sim.asdict(cfg), "metrics": met,
            "result": res.to_dict(), "sweep": rows_out, "picked": picked,
            "notes": code_notes(folder, m), "assumptions": sim.ASSUMPTIONS,
            "log": tail, "took_s": round(time.time() - started, 3),
            "exchange": job.get("exchange") or "", "symbol": job.get("symbol") or "",
            "timeframe": job.get("timeframe") or ""}


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m atjte.backtester.harness <job.json> <result.json>",
              file=sys.stderr)
        return 2
    job_path, out_path = Path(argv[0]), Path(argv[1])
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="atjte_bt_run_") as tmp:
            out = run_job(job, Path(tmp))
    except (JobError, ct.ManifestError) as e:
        out = {"ok": False, "error": str(e)}
    except Exception as e:                                   # noqa: BLE001
        import traceback
        out = {"ok": False, "error": f"{type(e).__name__}: {e}",
               "trace": traceback.format_exc()[-2000:]}
    out_path.write_text(json.dumps(out, default=_json_default), encoding="utf-8")
    return 0 if out.get("ok") else 1


def _json_default(v):
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return str(v)


if __name__ == "__main__":
    sys.exit(main())
