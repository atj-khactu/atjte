"""The backtester's ACTIONS: the one definition of what Lambda — the chat —
can do (ported from Lambda by ATJ's action registry).

Every action has a name, a description, a JSON Schema for its input and a
handler working on ONE open backtest file (:class:`Context`). The agent
(:mod:`.agent`) offers the registry to Claude as tools; results are SHORT
summaries (figures, ids), the curves and tables go to the page's blocks.

What Lambda cannot do, by construction: run code of its own (a backtest
runs a TEMPLATE's code with values Claude chooses, :mod:`.harness`), read a
file or a setting by name, see a key, start a bot, pick a gateway for one
or set LIVE_TRADING. It writes outside the backtest file only through:
``create_template`` (a NEW Single-Exchange package, checked and
smoke-backtested first, :mod:`.template_author`), ``to_strategy_panel`` (a
template + preset) and ``create_strategy`` (a strategy on the Strategy
Panel's Main, always DRY RUN with no gateway: the user picks the market and
goes live).

Catalogue:
    state      get_state
    templates  list_templates, describe_template
    data       list_bar_sets, list_gateways, fetch_bars
    backtest   run_backtest, select_run
    page       set_layout, set_block, write_notes, rename_backtest
    authoring  template_code, create_template
    panel      to_strategy_panel, create_strategy
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import bars as _bars
from . import harness, library, notebook


class ActionError(Exception):
    """A request the action cannot carry out; the message says what to change."""


@dataclass
class Context:
    ws: Any
    doc: dict
    path: Path
    #: the page redraws and the file is saved (called after every change)
    changed: Callable[[], None] = lambda: None
    #: a progress line in the chat
    progress: Callable[[str], None] = lambda text: None

    def save(self) -> None:
        notebook.save(self.path, self.doc)
        self.changed()


@dataclass
class Action:
    name: str
    description: str
    properties: dict
    required: tuple
    handler: Callable[[Context, dict], dict]
    read_only: bool = False

    def schema(self) -> dict:
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}


REGISTRY: dict[str, Action] = {}


def action(name: str, description: str, properties: Optional[dict] = None,
           required: tuple = (), read_only: bool = False):
    def deco(fn):
        REGISTRY[name] = Action(name, description, properties or {}, tuple(required), fn,
                                read_only)
        return fn
    return deco


def tools_for_claude() -> list[dict]:
    return [{"name": a.name, "description": a.description, "input_schema": a.schema()}
            for a in REGISTRY.values()]


def _check_args(a: Action, args: dict) -> None:
    missing = [k for k in a.required if k not in args]
    if missing:
        raise ActionError(f"missing: {', '.join(missing)}")
    unknown = [k for k in args if k not in a.properties]
    if unknown:
        raise ActionError(f"unknown: {', '.join(unknown)}")


def run(name: str, args: dict, ctx: Context) -> dict:
    a = REGISTRY.get(name)
    if a is None:
        return {"status": "error", "message": f"no action {name!r}"}
    try:
        _check_args(a, args)
        out = a.handler(ctx, args) or {}
        return {"status": "ok", **out}
    except ActionError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:                                   # noqa: BLE001
        return {"status": "error", "message": f"{type(e).__name__}: {e}"}


def _r(v: Any, nd: int = 4) -> Any:
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        return round(v, nd) if abs(v) < 1e6 else round(v, 2)
    if isinstance(v, dict):
        return {k: _r(x, nd) for k, x in v.items()}
    if isinstance(v, list):
        return [_r(x, nd) for x in v]
    return v


def run_summary(r: dict) -> dict:
    """A run as Claude sees it: no curves, no fills."""
    res = r.get("result") or {}
    return _r({"id": r.get("id"), "template": (r.get("template") or {}).get("name"),
               "bars": r.get("bars_id"), "symbol": r.get("symbol"),
               "timeframe": r.get("timeframe"), "inputs": r.get("inputs"),
               "limits": {k: v for k, v in (r.get("sim") or {}).items()
                          if k in ("max_long", "max_short", "max_daily_loss")},
               "fees_bps": {"maker": (r.get("sim") or {}).get("maker_fee_bps"),
                            "taker": (r.get("sim") or {}).get("taker_fee_bps")},
               "metrics": r.get("metrics"),
               "sweep_runs": len(r.get("sweep") or []),
               "errors": res.get("errors") or None, "notes": r.get("notes") or None,
               "state_at_end": res.get("state") or None})


# ── state ────────────────────────────────────────────────────────────────────
@action("get_state", "The open backtest: its title, layout and blocks (what each shows), its "
        "setup, its runs (figures) and the run the blocks show; and the bar sets the "
        "workspace has. Call it first when unsure what the page shows.", read_only=True)
def get_state(ctx: Context, args: dict) -> dict:
    d = ctx.doc
    cur = notebook.current_run(d)
    return {"title": d.get("title"), "layout": d.get("layout"),
            "blocks": [{"block": i + 1, "view": b.get("view")} for i, b in
                       enumerate(d.get("blocks") or [])],
            "setup": d.get("setup") or {},
            "runs": [{"id": r.get("id"), "t": r.get("t"),
                      "template": (r.get("template") or {}).get("name"),
                      "net": _r((r.get("metrics") or {}).get("net")),
                      "picked": r.get("picked")} for r in d.get("runs") or []],
            "shown_run": run_summary(cur) if cur else None,
            "notes_chars": len(d.get("notes") or ""),
            "bar_sets": [s.id for s in _bars.bar_sets(ctx.ws)]}


# ── templates ────────────────────────────────────────────────────────────────
@action("list_templates", "The strategy templates a backtest can run: the workspace's packages "
        "(the Strategy Panel's Templates), its installed types, and the built-in ones. Only "
        "Single-Exchange templates run (runnable: true).", read_only=True)
def list_templates(ctx: Context, args: dict) -> dict:
    return {"templates": [t.summary() for t in library.templates(ctx.ws)]}


@action("describe_template", "One template's description and inputs: names, types, defaults, "
        "bounds, which are required (a backtest must set those).",
        {"template": {"type": "string", "description": "its name"}}, ("template",),
        read_only=True)
def describe_template(ctx: Context, args: dict) -> dict:
    t = library.find(ctx.ws, args["template"])
    if t is None:
        raise ActionError(f"no template {args['template']!r} (list_templates)")
    return {**t.summary(), "description": t.manifest.description if t.manifest else "",
            "inputs": t.inputs()}


# ── data ─────────────────────────────────────────────────────────────────────
@action("list_bar_sets", "The workspace's bar sets (history a backtest runs on): id, exchange, "
        "symbol, timeframe, number of bars, first and last bar (UTC).", read_only=True)
def list_bar_sets(ctx: Context, args: dict) -> dict:
    return {"bar_sets": [s.summary() for s in _bars.bar_sets(ctx.ws)]}


@action("list_gateways", "The workspace's venue gateways (kind/name), whether each runs, and "
        "the markets each lists (None: it lists none, any symbol may be asked).",
        read_only=True)
def list_gateways(ctx: Context, args: dict) -> dict:
    return {"gateways": _bars.venue_gateways(ctx.ws)}


@action("fetch_bars", "Fetch a market's candles through a RUNNING gateway of the workspace "
        "(read-only lease) into a bar set; merges with what the set holds. Takes up to a few "
        "minutes for long ranges.",
        {"gateway": {"type": "string", "description": "kind/name, from list_gateways"},
         "symbol": {"type": "string", "description": "the market as the gateway names it, "
                                                     "e.g. BTC/USDC:USDC"},
         "timeframe": {"type": "string", "enum": list(_bars.TIMEFRAMES)},
         "days": {"type": "integer", "minimum": 1, "maximum": 730}},
        ("gateway", "symbol"))
def fetch_bars(ctx: Context, args: dict) -> dict:
    tf, days = args.get("timeframe") or "1h", int(args.get("days") or 90)
    ctx.progress(f"Fetching {args['symbol']} {tf}, {days} days, through {args['gateway']}")
    ok, out = _bars.fetch_in_process(ctx.ws, args["gateway"], args["symbol"], tf, days)
    if not ok:
        raise ActionError(out or "the fetch failed")
    try:
        summary = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        summary = {"output": out}
    return {"bar_set": summary}


# ── backtests ────────────────────────────────────────────────────────────────
SIM_PROPS = {
    "half_spread_bps": {"type": "number", "description": "the ticker: close ± this (default 1)"},
    "maker_fee_bps": {"type": "number", "description": "default 1.5"},
    "taker_fee_bps": {"type": "number", "description": "default 4.5"},
    "fill": {"type": "string", "enum": ["through", "touch"],
             "description": "through (default): a resting buy fills when the next bar's low "
                            "is below it; touch: at or below"},
    "market_orders": {"type": "boolean", "description": "an MT5-style venue: nothing rests"},
    "min_size": {"type": "number"}, "tick": {"type": "number"}, "lot": {"type": "number"},
    "capital": {"type": "number", "description": "for return % (quote currency)"},
}


def _bar_set(ctx: Context, set_id: Optional[str]) -> _bars.BarSet:
    set_id = set_id or (ctx.doc.get("setup") or {}).get("bars")
    if not set_id:
        raise ActionError("which bar set? (list_bar_sets; fetch_bars for a new one)")
    s = _bars.find(ctx.ws, set_id)
    if s is None:
        raise ActionError(f"no bar set {set_id!r} (list_bar_sets)")
    return s


def _day_ts(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError as e:
        raise ActionError(f"{text!r}: a date YYYY-MM-DD") from e
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def backtest(ctx: Context, template: str, inputs: dict, set_id: Optional[str],
             sim_cfg: dict, sweep: Optional[dict] = None, since: Optional[str] = None,
             until: Optional[str] = None) -> dict:
    """Run one backtest and add it to the open file (the page's Run button
    and the ``run_backtest`` action)."""
    t = library.find(ctx.ws, template)
    if t is None:
        raise ActionError(f"no template {template!r} (list_templates)")
    if not t.runnable:
        raise ActionError(f"{t.name}: {t.why_not}")
    s = _bar_set(ctx, set_id)
    job = {"template_dir": str(t.path), "inputs": inputs, "bars_file": str(s.path),
           "exchange": s.exchange, "symbol": s.symbol, "timeframe": s.timeframe,
           "sim": sim_cfg, "sweep": sweep or {}, "since": _day_ts(since),
           "until": _day_ts(until)}
    ctx.progress(f"Backtesting {t.label} on {s.symbol} {s.timeframe}"
                 + (f", {len(harness.combos(sweep))} runs" if sweep else ""))
    res = harness.run(job)
    if not res.get("ok"):
        raise ActionError(res.get("error") or "the backtest failed")
    res["bars_id"] = s.id
    res["source"] = t.source
    rid = notebook.add_run(ctx.doc, res)
    ctx.doc["setup"] = {"template": t.name, "inputs": inputs, "bars": s.id, "sim": sim_cfg,
                        "sweep": sweep or {}, "since": since, "until": until}
    blocks = ctx.doc.get("blocks") or []
    if sweep and not any(b.get("view") == "sweep" for b in blocks):
        for b in reversed(blocks):
            if b.get("view") in ("empty", "fills", "setup", "notes", "trades"):
                b["view"] = "sweep"
                break
    ctx.save()
    return {"run": rid, **run_summary(res), "sweep_best": [
        _r(row) for row in (res.get("sweep") or [])[:5]]}


@action("run_backtest", "Backtest a template on a bar set and show the run in the page's blocks. "
        "inputs: the template's settings by name (required ones must be set; the rest default; "
        "MAX_POSITION_UNITS / MAX_SHORT_UNITS / MAX_DAILY_LOSS_USD / CLOSE_ONLY are the engine's "
        "limits, applied as live). sweep: {SETTING: [values]} for up to 3 settings, 60 runs: "
        "the best run by net is kept whole, the others as figures (a sweep block lists them). "
        "Results are in the market's quote currency for the sizes set.",
        {"template": {"type": "string"},
         "bars": {"type": "string", "description": "a bar set id (default: the file's last)"},
         "inputs": {"type": "object", "description": "{SETTING: value}"},
         "sim": {"type": "object", "properties": SIM_PROPS, "additionalProperties": False},
         "sweep": {"type": "object", "description": "{SETTING: [values]}"},
         "since": {"type": "string", "description": "YYYY-MM-DD (UTC), first bar"},
         "until": {"type": "string", "description": "YYYY-MM-DD (UTC), bars before it"}},
        ("template",))
def run_backtest(ctx: Context, args: dict) -> dict:
    sim_cfg = dict(args.get("sim") or {})
    bad = [k for k in sim_cfg if k not in SIM_PROPS]
    if bad:
        raise ActionError(f"sim: unknown {', '.join(bad)}")
    return backtest(ctx, args["template"], dict(args.get("inputs") or {}), args.get("bars"),
                    sim_cfg, args.get("sweep"), args.get("since"), args.get("until"))


@action("select_run", "Show an earlier run of this file in the blocks.",
        {"run": {"type": "string", "description": "a run id from get_state"}}, ("run",))
def select_run(ctx: Context, args: dict) -> dict:
    for r in ctx.doc.get("runs") or []:
        if r.get("id") == args["run"]:
            ctx.doc["run"] = r["id"]
            ctx.save()
            return {"shown": run_summary(r)}
    raise ActionError(f"no run {args['run']!r} in this file")


# ── the page ─────────────────────────────────────────────────────────────────
@action("set_layout", "The page's layout: single (one block), columns (two side by side), "
        "top_two (one wide on top, two under it), grid (two by two). Optionally what each "
        "block shows, in order (views: " + ", ".join(notebook.VIEWS) + ").",
        {"layout": {"type": "string", "enum": list(notebook.LAYOUTS)},
         "views": {"type": "array", "items": {"type": "string",
                                               "enum": list(notebook.VIEWS)}}},
        ("layout",))
def set_layout(ctx: Context, args: dict) -> dict:
    notebook.set_layout(ctx.doc, args["layout"])
    views = args.get("views") or []
    for b, v in zip(ctx.doc["blocks"], views):
        b["view"] = v
    ctx.save()
    return {"blocks": [b["view"] for b in ctx.doc["blocks"]]}


@action("set_block", "What one block shows: " + "; ".join(f"{k}: {v}" for k, v in
                                                            notebook.VIEWS.items()) + ".",
        {"block": {"type": "integer", "minimum": 1, "maximum": 4,
                   "description": "1 = top left, in reading order"},
         "view": {"type": "string", "enum": list(notebook.VIEWS)}}, ("block", "view"))
def set_block(ctx: Context, args: dict) -> dict:
    blocks = ctx.doc.get("blocks") or []
    i = int(args["block"]) - 1
    if not 0 <= i < len(blocks):
        raise ActionError(f"the layout has {len(blocks)} blocks")
    blocks[i]["view"] = args["view"]
    ctx.save()
    return {"blocks": [b["view"] for b in blocks]}


@action("write_notes", "The file's markdown notes (a notes block shows them): replace them, or "
        "append to them. Write findings here rather than long chat replies.",
        {"markdown": {"type": "string", "maxLength": 12000},
         "append": {"type": "boolean"}}, ("markdown",))
def write_notes(ctx: Context, args: dict) -> dict:
    text = args["markdown"]
    if args.get("append") and ctx.doc.get("notes"):
        text = ctx.doc["notes"].rstrip() + "\n\n" + text
    ctx.doc["notes"] = text[:20000]
    if not any(b.get("view") == "notes" for b in ctx.doc.get("blocks") or []):
        for b in reversed(ctx.doc.get("blocks") or []):
            if b.get("view") in ("empty", "fills", "setup"):
                b["view"] = "notes"
                break
    ctx.save()
    return {"chars": len(ctx.doc["notes"])}


@action("rename_backtest", "Rename the open backtest file's title.",
        {"title": {"type": "string", "maxLength": 60}}, ("title",))
def rename_backtest(ctx: Context, args: dict) -> dict:
    ctx.doc["title"] = notebook.safe_name(args["title"])
    ctx.save()
    return {"title": ctx.doc["title"]}


# ── to the Strategy Panel ────────────────────────────────────────────────────
LIMIT_SETTINGS = {"max_long": "MAX_POSITION_UNITS", "max_short": "MAX_SHORT_UNITS",
                  "max_daily_loss": "MAX_DAILY_LOSS_USD",
                  "max_daily_volume": "MAX_DAILY_VOLUME_USD", "close_only": "CLOSE_ONLY"}


def panel_values(run: dict) -> dict:
    """A run's settings as a preset carries them: the inputs, and the
    limits it ran with that the inputs do not set."""
    values = dict(run.get("inputs") or {})
    for field_, name in LIMIT_SETTINGS.items():
        v = (run.get("sim") or {}).get(field_)
        if name not in values and v not in (None, False):
            values[name] = v
    return values


def export_run(ctx: Context, preset_name: str, run_id: Optional[str] = None,
               notes: str = "") -> dict:
    run_ = None
    for r in ctx.doc.get("runs") or []:
        if r.get("id") == (run_id or ctx.doc.get("run")):
            run_ = r
    if run_ is None:
        raise ActionError("no run to export: run a backtest first")
    tpl = run_.get("template") or {}
    t = library.find(ctx.ws, tpl.get("name") or "")
    if t is None:
        raise ActionError(f"the template {tpl.get('name')!r} is no longer in the workspace")
    if tpl.get("code_hash") and t.code_hash != tpl["code_hash"]:
        raise ActionError(f"{t.name}'s code changed since this run: run it again first")
    m = run_.get("metrics") or {}
    note = notes or (f"backtest {ctx.doc.get('title')}: {run_.get('symbol')} "
                     f"{run_.get('timeframe')}, net {m.get('net', 0):,.2f}, "
                     f"{m.get('round_trips', 0)} round trips")
    market = {"exchange": run_.get("exchange") or "", "symbol": run_.get("symbol") or ""}
    if market["exchange"] in ("csv", "backtest", "synthetic"):
        market = {}
    out = library.to_panel(ctx.ws, t, panel_values(run_), preset_name=preset_name,
                           market=market, notes=note, source=f"backtest:{ctx.path.stem}")
    ctx.doc.setdefault("exports", []).append({"run": run_["id"], **{
        k: out[k] for k in ("template", "preset", "preset_file")}})
    ctx.save()
    return out


@action("to_strategy_panel", "Make the shown run a strategy the Strategy Panel can run: its "
        "template goes into the workspace's packages (when not there) and the run's settings "
        "are saved as a preset of it. In the panel, New Strategy → the template → the preset "
        "adds it in DRY RUN; the user picks the gateway. Only when the user asks for it.",
        {"preset": {"type": "string", "description": "lower_case_name, 2-48 characters"},
         "run": {"type": "string", "description": "a run id (default: the shown run)"},
         "notes": {"type": "string", "maxLength": 400}}, ("preset",))
def to_strategy_panel(ctx: Context, args: dict) -> dict:
    return export_run(ctx, args["preset"], args.get("run"), args.get("notes") or "")


# ── authoring: new templates, new strategies ──────────────────────────────────
@action("template_code", "One template's strategy.json and Python code, to learn the SDK from "
        "or to base a new template on (create_template writes a NEW one; templates are "
        "never edited in place).",
        {"template": {"type": "string", "description": "its name"}}, ("template",),
        read_only=True)
def template_code(ctx: Context, args: dict) -> dict:
    t = library.find(ctx.ws, args["template"])
    if t is None or t.manifest is None:
        raise ActionError(f"no readable template {args['template']!r} (list_templates)")
    entry = Path(t.path) / t.manifest.entry
    try:
        code = entry.read_text(encoding="utf-8")
    except OSError as e:
        raise ActionError(f"{entry.name}: {e}") from e
    try:
        manifest = json.loads((Path(t.path) / "strategy.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    return {"template": t.name, "source": t.source, "strategy_json": manifest,
            "code": code[:20_000], "truncated": len(code) > 20_000}


SDK_GUIDE = (
    "The code is ONE Python module with ONE class subclassing SingleExchangeBot "
    "(from atjte.sdk.single_exchange import SingleExchangeBot, setting, log). Read every input "
    "at module level: NAME = setting('NAME'). Implement quotes(self) -> list of "
    "self.quote(side, price, size, key=..., purpose='entry'|'exit', post_only=True): the "
    "orders that SHOULD rest now, absolute price, size in base units; return [] for none. "
    "Helpers: self.mid(), self.best_bid(), self.best_ask(), self.position() (signed base "
    "units), self.now() (epoch seconds: ALWAYS this, never time.time(), so a backtest can "
    "replay time), self.min_order_size(), self.tick_size(). Optional: state(self) -> dict "
    "(shown on the panel), on_fill(self, side, units, price, key). Keep state in self.* "
    "attributes set in quotes() on first use (getattr is not allowed: initialise in a "
    "class attribute or check `if self.x is None`). Imports allowed: math, statistics, "
    "collections, dataclasses, typing, itertools, functools, enum, bisect, heapq and "
    "atjte.sdk.single_exchange only; no files, network, processes, eval, getattr, dunder "
    "names. The engine applies MAX_POSITION_UNITS / MAX_SHORT_UNITS / MAX_DAILY_LOSS_USD "
    "itself (added as required inputs when missing). Look at a built-in template first "
    "(template_code grid_ladder).")


@action("create_template", "Write a NEW Single-Exchange strategy template — only when the user "
        "asks for a new strategy idea the existing templates cannot express. " + SDK_GUIDE +
        " It is checked, smoke-backtested (on `bars` when given, else synthetic bars) and "
        "only then saved to the workspace's packages, where the Strategy Panel's Templates "
        "tab lists it, marked as written by Lambda. A failure saves nothing: read the "
        "error, fix the code, call again. After it, run_backtest it on real bars.",
        {"name": {"type": "string", "description": "lower_snake_case, 3-41 characters, new"},
         "label": {"type": "string", "maxLength": 60},
         "description": {"type": "string", "maxLength": 1200,
                         "description": "what it does and how, for the user"},
         "inputs": {"type": "array", "maxItems": 40, "items": {
             "type": "object", "additionalProperties": False, "required": ["name", "type"],
             "properties": {
                 "name": {"type": "string", "description": "UPPER_SNAKE"},
                 "label": {"type": "string"}, "help": {"type": "string"},
                 "type": {"type": "string",
                          "enum": ["number", "integer", "boolean", "choice", "text"]},
                 "default": {}, "min": {"type": "number"}, "max": {"type": "number"},
                 "choices": {"type": "array", "items": {"type": ["string", "number"]}},
                 "required": {"type": "boolean"}, "optional": {"type": "boolean"},
                 "size": {"type": "boolean",
                          "description": "true for a quantity in base units"},
                 "category": {"type": "string",
                              "description": "e.g. Signal Settings, Exposure Settings"}}}},
         "code": {"type": "string", "maxLength": 40000},
         "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
         "test_inputs": {"type": "object",
                         "description": "values for the smoke backtest (required inputs "
                                        "without one get a placeholder)"},
         "bars": {"type": "string", "description": "a bar set id for the smoke backtest"}},
        ("name", "label", "description", "inputs", "code"))
def create_template(ctx: Context, args: dict) -> dict:
    from . import template_author
    bar_set = None
    if args.get("bars"):
        bar_set = _bars.find(ctx.ws, args["bars"])
        if bar_set is None:
            raise ActionError(f"no bar set {args['bars']!r} (list_bar_sets)")
    if ctx.progress:
        ctx.progress(f"checking and smoke-testing template {args['name']}…")
    try:
        out = template_author.create(
            ctx.ws, name=args["name"], label=args["label"], description=args["description"],
            code=args["code"], inputs=args.get("inputs") or [], tags=args.get("tags"),
            test_inputs=args.get("test_inputs"), bar_set=bar_set)
    except template_author.TemplateError as e:
        raise ActionError(str(e)) from e
    ctx.doc.setdefault("authored", []).append({"kind": "template", "name": out["template"]})
    ctx.doc["code_template"] = out["template"]
    if "code" not in [b["view"] for b in ctx.doc["blocks"]]:
        ctx.doc["blocks"][-1]["view"] = "code"
    ctx.save()
    m = (out["smoke_test"].get("metrics") or {})
    out["smoke_test"] = {"bars": out["smoke_test"]["bars"], "fills": m.get("fills"),
                         "net": _r(m.get("net")), "notes": out["smoke_test"].get("notes")}
    return out


@action("create_strategy", "Add a strategy to the Strategy Panel's Main page — only when the "
        "user asks for it. From the shown run (or `run`) with its settings, or from a "
        "`template` with `inputs`. It saves the settings as a preset (named `name`) and adds "
        "the strategy from it, ALWAYS in DRY RUN with no gateway: the user picks the "
        "gateway and the market on the panel and goes live there.",
        {"name": {"type": "string", "description": "lower_case_name, 2-48 characters"},
         "run": {"type": "string", "description": "a run id (default: the shown run)"},
         "template": {"type": "string", "description": "instead of a run: a template"},
         "inputs": {"type": "object", "description": "with template: its settings"},
         "notes": {"type": "string", "maxLength": 400}}, ("name",))
def create_strategy(ctx: Context, args: dict) -> dict:
    from .. import presets
    from ..panel import importer
    if args.get("template"):
        t = library.find(ctx.ws, args["template"])
        if t is None or not t.runnable:
            raise ActionError(f"{args['template']}: "
                              f"{t.why_not if t else 'no such template (list_templates)'}")
        try:
            out = library.to_panel(ctx.ws, t, dict(args.get("inputs") or {}),
                                   preset_name=args["name"], notes=args.get("notes") or "",
                                   source=f"lambda:{ctx.path.stem}")
        except (ValueError, presets.PresetError) as e:
            raise ActionError(str(e)) from e
    else:
        try:
            out = export_run(ctx, args["name"], args.get("run"), args.get("notes") or "")
        except (ValueError, presets.PresetError) as e:
            raise ActionError(str(e)) from e
    p = presets.find(ctx.ws, out["template"], out["preset"])
    if p is None:
        raise ActionError("the preset was not saved")
    try:
        folder, notes = importer.add_preset(ctx.ws, Path(out["package"]), p)
    except ValueError as e:
        raise ActionError(f"the Strategy Panel refused it: {e}") from e
    project = Path(folder).parent.parent
    ctx.doc.setdefault("authored", []).append({"kind": "strategy", "name": project.name})
    ctx.save()
    return {"strategy": project.name, "template": out["template"], "preset": out["preset"],
            "dry_run": True, "gateway": None, "notes": notes,
            "next": "on the Strategy Panel's Main: Unassigned → its Settings tab → pick the "
                    "gateway and symbol; LIVE only by the user"}
