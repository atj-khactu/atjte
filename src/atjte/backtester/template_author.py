"""NEW STRATEGY TEMPLATES written by Lambda (the ``create_template``
action): a Single-Exchange package — ``strategy.json`` + one module with one
:class:`atjte.sdk.single_exchange.SingleExchangeBot` subclass — checked,
smoke-backtested and only then put in the workspace's ``packages/``, where
the Strategy Panel's Templates tab lists it and the backtester runs it.

The checks, in order (any failure writes nothing and is answered to Lambda,
which fixes the code and tries again):

1. a NEW name: no template of that name anywhere (packages, installed
   types, built-in ones) — a revision is a new name, never an overwrite;
2. the code (:func:`check_code`): Python that parses; imports only from
   :data:`ALLOWED_IMPORTS`; no file, process, network or dynamic-code access
   (:data:`BANNED_NAMES`, no dunder attribute or name); exactly one
   ``SingleExchangeBot`` subclass with a ``quotes`` method;
3. the manifest, read by :mod:`atjte.custom_types` like any package's; the
   engine's risk inputs ``MAX_POSITION_UNITS`` and ``MAX_DAILY_LOSS_USD``
   are added (required) when the inputs leave them out;
4. a smoke backtest in its own process (:mod:`.harness`) on a bar set, or on
   synthetic bars: it must finish with no strategy error.

These checks keep a mistake from reaching the panel; they are NOT a sandbox.
The package is marked ``"author": "Lambda (AI)"`` and tagged ``ai-generated``,
and the Strategy Panel adds a strategy of it in DRY RUN only.
"""
from __future__ import annotations

import ast
import json
import math
import random
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

from .. import custom_types as ct
from . import harness, library

#: what a template's module may import (a module, or ``from`` one of these)
ALLOWED_IMPORTS = frozenset({
    "__future__", "math", "statistics", "collections", "dataclasses", "typing", "itertools",
    "functools", "enum", "bisect", "heapq", "atjte.sdk.single_exchange",
})
#: names a template's code may not use (file / process / dynamic code)
BANNED_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "input", "breakpoint", "exit", "quit", "memoryview",
    "help", "__builtins__",
})
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
AUTHOR = "Lambda (AI)"
MAX_CODE = 40_000
#: the engine's risk inputs every template carries (required: the engine
#: refuses a LIVE start without them)
RISK_INPUTS = (
    {"name": "MAX_POSITION_UNITS", "label": "Max long (base units)", "type": "number",
     "required": True, "min": 0, "size": True, "category": "Exposure Settings"},
    {"name": "MAX_DAILY_LOSS_USD", "label": "Daily loss limit (quote currency)",
     "type": "number", "required": True, "min": 0, "category": "Maximum Loss Settings"},
)


class TemplateError(ValueError):
    """Why a template was not created (said to Lambda, which fixes it)."""


def check_code(code: str) -> tuple[str, list[str]]:
    """``(the SingleExchangeBot subclass's name, problems)``."""
    if len(code) > MAX_CODE:
        return "", [f"the code is {len(code):,} characters: at most {MAX_CODE:,}"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return "", [f"syntax error line {e.lineno}: {e.msg}"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in ALLOWED_IMPORTS:
                    problems.append(f"line {node.lineno}: import {a.name} — allowed: "
                                    + ", ".join(sorted(ALLOWED_IMPORTS - {"__future__"})))
        elif isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "") not in ALLOWED_IMPORTS:
                problems.append(f"line {node.lineno}: from {node.module} import … — allowed: "
                                + ", ".join(sorted(ALLOWED_IMPORTS - {"__future__"})))
            if any(a.name == "*" for a in node.names):
                problems.append(f"line {node.lineno}: no `import *`")
        elif isinstance(node, ast.Name) and (node.id in BANNED_NAMES
                                             or node.id.startswith("__")):
            problems.append(f"line {node.lineno}: {node.id} is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__") \
                and node.attr != "__init__":
            problems.append(f"line {node.lineno}: .{node.attr} is not allowed")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            problems.append(f"line {node.lineno}: no global / nonlocal state")
    bots = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = {b.id if isinstance(b, ast.Name) else getattr(b, "attr", "")
                     for b in node.bases}
            if "SingleExchangeBot" in bases:
                bots.append(node)
    if len(bots) != 1:
        problems.append(f"{len(bots)} SingleExchangeBot subclasses: exactly one, at the top "
                        "level (from atjte.sdk.single_exchange import SingleExchangeBot)")
        return "", problems
    methods = {n.name for n in bots[0].body if isinstance(n, ast.FunctionDef)}
    if "quotes" not in methods:
        problems.append(f"{bots[0].name} has no quotes() method")
    return bots[0].name, problems


def _inputs(inputs: list) -> list[dict]:
    out, names = [], set()
    for i, raw in enumerate(inputs or []):
        if not isinstance(raw, dict) or not raw.get("name"):
            raise TemplateError(f"inputs[{i}]: an object with a name")
        d = dict(raw)
        d["name"] = str(d["name"]).strip().upper()
        if d["name"] in names:
            raise TemplateError(f"input {d['name']} twice")
        names.add(d["name"])
        out.append(d)
    for r in RISK_INPUTS:
        if r["name"] not in names:
            out.append(dict(r))
    return out


def manifest_doc(name: str, label: str, description: str, inputs: list, cls: str,
                 tags: list) -> dict:
    return {
        "format": ct.FORMAT,
        "version": 1, "name": name, "label": label, "description": description,
        "base": "single_exchange", "entry": f"{name}.py", "class": cls,
        "metadata": {"author": AUTHOR, "version": "1.0.0", "created": time.strftime("%Y-%m-%d"),
                     "tags": sorted({*(str(t) for t in tags or []), "ai-generated"}),
                     "requirements": []},
        "legs": {"venue": {"market_kind": "auto"}},
        "inputs": _inputs(inputs),
    }


def synthetic_bars(n: int = 1500, step_ms: int = 900_000, seed: int = 11) -> list:
    """A random walk with some trend and some chop: enough to exercise a
    strategy's code, never to judge it."""
    rnd = random.Random(seed)
    rows, p, t0 = [], 100.0, int(time.time() // 86400 * 86400 * 1000) - n * step_ms
    for i in range(n):
        o = p
        p *= 1 + 0.0004 * math.sin(i / 150) + rnd.gauss(0, 0.002)
        rows.append([t0 + i * step_ms, o, max(o, p) * (1 + abs(rnd.gauss(0, 0.0008))),
                     min(o, p) * (1 - abs(rnd.gauss(0, 0.0008))), p, 1.0])
    return rows


def _test_values(m: ct.Manifest, given: dict) -> dict:
    """The smoke run's inputs: those given, else defaults; a required input
    with neither gets a placeholder (1 unit; a loss limit no run reaches)."""
    out = dict(given or {})
    for i in m.inputs:
        if i.name in out or not i.required:
            continue
        out[i.name] = 1e9 if "LOSS" in i.name or "VOLUME" in i.name else 1.0
    return out


def create(ws, *, name: str, label: str, description: str, code: str, inputs: list,
           tags: Optional[list] = None, test_inputs: Optional[dict] = None,
           bar_set=None) -> dict:
    """Check, smoke-test and install a new template. Raises TemplateError
    (nothing written) with every problem found."""
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        raise TemplateError("name: 3-41 characters, a-z, 0-9 and _, starting with a letter")
    taken = {t.name for t in library.templates(ws)}
    dest = library.packages_dir(ws) / name
    if name in taken or dest.exists():
        raise TemplateError(f"a template named {name} exists: a new template needs a new name "
                            f"(a revision too, e.g. {name}_v2)")
    if not (label or "").strip() or not (description or "").strip():
        raise TemplateError("label and description are required")
    cls, problems = check_code(code)
    if problems:
        raise TemplateError("the code: " + "; ".join(problems))

    stage_root = Path(ws.data_dir) / "backtester" / "staging"
    stage = stage_root / f"{name}-{uuid.uuid4().hex[:8]}"
    stage.mkdir(parents=True)
    try:
        doc = manifest_doc(name, label.strip(), description.strip(), inputs, cls, tags or [])
        (stage / "strategy.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
        (stage / f"{name}.py").write_text(code.rstrip() + "\n", encoding="utf-8")
        try:
            m = ct.load_manifest(stage)
        except ct.ManifestError as e:
            raise TemplateError(f"strategy.json: {e}") from e
        values = _test_values(m, test_inputs or {})
        bad = ct.check_values(m, values)
        if bad:
            raise TemplateError("test_inputs: " + "; ".join(map(str, bad)))
        job = {"template_dir": str(stage), "inputs": values}
        if bar_set is not None:
            job.update(bars_file=str(bar_set.path), exchange=bar_set.exchange,
                       symbol=bar_set.symbol, timeframe=bar_set.timeframe)
        else:
            job.update(bars=synthetic_bars(), exchange="synthetic", symbol="TEST/USD",
                       timeframe="15m")
        res = harness.run(job, timeout_s=300)
        if not res.get("ok"):
            raise TemplateError(f"the smoke backtest failed: {res.get('error')}"
                                + (f"\n{res.get('log')}" if res.get("log") else ""))
        errs = (res.get("result") or {}).get("errors") or []
        if (res.get("metrics") or {}).get("strategy_errors") or errs:
            raise TemplateError("the smoke backtest ran, but the strategy raised: "
                                + "; ".join(errs[:5]))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(stage), str(dest))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    t = library.find(ws, name)
    return {"template": name, "label": label, "package": str(dest),
            "code_hash": t.code_hash if t else None, "class": cls,
            "inputs": [i["name"] for i in doc["inputs"]],
            "smoke_test": {"bars": bar_set.id if bar_set is not None else "synthetic",
                           "inputs": values, "metrics": res.get("metrics"),
                           "notes": res.get("notes")}}
