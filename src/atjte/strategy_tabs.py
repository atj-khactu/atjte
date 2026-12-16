"""A strategy type's OWN tabs: extra data under its price chart on the
panel's Chart tab (``"tabs"`` in its ``strategy.json``). Without any, the
chart takes the whole tab.

::

    "tabs": [
      {"name": "Hedge", "panels": [
        {"type": "stat", "items": [{"key": "spot", "label": "Spot"},
                                   {"key": "short", "label": "Short", "digits": 4}]},
        {"type": "lines", "title": "Position", "series": [{"key": "spot"},
                                                          {"key": "short"}]}]},
      {"name": "Levels", "panels": [
        {"type": "table", "source": "levels", "columns": ["Ratio", "Price"]}]}
    ]

Panel types:

- ``stat`` — figures of the bot's state now: ``items`` of ``{key, label,
  digits?, suffix?}``;
- ``lines`` — figures over time (the engine keeps them every
  :data:`atjte.engines.single.single_engine.HISTORY_S` in
  ``report/state_history.jsonl``): ``series`` of ``{key, label?}``,
  ``title``;
- ``table`` — a dict (one row per key) or a list of dicts (one row each) of
  the state: ``source``, ``columns`` (headers, optional), ``title``.

A ``key`` is a name the strategy's ``state()`` returns, or a dotted path
into the bot's heartbeat (``legs.perp.pos_units``, ``risk.volume``,
``pos_units``). Only numbers can be drawn as lines.
"""
from __future__ import annotations

import re
from typing import Any

PANEL_TYPES = ("stat", "lines", "table")
MAX_TABS = 6
MAX_PANELS = 6
MAX_ITEMS = 12
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")


class TabsError(ValueError):
    """A ``tabs`` block that cannot be shown — the message says why."""


def _key(v: Any, where: str) -> str:
    k = str(v or "")
    if not _KEY.fullmatch(k):
        raise TabsError(f"{where}: key {v!r} must be a name or a dotted path (a.b.c)")
    return k


def _text(v: Any, n: int = 40) -> str:
    return str(v or "")[:n]


def parse(raw: Any) -> list[dict]:
    """The checked, normalised tabs of a manifest's ``tabs`` (``[]`` = none)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TabsError("tabs: a list of {name, panels}")
    if len(raw) > MAX_TABS:
        raise TabsError(f"tabs: at most {MAX_TABS}")
    out, names = [], set()
    for i, t in enumerate(raw):
        where = f"tabs[{i}]"
        if not isinstance(t, dict):
            raise TabsError(f"{where}: an object {{name, panels}}")
        name = _text(t.get("name"), 24).strip()
        if not name:
            raise TabsError(f"{where}: a name")
        if name.lower() in names:
            raise TabsError(f"{where}: the name {name!r} twice")
        names.add(name.lower())
        panels = t.get("panels")
        if not isinstance(panels, list) or not panels:
            raise TabsError(f"{where} ({name}): panels, a list of at least one")
        if len(panels) > MAX_PANELS:
            raise TabsError(f"{where} ({name}): at most {MAX_PANELS} panels")
        out.append({"name": name, "panels": [_panel(p, f"{where}.panels[{j}]")
                                             for j, p in enumerate(panels)]})
    return out


def _panel(p: Any, where: str) -> dict:
    if not isinstance(p, dict):
        raise TabsError(f"{where}: an object with a type")
    typ = p.get("type")
    if typ not in PANEL_TYPES:
        raise TabsError(f"{where}: type {typ!r} is not one of {', '.join(PANEL_TYPES)}")
    out: dict = {"type": typ, "title": _text(p.get("title"))}
    if typ == "stat":
        items = p.get("items")
        if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
            raise TabsError(f"{where}: items, 1 to {MAX_ITEMS} of {{key, label}}")
        out["items"] = []
        for j, it in enumerate(items):
            it = it if isinstance(it, dict) else {"key": it}
            d = it.get("digits")
            if d is not None and (not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 10):
                raise TabsError(f"{where}.items[{j}]: digits 0..10")
            out["items"].append({"key": _key(it.get("key"), f"{where}.items[{j}]"),
                                 "label": _text(it.get("label")) or str(it.get("key")),
                                 "digits": d, "suffix": _text(it.get("suffix"), 8)})
    elif typ == "lines":
        series = p.get("series")
        if not isinstance(series, list) or not series or len(series) > MAX_ITEMS:
            raise TabsError(f"{where}: series, 1 to {MAX_ITEMS} of {{key, label}}")
        out["series"] = []
        for j, s in enumerate(series):
            s = s if isinstance(s, dict) else {"key": s}
            out["series"].append({"key": _key(s.get("key"), f"{where}.series[{j}]"),
                                  "label": _text(s.get("label")) or str(s.get("key"))})
    else:
        out["source"] = _key(p.get("source"), where)
        cols = p.get("columns") or []
        if not isinstance(cols, list) or len(cols) > MAX_ITEMS:
            raise TabsError(f"{where}: columns, a list of headers")
        out["columns"] = [_text(c, 24) for c in cols]
    return out


def keys(tabs: list[dict]) -> set[str]:
    """Every state key the tabs read."""
    out: set[str] = set()
    for t in tabs:
        for p in t["panels"]:
            out.update(i["key"] for i in p.get("items") or [])
            out.update(s["key"] for s in p.get("series") or [])
            if p.get("source"):
                out.add(p["source"])
    return out


def lookup(state: dict, key: str) -> Any:
    """*key* in a heartbeat: the strategy's own figures first (``custom``),
    then a dotted path from the top."""
    custom = state.get("custom") if isinstance(state.get("custom"), dict) else {}
    for root in (custom, state):
        cur: Any = root
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur is not None:
            return cur
    return None
