"""The Templates tab's **Import** button: a strategy package from anywhere
on the machine (a folder holding ``strategy.json``, or a ``.zip`` of one —
a BUNDLE when it ships presets in its ``presets/`` folder, copied into the
workspace's presets of the template) copied into the workspace's
``packages/`` folder, where the tab's navigator lists it; or ONE preset
(a ``.json`` file, :mod:`atjte.presets`) of a template the workspace has.
Only the files: nothing is installed or run here — the tab's Import
strategy does that, after its check and "I trust this code".

:func:`add_to_workspace` is the copy; :class:`ImportPackageScreen` the
dialog (a folder browser, ".." to go up, or a typed path)."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static, Tree
from textual.widgets.tree import TreeNode

from .. import custom_types as ct
from .. import presets
from . import prefs
from .theme import AMBER, DIM, GREEN, RED

PACKAGES = "packages"
#: what the browser never shows
_HIDDEN = {"__pycache__", "node_modules", "System Volume Information"}


class Exists(Exception):
    """The workspace already holds a package of that name, with other code."""

    def __init__(self, dest: Path) -> None:
        super().__init__(str(dest))
        self.dest = dest


def packages_dir(ws) -> Path:
    return Path(ws.root) / PACKAGES


def find_named(ws, name: str) -> Optional[Path]:
    """The package named *name* anywhere in ``packages/`` (it may have been
    moved into a folder), else None."""
    root = packages_dir(ws)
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
        dest = find_named(ws, m.name) or packages_dir(ws) / m.name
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


def start_folder(ws) -> Path:
    """Where the browser opens: the last folder imported from, else
    Downloads, else the home folder."""
    last = prefs._read(ws).get("import_from")
    if isinstance(last, str) and last and Path(last).is_dir():
        return Path(last)
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.home()


def _is_zip_package(p: Path) -> bool:
    from .import_screen import is_zip_package
    return is_zip_package(p)


class FolderBrowser(Tree):
    """Folders (lazily), strategy packages (◆, one line) and strategy zips;
    ``..`` moves the root up a folder."""

    UP = "up"

    def __init__(self, **kw) -> None:
        super().__init__("", **kw)
        self.show_root = False
        self.guide_depth = 3
        self.folder: Optional[Path] = None

    def load(self, folder: Path) -> None:
        self.folder = folder
        self.clear()
        self.root.data = ("dir", folder)
        if folder.parent != folder:
            self.root.add_leaf(Text(".. " + (folder.parent.name or str(folder.parent)),
                                    style=DIM), data=(self.UP, folder.parent))
        self._fill(self.root, folder)
        self.root.expand()

    def _fill(self, node: TreeNode, folder: Path) -> None:
        try:
            entries = sorted(folder.iterdir(), key=lambda q: q.name.lower())
        except OSError as e:
            node.add_leaf(Text(f"✗ {e.strerror or e}", style=RED), data=None)
            return
        for q in entries:
            if q.name.startswith((".", "$")) or q.name in _HIDDEN:
                continue
            try:
                if q.is_dir():
                    if (q / ct.MANIFEST).is_file():
                        node.add_leaf(self._package_label(q), data=("pkg", q))
                    else:
                        node.add(Text(q.name), data=("dir", q), allow_expand=True)
                elif q.suffix.lower() == ".zip" and _is_zip_package(q):
                    node.add_leaf(Text.assemble(("◆ ", GREEN), (q.name, "bold"),
                                                ("  zip", DIM)), data=("pkg", q))
                elif presets.is_preset_file(q):
                    node.add_leaf(Text.assemble(("↳ ", GREEN), (q.stem, "bold"),
                                                ("  strategy", DIM)), data=("preset", q))
            except OSError:
                continue

    @staticmethod
    def _package_label(q: Path) -> Text:
        try:
            m = ct.load_manifest(q)
            return Text.assemble(("◆ ", GREEN), (m.label, "bold"), (f"  {q.name}", DIM))
        except Exception:                                    # noqa: BLE001
            return Text(f"✗ {q.name}  (strategy.json unreadable)", style=RED)

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        node = event.node
        if node.data and node.data[0] == "dir" and node is not self.root and not node.children:
            self._fill(node, node.data[1])


class ImportPackageScreen(ModalScreen[Optional[Path]]):
    """Dismissed with the package's folder in the workspace, or None."""

    DEFAULT_CSS = f"""
    ImportPackageScreen {{ align: center middle; background: #000000 60%; }}
    #ip-box {{ width: 100; max-width: 95%; height: 90%; border: round {GREEN};
               background: #1a1a1a; padding: 1 2; }}
    #ip-head {{ height: auto; }}
    #ip-tree {{ height: 1fr; margin: 1 0 0 0; background: #1a1a1a; }}
    #ip-row {{ height: 1; margin: 1 0 0 0; }}
    #ip-row Static {{ width: 8; color: {DIM}; }}
    #ip-path {{ width: 1fr; background: #262626; }}
    #ip-path:focus {{ background: #11463a; }}
    #ip-msg {{ height: auto; margin: 1 0 0 0; }}
    #ip-buttons {{ height: 1; margin: 1 0 0 0; }}
    #ip-buttons Button {{ background: #11463a; color: {GREEN}; text-style: bold;
                          min-width: 10; margin: 0 1 0 0; }}
    #ip-buttons Button:focus {{ background: #00a37c; color: #1a1a1a; }}
    #ip-buttons Button:disabled {{ background: #262626; color: #9a9a9a; text-style: none;
                                   text-opacity: 100%; opacity: 100%; }}
    """
    BINDINGS = [Binding("escape", "close", "close", show=False)]

    def __init__(self, ws) -> None:
        super().__init__()
        self.ws = ws
        self.picked: Optional[Path] = None
        self.confirm_replace: Optional[Path] = None   # the source a second press replaces

    def compose(self) -> ComposeResult:
        head = Text()
        head.append("Import a template, a bundle or a saved strategy", style=f"bold {GREEN}")
        head.append(f"\ncopied into {packages_dir(self.ws)} (a strategy: "
                    f"{presets.presets_dir(self.ws)})", style=DIM)
        with Vertical(id="ip-box"):
            yield Static(head, id="ip-head")
            yield FolderBrowser(id="ip-tree")
            with Horizontal(id="ip-row"):
                yield Static("Path")
                yield Input(placeholder="or type a template folder / .zip / strategy .json, "
                                        "then Enter",
                            id="ip-path", compact=True)
            yield Static(id="ip-msg")
            with Horizontal(id="ip-buttons"):
                yield Button("Import", id="ip-go", disabled=True, compact=True)
                yield Button("Cancel", id="ip-cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one(FolderBrowser).load(start_folder(self.ws))
        self.query_one(FolderBrowser).focus()

    def action_close(self) -> None:
        self.dismiss(None)

    def _pick(self, src: Optional[Path]) -> None:
        self.picked = src
        self.confirm_replace = None
        go = self.query_one("#ip-go", Button)
        go.label = "Import"
        go.disabled = src is None
        msg = self.query_one("#ip-msg", Static)
        if src is None:
            msg.update(Text("Pick a template (◆): a folder with a strategy.json, or its .zip; "
                            "or a saved strategy (↳).", style=DIM))
            return
        if src.suffix.lower() == presets.SUFFIX:
            self._pick_preset(src)
            return
        try:
            m, _digest, _root, tmp = ct.inspect_package(src)
            if tmp is not None:
                tmp.cleanup()
        except Exception as e:                               # noqa: BLE001
            go.disabled = True
            msg.update(Text(f"✗ {e}", style=RED))
            return
        t = Text()
        t.append(m.label, style="bold")
        if m.metadata.version:
            t.append(f"  v{m.metadata.version}", style=DIM)
        if m.description:
            t.append(f"\n{m.description}")
        if find_named(self.ws, m.name) is not None:
            t.append(f"\nthe workspace has {m.name} already", style=AMBER)
        try:
            n = len(presets.shipped(src)) if src.is_dir() else _zip_presets(src)
        except OSError:
            n = 0
        if n:
            t.append(f"\n+ {n} saved strateg{'ies' if n > 1 else 'y'} (a bundle)", style=GREEN)
        msg.update(t)

    def _pick_preset(self, src: Path) -> None:
        msg = self.query_one("#ip-msg", Static)
        try:
            p = presets.read_file(src)
        except presets.PresetError as e:
            self.query_one("#ip-go", Button).disabled = True
            msg.update(Text(f"✗ {e}", style=RED))
            return
        t = Text()
        t.append(f"Strategy {p.name}", style="bold")
        t.append(f" of {p.template}  ·  {p.market_text}", style=DIM)
        if p.notes:
            t.append(f"\n{p.notes}")
        if find_named(self.ws, p.template) is None:
            t.append(f"\nthis workspace has no {p.template} template: import it first",
                     style=AMBER)
            self.query_one("#ip-go", Button).disabled = True
        elif presets.find(self.ws, p.template, p.name) is not None:
            t.append(f"\n{p.template} has a saved strategy named {p.name} already", style=AMBER)
        msg.update(t)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        event.stop()
        data = event.node.data
        self._pick(data[1] if data and data[0] in ("pkg", "preset") else None)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        event.stop()
        data = event.node.data
        if not data:
            return
        if data[0] == FolderBrowser.UP:
            self.query_one(FolderBrowser).load(data[1])
        elif data[0] in ("pkg", "preset") and not self.query_one("#ip-go").disabled:
            self._import()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        raw = event.value.strip().strip('"')
        if not raw:
            return
        src = Path(raw)
        if src.name == ct.MANIFEST:
            src = src.parent
        if src.is_dir() and not (src / ct.MANIFEST).is_file():
            self.query_one(FolderBrowser).load(src)          # a folder: browse it
            self.query_one(FolderBrowser).focus()
            return
        if not src.exists():
            self.query_one("#ip-msg", Static).update(Text(f"✗ no such file or folder: {src}",
                                                          style=RED))
            return
        self._pick(src)
        if self.picked is not None and not self.query_one("#ip-go").disabled:
            self._import()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "ip-cancel":
            self.dismiss(None)
        elif event.button.id == "ip-go":
            self._import()

    def _import(self) -> None:
        src = self.picked
        if src is None:
            return
        msg = self.query_one("#ip-msg", Static)
        if src.suffix.lower() == presets.SUFFIX:
            try:
                p = import_preset(self.ws, src, replace=self.confirm_replace == src)
            except presets.PresetExists as e:
                self.confirm_replace = src
                self.query_one("#ip-go", Button).label = "Replace"
                msg.update(Text(f"{e}. Replace it? (Replace again; the ones on Main made from it "
                                f"keep their settings)", style=AMBER))
                return
            except presets.PresetError as e:
                msg.update(Text(f"✗ {e}", style=RED))
                return
            prefs._write(self.ws, import_from=str(src.parent))
            self.app.notify(f"{p.template} ▸ {p.name}", title="Strategy imported")
            self.dismiss(presets.preset_path(self.ws, p.template, p.name))
            return
        notes: list[str] = []
        try:
            dest, _m = add_to_workspace(self.ws, src, replace=self.confirm_replace == src,
                                        notes=notes)
        except Exists as e:
            self.confirm_replace = src
            self.query_one("#ip-go", Button).label = "Replace"
            msg.update(Text(f"{e.dest} holds other code with the same name. Replace it? "
                            f"(Replace again; a project running it keeps its installed "
                            f"copy until you import it)", style=AMBER))
            return
        except Exception as e:                               # noqa: BLE001
            msg.update(Text(f"✗ {e}", style=RED))
            return
        prefs._write(self.ws, import_from=str(src.parent))
        if notes:
            self.app.notify("\n".join(notes), title=f"{_m.name}: its saved strategies", timeout=10)
        self.dismiss(dest)


def _zip_presets(path: Path) -> int:
    """How many ``presets/*.json`` a package zip ships."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            return sum(1 for n in z.namelist()
                       if n.replace("\\", "/").strip("/").split("/")[-2:-1] == [ct.PRESETS_DIR]
                       and n.lower().endswith(presets.SUFFIX))
    except (OSError, zipfile.BadZipFile):
        return 0
