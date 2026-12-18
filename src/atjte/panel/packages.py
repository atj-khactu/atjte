"""The workspace's strategy PACKAGES (its templates): listed for the
Strategies tab and copied in by its Import, with no UI.

A package is a folder holding ``strategy.json`` + its code, or a ``.zip``
of one, in ``<workspace>/packages/`` at any depth. :func:`entries` lists
them, each with its state in this workspace (ACTIVE when a strategy on Main
runs its type, else ARCHIVE). :func:`add_to_workspace` copies one in from
anywhere on this machine (a BUNDLE when the zip ships presets in its
``presets/`` folder: those go to the workspace's presets of the template);
:func:`import_preset` copies in ONE preset (a ``.json`` file,
:mod:`atjte.presets`) of a template the workspace has. Only the files:
nothing is installed or run here, the Strategies tab's Import strategy does
that, after its check and "I trust this code".
"""
from __future__ import annotations

import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .. import custom_types as ct
from .. import presets
from . import importer

#: the workspace folder its strategy packages live in
PACKAGES = "packages"
#: folders never read
SKIP = {"__pycache__", "node_modules", "logs", "report"}
#: how deep packages are looked for below packages/
MAX_DEPTH = 8
#: the two sections, in order: on Main, then the rest
ACTIVE, ARCHIVE = "active", "archive"


def packages_root(ws) -> Path:
    return Path(ws.root) / PACKAGES


def is_zip_package(path: Path) -> bool:
    """A ``.zip`` holding a ``strategy.json`` at its top or one folder down."""
    try:
        with zipfile.ZipFile(path) as z:
            return any(n.replace("\\", "/").strip("/").split("/")[-1] == ct.MANIFEST
                       and n.replace("\\", "/").strip("/").count("/") <= 1
                       for n in z.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


# ── the list ─────────────────────────────────────────────────────────────────
@dataclass
class Entry:
    """One strategy line: a package (or a strategy zip, or a manifest that
    does not parse) with its state in this workspace."""
    path: Path
    label: str
    package: Optional[importer.Package] = None
    state: str = ""                       # importer.workspace_state's text
    users: int = 0                        # its strategies on Main
    broken: bool = False

    @property
    def section(self) -> str:
        return ACTIVE if self.users else ARCHIVE


def entries(ws, root: Optional[Path] = None) -> list[Entry]:
    """Every strategy under *root* (default ``packages/``, any depth),
    sorted by label: ACTIVE ones are on Main (a project runs their type),
    the rest go to the ARCHIVE."""
    root = packages_root(ws) if root is None else root
    found: list[Entry] = []
    pkgs: list[importer.Package] = []

    def walk(folder: Path, depth: int) -> None:
        try:
            subs = sorted(folder.iterdir(), key=lambda q: q.name.lower())
        except OSError:
            return
        here = {p.path: p for p in importer.find_packages(folder, folder.name)}
        pkgs.extend(here.values())
        for q in subs:
            if q.name.startswith((".", "_")) or q.name in SKIP:
                continue
            if q in here:
                continue
            if q.is_dir():
                if (q / ct.MANIFEST).is_file():
                    found.append(Entry(q, q.name, broken=True))
                elif depth < MAX_DEPTH:
                    walk(q, depth + 1)
            elif q.suffix.lower() == ".zip" and is_zip_package(q):
                found.append(Entry(q, q.name))

    if root.is_dir():
        walk(root, 0)
    state = importer.workspace_state(ws, pkgs) if pkgs else {}
    users = importer.type_users(ws)
    for p in pkgs:
        found.append(Entry(p.path, p.label, p, state.get(p.path, ""), users.get(p.name, 0)))
    return sorted(found, key=lambda e: (e.label.lower(), str(e.path)))


def is_fav(e: Entry, favs: set[str]) -> bool:
    return e.package is not None and e.package.name in favs


def favorites_first(rows: list[Entry], favs: set[str]) -> list[Entry]:
    """*rows* with the favorite templates first (each group keeps its order)."""
    return sorted(rows, key=lambda e: not is_fav(e, favs))


# ── the import ───────────────────────────────────────────────────────────────
class Exists(Exception):
    """The workspace already holds a package of that name, with other code."""

    def __init__(self, dest: Path) -> None:
        super().__init__(str(dest))
        self.dest = dest


def find_named(ws, name: str) -> Optional[Path]:
    """The package named *name* anywhere in ``packages/`` (it may have been
    moved into a folder), else None."""
    root = packages_root(ws)
    if not root.is_dir():
        return None
    for man in sorted(root.rglob(ct.MANIFEST)):
        try:
            if ct.load_manifest(man.parent).name == name:
                return man.parent
        except Exception:                                    # noqa: BLE001
            continue
    return None


def add_to_workspace(ws, src: Path, *, replace: bool = False,
                     notes: Optional[list] = None) -> tuple[Path, ct.Manifest]:
    """Copy the package at *src* (folder or zip) to
    ``<workspace>/packages/<its name>/``; ``(that folder, its manifest)``.
    Raises :class:`atjte.custom_types.ManifestError` for a package that would
    not install, :class:`Exists` when another package of that name is there
    — in any folder — (unless *replace*: then it is replaced where it is).
    The same code already there is not copied again. The presets it ships
    are copied to the workspace's presets either way (*notes* gets a line
    each, :func:`atjte.presets.import_shipped`)."""
    m, digest, root, tmp = ct.inspect_package(Path(src))
    notes = notes if notes is not None else []
    try:
        dest = find_named(ws, m.name) or packages_root(ws) / m.name
        if dest.exists():
            if dest.resolve() == root.resolve() or (dest / ct.MANIFEST).is_file() \
                    and ct.code_hash(dest) == digest:
                notes.extend(presets.import_shipped(ws, root, m.name))
                return dest, m
            if not replace:
                raise Exists(dest)
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(root, dest, ignore=lambda d, names: [
            n for n in names if ct._skipped(Path(d) / n)])
        notes.extend(presets.import_shipped(ws, root, m.name))
        return dest, m
    finally:
        if tmp is not None:
            tmp.cleanup()


def import_preset(ws, src: Path, *, replace: bool = False) -> presets.Preset:
    """Copy the preset file *src* into the workspace — only for a template
    the workspace has (its package in ``packages/``). Raises
    :class:`atjte.presets.PresetExists` for a name it has already (unless
    *replace*), :class:`atjte.presets.PresetError` otherwise."""
    p = presets.read_file(src)
    if find_named(ws, p.template) is None:
        raise presets.PresetError(f"a strategy of {p.template}, a template this workspace "
                                  f"does not have: import the template (or a bundle of "
                                  f"it) first")
    return presets.import_file(ws, src, replace=replace)
