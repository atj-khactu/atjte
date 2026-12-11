"""The workspaces the Strategy Panel knows, and which one it is in.

A workspace (:mod:`atjte.workspace`) holds everything the panel works on —
``strategies/``, ``data/``, ``gateways/``, ``strategy_types/``, ``env/`` —
so the panel's Settings tab chooses ONE from a list: the machine's
workspace registry (:mod:`atjte.workspace_registry`), which the gateway
setup's uniqueness check reads too.

A new workspace is made by NAME in the workspaces root (:func:`create`).

Which workspace ``atjte panel`` opens (:func:`resolve`): ``--workspace``,
else ``ATJTE_HOME``, else the one chosen last, else the one atjte finds
from the current folder (:func:`atjte.workspace.find`). The one it opens is
listed and becomes the current one.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from .. import workspace as _workspace
from ..workspace_registry import (current, forget, in_root, is_workspace,  # noqa: F401
                                  known, name_problem, remember, root_dir)


def resolve(explicit: Optional[Path] = None) -> _workspace.Workspace:
    """The workspace ``atjte panel`` opens (the module's order)."""
    if explicit is not None:
        root = by_name_or_path(explicit).resolve()
        if not is_workspace(root):
            raise _workspace.WorkspaceNotFound(
                f"{root} is not an atjte workspace (no {_workspace.MARKER}); "
                f"create one by name on the panel's Settings tab")
        return _workspace.from_root(root, source="explicit")
    if os.environ.get(_workspace.ENV_HOME):
        return _workspace.find()
    chosen = current()
    if chosen is not None:
        return chosen
    return _workspace.find()


def create(name: str) -> tuple[_workspace.Workspace, bool]:
    """The workspace NAMED *name* in the workspaces root
    (:func:`atjte.workspace_registry.root_dir`): made with its folders when
    new (``created`` True), opened when it is already one. Raises
    ``ValueError`` written for the user."""
    name = str(name or "").strip()
    why = name_problem(name)
    if why:
        raise ValueError(why)
    root = root_dir() / name
    if is_workspace(root):
        return _workspace.from_root(root, source="panel"), False
    if root.exists():
        raise ValueError(f"{root} exists and is not a workspace: pick another name")
    try:
        ws = _workspace.ensure(root, source="panel")
        # packages/: where its strategy packages go (the Strategies tab's)
        for d in (ws.gateways_dir, ws.types_dir, root / "packages"):
            d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ValueError(f"cannot create the workspace {name!r}: {e}") from e
    return ws, True


def by_name_or_path(raw) -> Path:
    """``--workspace``: a workspace's NAME (in the root, or a listed one's
    folder name), else a path."""
    text = str(raw)
    if not name_problem(text):
        for p in known():
            if p.name == text:
                return p
        return root_dir() / text
    return Path(text)


def activate(ws: _workspace.Workspace) -> None:
    """Make *ws* this PROCESS's workspace (atjte's own lookups, the clock,
    and every process it starts follow ``ATJTE_HOME``)."""
    os.environ[_workspace.ENV_HOME] = str(ws.root)
    _workspace.set_current(ws)
