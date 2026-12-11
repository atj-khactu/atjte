"""BACKTEST FILES: what the backtester's navigator lists and its tabs open.

One JSON document per backtest, in folders under
``<workspace>/backtests/`` (the navigator's tree; a removed one is MOVED
to ``backtests/_removed/``)::

    {"format": "atjte-backtest", "version": 1, "title": "BTC grid",
     "layout": "top_two",                  # one of LAYOUTS
     "blocks": [{"view": "equity"}, {"view": "results"}, {"view": "trades"}],
     "setup": {"template": "grid_ladder", "inputs": {...}, "bars": "<bar set id>",
               "sim": {...}, "sweep": {...}},
     "runs": [<a harness result, + "id" and "t">, ...],   # newest last, at most MAX_RUNS
     "run": "<the run the blocks show>",
     "notes": "markdown",
     "chat": [{"role": "user" | "assistant" | "step", "text": ...}],
     "messages": [<the Claude conversation: the API's own messages>]}

LAYOUTS are the page's shapes: ``single`` (one block), ``columns`` (two
side by side), ``top_two`` (one wide on top, two under it), ``grid`` (two
by two). VIEWS are what a block shows (:data:`VIEWS`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

FORMAT = "atjte-backtest"
FORMAT_VERSION = 1
FOLDER = "backtests"
REMOVED = "_removed"
SUFFIX = ".json"
#: layout → how many blocks it has
LAYOUTS = {"single": 1, "columns": 2, "top_two": 3, "grid": 4}
LAYOUT_LABELS = {"single": "One block", "columns": "Two columns",
                 "top_two": "One over two", "grid": "Two by two"}
#: what a block can show
VIEWS = {
    "equity": "the run's equity curve (and position)",
    "price": "the market's closes with the run's fills",
    "results": "the run's figures",
    "trades": "the run's round trips",
    "fills": "the run's fills",
    "sweep": "a sweep's runs, best first",
    "setup": "the template, its inputs, the bars and the simulator's settings",
    "notes": "the file's markdown notes",
    "code": "a template's code (the one Lambda last wrote, else the shown run's)",
    "empty": "nothing",
}
DEFAULT_VIEWS = {"single": ["equity"], "columns": ["equity", "results"],
                 "top_two": ["equity", "results", "trades"],
                 "grid": ["equity", "price", "results", "trades"]}
MAX_RUNS = 20
_NAME_RE = re.compile(r"[^A-Za-z0-9 _.-]+")


def root(ws) -> Path:
    return Path(ws.root) / FOLDER


def new_doc(title: str) -> dict:
    return {"format": FORMAT, "version": FORMAT_VERSION, "title": title,
            "layout": "top_two", "blocks": [{"view": v} for v in DEFAULT_VIEWS["top_two"]],
            "setup": {}, "runs": [], "run": None, "notes": "", "chat": [], "messages": [],
            "created": time.strftime("%Y-%m-%d %H:%M")}


def check(doc: Any) -> dict:
    """A document as loaded: unknown layouts / views repaired, never trusted."""
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("not a backtest file")
    d = new_doc(str(doc.get("title") or "Backtest"))
    d.update({k: v for k, v in doc.items() if k in d})
    if d["layout"] not in LAYOUTS:
        d["layout"] = "top_two"
    blocks = [b if isinstance(b, dict) else {} for b in (d.get("blocks") or [])]
    blocks = [{**b, "view": b.get("view") if b.get("view") in VIEWS else "empty"}
              for b in blocks]
    n = LAYOUTS[d["layout"]]
    blocks += [{"view": "empty"} for _ in range(n - len(blocks))]
    d["blocks"] = blocks[:n]
    for k in ("runs", "chat", "messages"):
        if not isinstance(d.get(k), list):
            d[k] = []
    if not isinstance(d.get("setup"), dict):
        d["setup"] = {}
    return d


def safe_name(text: str) -> str:
    name = _NAME_RE.sub("", str(text or "")).strip().strip(".")
    return name[:60] or "Backtest"


@dataclass
class Entry:
    path: Path
    rel: str            # e.g. "Gold/xau grid" (no suffix)
    title: str
    mtime: float


def listing(ws) -> tuple[list[str], list[Entry]]:
    """``(folders, files)`` under the backtests folder, relative, sorted."""
    r = root(ws)
    folders, files = [], []
    if not r.is_dir():
        return folders, files
    for p in sorted(r.rglob("*")):
        rel = p.relative_to(r)
        if rel.parts and rel.parts[0] == REMOVED:
            continue
        if p.is_dir():
            folders.append(rel.as_posix())
        elif p.suffix == SUFFIX:
            try:
                title = json.loads(p.read_text(encoding="utf-8")).get("title") or p.stem
            except (OSError, ValueError, AttributeError):
                title = p.stem
            files.append(Entry(p, rel.with_suffix("").as_posix(), str(title), p.stat().st_mtime))
    return folders, files


def path_of(ws, rel: str) -> Path:
    r = root(ws).resolve()
    p = (r / (rel + SUFFIX)).resolve()
    if r not in p.parents:
        raise ValueError(f"{rel!r} is outside the backtests folder")
    return p


def load(path: Path) -> dict:
    return check(json.loads(Path(path).read_text(encoding="utf-8")))


def save(path: Path, doc: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, default=str), encoding="utf-8")
    os.replace(tmp, path)


def create(ws, title: str, folder: str = "") -> Path:
    """A new backtest file (a free name: "Backtest 2" when taken)."""
    base = safe_name(title)
    folder = "/".join(safe_name(p) for p in folder.split("/") if p.strip()) if folder else ""
    name, n = base, 1
    while True:
        rel = f"{folder}/{name}" if folder else name
        p = path_of(ws, rel)
        if not p.exists():
            break
        n += 1
        name = f"{base} {n}"
    save(p, new_doc(name))
    return p


def make_folder(ws, folder: str) -> Path:
    rel = "/".join(safe_name(p) for p in folder.split("/") if p.strip())
    if not rel:
        raise ValueError("a folder name")
    p = root(ws) / rel
    p.mkdir(parents=True, exist_ok=True)
    return p


def move(ws, path: Path, folder: str) -> Path:
    """File *path* under *folder* ('' = the top), keeping its name."""
    dest_dir = make_folder(ws, folder) if folder.strip() else root(ws)
    dest = dest_dir / Path(path).name
    if dest.exists() and dest.resolve() != Path(path).resolve():
        raise FileExistsError(f"{folder}/{Path(path).name} exists")
    shutil.move(str(path), str(dest))
    return dest


def remove(ws, path: Path) -> Path:
    """MOVE a file to ``_removed/`` (never deleted)."""
    d = root(ws) / REMOVED
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"{Path(path).stem}_{time.strftime('%Y%m%d_%H%M%S')}{SUFFIX}"
    shutil.move(str(path), str(dest))
    return dest


def rename(ws, path: Path, name: str) -> Path:
    """Backtest file *path* renamed in its folder: the file and its title.
    Raises ValueError (nothing changed) when the name is taken."""
    path = Path(path)
    new = safe_name(name)
    dest = path.with_name(new + SUFFIX)
    if dest.exists() and dest.resolve() != path.resolve():
        raise ValueError(f"{new} exists in this folder")
    doc = load(path)
    doc["title"] = new
    if dest.resolve() != path.resolve():
        path.rename(dest)            # a case-only rename too (Windows: same file)
    save(dest, doc)
    return dest


def folder_path(ws, rel: str) -> Path:
    r = root(ws).resolve()
    p = (r / rel).resolve()
    if r not in p.parents or (p.relative_to(r).parts or ("",))[0] == REMOVED:
        raise ValueError(f"{rel!r} is not a folder of backtests")
    return p


def rename_folder(ws, rel: str, name: str) -> Path:
    """Folder *rel* renamed in place (its backtests move with it)."""
    src = folder_path(ws, rel)
    new = safe_name(name)
    dest = src.with_name(new)
    if dest.exists() and dest.resolve() != src.resolve():
        raise ValueError(f"{new} exists here")
    src.rename(dest)
    return dest


def remove_folder(ws, rel: str) -> Path:
    """MOVE a folder (and every backtest in it) to ``_removed/``."""
    src = folder_path(ws, rel)
    d = root(ws) / REMOVED
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"{src.name}_{time.strftime('%Y%m%d_%H%M%S')}"
    shutil.move(str(src), str(dest))
    return dest


# ── runs ─────────────────────────────────────────────────────────────────────
def add_run(doc: dict, result: dict) -> str:
    rid = uuid.uuid4().hex[:8]
    result = dict(result, id=rid, t=time.strftime("%Y-%m-%d %H:%M:%S"))
    doc["runs"] = (doc.get("runs") or [])[-(MAX_RUNS - 1):] + [result]
    doc["run"] = rid
    return rid


def current_run(doc: dict) -> Optional[dict]:
    rid = doc.get("run")
    for r in reversed(doc.get("runs") or []):
        if rid is None or r.get("id") == rid:
            return r
    return None


def set_layout(doc: dict, layout: str) -> None:
    if layout not in LAYOUTS:
        raise ValueError(f"layout {layout!r}: one of {', '.join(LAYOUTS)}")
    old = [b.get("view") for b in doc.get("blocks") or [] if b.get("view") != "empty"]
    n = LAYOUTS[layout]
    views = old[:n] + [v for v in DEFAULT_VIEWS[layout] if v not in old][: max(0, n - len(old))]
    views += ["empty"] * (n - len(views))
    doc["layout"] = layout
    doc["blocks"] = [{"view": v} for v in views]
