"""The workspaces on this MACHINE: one list, the user's, kept outside every
workspace (a workspace cannot name the others)::

    %APPDATA%\\atjte\\workspaces.json      (Windows)
    ~/.config/atjte/workspaces.json       (elsewhere; ATJTE_WORKSPACES_FILE overrides)

    {"workspaces": ["C:\\\\...\\\\ws_a", "D:\\\\ws_b"], "current": "C:\\\\...\\\\ws_a"}

New workspaces are made BY NAME in one root folder, atjte's home
(:func:`atjte.workspace.default_home`: ``%LOCALAPPDATA%\\atjte``, where a
shipped application keeps its workspace) + ``workspaces\\<name>``
(``ATJTE_WORKSPACES_ROOT`` overrides the root). Every workspace in the root
is listed without being added; one made elsewhere (a development checkout)
is listed once something opened it.

Two things read it: the Strategy Panel's workspace dropdown
(:mod:`atjte.panel.workspaces`: ``current`` is the one it opens) and the
gateway setup's uniqueness check (:mod:`atjte.gateways.identity`: a gateway
connection already set up in ANOTHER listed workspace is refused). So every
program that works in a workspace lists it here: the Strategy Panel, and
ACP at its start and at every gateway setup.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from . import workspace as _workspace

FILE_ENV = "ATJTE_WORKSPACES_FILE"
FILE_NAME = "workspaces.json"
ROOT_ENV = "ATJTE_WORKSPACES_ROOT"
#: a workspace name: a folder name on every OS (no path, no trailing dot / space)
NAME_MAX = 40
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
             *(f"lpt{i}" for i in range(1, 10))}


def root_dir() -> Path:
    """Where workspaces made by name live (made when the first one is)."""
    env = os.environ.get(ROOT_ENV)
    if env:
        return Path(env)
    return _workspace.default_home() / "workspaces"


def name_problem(name: str) -> str:
    """Why *name* cannot be a workspace's ("" when it can)."""
    import re
    if not name:
        return "type a name"
    if len(name) > NAME_MAX:
        return f"at most {NAME_MAX} characters"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]*", name) or name.endswith((".", " ")):
        return "letters, digits, space, - _ and . only (starting with a letter or digit)"
    if name.split(".")[0].strip().lower() in _RESERVED:
        return f"{name!r} is a name Windows reserves"
    return ""


def in_root() -> list[Path]:
    """The workspaces in :func:`root_dir` (each a folder holding the marker)."""
    root = root_dir()
    try:
        return sorted((p for p in root.iterdir() if p.is_dir() and is_workspace(p)),
                      key=lambda p: p.name.lower())
    except OSError:
        return []


def registry_path() -> Path:
    env = os.environ.get(FILE_ENV)
    if env:
        return Path(env)
    base = os.environ.get("APPDATA")
    root = Path(base) / "atjte" if base else Path.home() / ".config" / "atjte"
    return root / FILE_NAME


def _read() -> dict:
    try:
        doc = json.loads(registry_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _write(doc: dict) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def is_workspace(root: Path) -> bool:
    return (Path(root) / _workspace.MARKER).is_file()


def listed() -> list[Path]:
    """The workspaces on the list, in the order they were added."""
    out: list[Path] = []
    for raw in _read().get("workspaces") or []:
        if isinstance(raw, str) and raw:
            p = Path(raw)
            if p not in out:
                out.append(p)
    return out


def known() -> list[Path]:
    """Every workspace: the ones in the root, then the others on the list (a
    listed folder that is no longer a workspace stays: the dropdown says so)."""
    out = in_root()
    for p in listed():
        if p not in out:
            out.append(p)
    return out


def current() -> Optional[_workspace.Workspace]:
    """The workspace the Strategy Panel chose last, if it is still one."""
    raw = _read().get("current")
    if isinstance(raw, str) and raw and is_workspace(Path(raw)):
        return _workspace.from_root(Path(raw), source="panel")
    return None


def remember(ws: _workspace.Workspace, make_current: bool = True) -> None:
    """List *ws* (once) and, by default, make it the current one."""
    doc = _read()
    roots = [str(p) for p in listed()]
    root = str(Path(ws.root).resolve())
    changed = root not in roots
    if changed:
        roots.append(root)
    if make_current and doc.get("current") != root:
        doc["current"] = root
        changed = True
    if changed:
        doc["workspaces"] = roots
        _write(doc)


def forget(root: Path) -> None:
    """Take *root* off the list (nothing on disk is touched)."""
    doc = _read()
    doc["workspaces"] = [str(p) for p in listed() if p != Path(root)]
    if doc.get("current") == str(root):
        doc.pop("current", None)
    _write(doc)
