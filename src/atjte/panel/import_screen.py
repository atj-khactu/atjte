"""TEMPLATES, the panel's tab 2 (also Main's "+ Add new strategy" row) —
import a Single-Exchange strategy (:mod:`atjte.panel.importer`).

The templates are the WORKSPACE's: packages (a folder holding
``strategy.json`` + its code, or a ``.zip`` of one) in
``<workspace>/packages/``. The LEFT half lists them (:class:`StrategyTree`)
in two collapsible sections split by a rule: TEMPLATES (the packages, by
name; one a project runs is marked "N on Main"), then STRATEGIES (the
saved ones —
internally presets, :mod:`atjte.presets`: every saved set of settings, by
template then name, each naming its template and market). A highlighted preset shows its settings and
market, with Add strategy / Rename / Export / Delete; a template has
"Export with strategies" (a bundle zip). Exports go to ``<workspace>/exports/``.
**Import** (:mod:`.package_import`) copies a package from anywhere in.
The RIGHT half is the highlighted strategy: its description, metadata,
where it is active, and requirements (the market it was written for, the
settings to set), then the import — a project name and "I trust this
code"; **Import strategy** installs it and opens the new strategy in DRY
RUN, UNASSIGNED: its gateway and symbol are picked on its Settings tab.
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, Input, Static, Tree

from .. import custom_types as ct
from .. import presets
from . import data, importer, prefs
from .pickers import Picker
from .theme import AMBER, DIM, GREEN, RED

CSS = f"""
.ns-row {{ height: 1; margin: 1 0 0 0; }}
.ns-label {{ width: 16; color: {DIM}; }}
#ns-tools {{ height: 1; }}
#ns-repo {{ width: 1fr; color: {DIM}; }}
#ns-tools Button {{ margin: 0 0 0 1; }}
#ns-name {{ width: 40; }}
#ns-gw {{ width: 40; }}
#ns-found {{ margin: 1 0 0 0; color: {DIM}; height: auto; }}
#ns-body {{ height: 1fr; }}
#ns-left {{ width: 2fr; height: 1fr; }}
#ns-tree {{ height: 1fr; background: #1a1a1a; margin: 1 0 0 0; overflow-x: hidden; }}
#ns-right {{ width: 3fr; height: 1fr; }}
#ns-report {{ height: auto; }}
#ns-trust {{ margin: 1 0 0 0; }}
#ns-msg {{ margin: 0 0 0 2; width: 1fr; }}
#new-strategy Input {{ background: #262626; }}
#new-strategy Input:focus {{ background: #11463a; }}
#new-strategy Button {{ background: #11463a; color: {GREEN}; text-style: bold; min-width: 10; }}
#new-strategy Button:focus {{ background: #00a37c; color: #1a1a1a; }}
#new-strategy Button:disabled {{ background: #262626; color: #9a9a9a; text-style: none;
                                 text-opacity: 100%; opacity: 100%; }}
#ns-go {{ min-width: 19; }}
#ns-preset-row Button, #ns-tpl-row Button {{ margin: 0 1 0 0; }}
#tp-fav.-on {{ color: {AMBER}; text-style: bold; }}
#new-strategy Checkbox {{ background: #1a1a1a; }}
"""


def report_text(chk: importer.Check, active: Optional[list] = None) -> Text:
    """The right half: what the strategy does, where it is ACTIVE (its
    strategies on Main: ``(key, running, live)``), then what it needs — the
    market it was written for (the gateway and symbol are picked on Main),
    the settings to set."""
    m = chk.manifest
    t = Text()
    t.append(m.label + "\n", style=f"bold {GREEN}")
    meta = m.metadata
    line = [x for x in (f"v{meta.version}" if meta.version else "",
                        f"by {meta.author}" if meta.author else "",
                        f"created {meta.created}" if meta.created else "") if x]
    if line:
        t.append("  ·  ".join(line) + "\n", style=DIM)
    if meta.tags:
        t.append("  ".join(f"#{x}" for x in meta.tags) + "\n", style=AMBER)
    if m.description:
        t.append(m.description + "\n")
    if active:
        t.append("\nACTIVE ON MAIN\n", style=f"bold {DIM}")
        for key, running, live in active:
            t.append("● " if running else "○ ", style=GREEN if running else DIM)
            t.append(key.split("/")[0], style="bold")
            t.append("  running" if running else "  stopped", style=GREEN if running else DIM)
            t.append("  LIVE\n" if live else "  DRY\n", style=GREEN if live else AMBER)
    if chk.is_update:
        t.append("\nDifferent code from the installed type: every project running it gets "
                 "this code at its next start.\n", style=AMBER)
    if not chk.single:
        t.append("\nCross-Exchange: this panel imports Single-Exchange strategies only.\n",
                 style=AMBER)
        return t
    t.append("\nREQUIREMENTS\n", style=f"bold {DIM}")
    leg = m.legs.get("venue") or {}
    market, gateway = ct.supported_text(leg)
    t.append("Market   ", style=DIM).append(market)
    if chk.want:
        t.append(f"  (written on {chk.want})", style=DIM)
    t.append("\nGateway  ", style=DIM).append(gateway)
    t.append("\n         both picked on Main → Settings once added\n", style=DIM)
    req = [i for i in m.inputs if i.required]
    if req:
        t.append("You set  ", style=DIM)
        t.append(("\n" + " " * 9).join(i.label or i.name for i in req) + "\n")
    optional = len(m.exposed) - len([i for i in req if i in m.exposed])
    if optional > 0:
        t.append(f"         + {optional} more with defaults\n", style=DIM)
    for i, note in enumerate(meta.requirements):
        t.append("Also     " if i == 0 else "         ", style=DIM).append(note + "\n")
    return t


def preset_text(p: presets.Preset, m: Optional[ct.Manifest], code_hash: str = "") -> Text:
    """A preset's detail: its template, market, notes, then its settings
    (by the template's labels)."""
    t = Text()
    t.append(p.name + "\n", style=f"bold {GREEN}")
    t.append("Saved strategy of ", style=DIM).append(m.label if m else p.template)
    line = [x for x in (f"saved {p.created}" if p.created else "",
                        f"from {p.source}" if p.source else "") if x]
    if line:
        t.append("  ·  " + "  ·  ".join(line), style=DIM)
    t.append("\n")
    if p.notes:
        t.append(p.notes + "\n")
    note = presets.code_note(p, code_hash)
    if note:
        t.append(note + "\n", style=AMBER)
    if m is None:
        t.append("\nIts template is not in this workspace.\n", style=AMBER)
    t.append("\nMarket   ", style=DIM).append(p.market_text + "\n")
    t.append("\nSETTINGS\n", style=f"bold {DIM}")
    specs = presets.specs_of(m, data.ENGINE_SPECS) if m else {}
    if not p.inputs:
        t.append("none: every input at its default\n", style=DIM)
    width = max((len(specs[k].text_label) if k in specs else len(k)) for k in p.inputs) \
        if p.inputs else 0
    for k, v in p.inputs.items():
        label = specs[k].text_label if k in specs else k
        t.append(f"{label:<{width}}  ", style=DIM if k in specs else AMBER)
        t.append(f"{v!r}\n" if not isinstance(v, str) else f"{v}\n")
    return t


#: folders never read
SKIP = {"__pycache__", "node_modules", "logs", "report"}
#: how deep packages are looked for below packages/
MAX_DEPTH = 8
#: the workspace folder its strategy packages live in
PACKAGES = "packages"
#: the two sections, in order: on Main, then the rest
ACTIVE, ARCHIVE = "active", "archive"
SECTION_TITLES = {ACTIVE: "ACTIVE", ARCHIVE: "ARCHIVE"}
#: the tree's two sections: the code, then the saved settings
TEMPLATES, PRESETS = "templates", "presets"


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


def entries(ws, root: Path) -> list[Entry]:
    """Every strategy under *root* (``packages/``, any depth), sorted by
    label: ACTIVE ones are on Main (a project runs their type), the rest go
    to the ARCHIVE."""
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


class StrategyTree(Tree):
    """The workspace's templates and presets in two collapsible SECTIONS
    split by a rule: TEMPLATES (the code: one line each, "N on Main" when a
    project runs it), then PRESETS (the saved settings: one line each, its
    template and market beside it)."""

    def __init__(self, **kw) -> None:
        super().__init__("", **kw)
        self.show_root = False
        self.guide_depth = 3
        self.ws = None
        self.collapsed: set[str] = set()       # the sections the user closed

    def load(self, ws, root: Path) -> None:
        self.ws = ws
        self.clear()
        self.root.data = ("root", root)
        favs = set(prefs.favorites(ws))
        rows = favorites_first(entries(ws, root), favs)
        by_name = {e.package.name: e for e in rows if e.package is not None}
        saved = presets.list_presets(ws)
        for i, (sec, title, n) in enumerate(((TEMPLATES, "TEMPLATES", len(rows)),
                                             (PRESETS, "STRATEGIES", len(saved)))):
            if i:
                self.root.add_leaf(Text("─" * 300, style="#3a3a3a"), data=("sep", None))
            head = Text(title, style=f"bold {GREEN}")
            head.append(f"  {n}", style=DIM)
            node = self.root.add(head, data=("cat", sec), allow_expand=True)
            if sec == TEMPLATES:
                for e in rows:
                    node.add_leaf(self.entry_label(e, is_fav(e, favs)), data=("pkg", e.path))
                if not rows:
                    node.add_leaf(Text("none yet: Import one", style=DIM), data=None)
            else:
                for pr in saved:
                    e = by_name.get(pr.template)
                    line = Text("↳ ", style=GREEN if e else DIM)
                    line.append(pr.name, style="bold")
                    line.append(f"  {e.label if e else pr.template}", style=DIM if e else AMBER)
                    line.append(f" · {pr.market_text}", style=DIM)
                    node.add_leaf(line, data=("preset", pr.path, e.path if e else None))
                if not saved:
                    node.add_leaf(Text("none yet: right-click a strategy on Main → "
                                       "Save strategy", style=DIM), data=None)
            if sec not in self.collapsed:
                node.expand()
        self.root.expand()

    @staticmethod
    def entry_label(e: Entry, fav: bool = False) -> Text:
        if e.broken:
            return Text(f"✗ {e.label}  (strategy.json unreadable)", style=RED)
        if e.package is None:
            return Text(e.label + "  (zip)")
        single = e.package.base == importer.SINGLE
        t = Text("★ ", style=f"bold {AMBER}") if fav else Text("◆ ", style=GREEN if single else DIM)
        t.append(e.label, style="bold" if single else DIM)
        if not single:
            t.append("  Cross-Exchange", style=DIM)
        elif e.users:
            t.append(f"  {e.users} on Main", style=GREEN)
        elif e.state:
            t.append("  " + e.state.split(" · ")[0], style=DIM)
        if "other code" in e.state:
            t.append("  new code", style=AMBER)
        return t

    def on_tree_node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        if event.node.data and event.node.data[0] == "cat":
            self.collapsed.add(event.node.data[1])

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        if event.node.data and event.node.data[0] == "cat":
            self.collapsed.discard(event.node.data[1])

    def section_of(self, path: Path) -> Optional[str]:
        for cat in self.root.children:
            if cat.data and cat.data[0] == "cat":
                if any(c.data and c.data[1] == path for c in cat.children):
                    return cat.data[1]
        return None

    def presets(self) -> list[tuple[Path, Optional[Path]]]:
        """Every preset line, in order: (preset file, its template's path —
        None when the workspace does not have that template)."""
        out = []

        def walk(n) -> None:
            for c in n.children:
                if c.data and c.data[0] == "preset":
                    out.append((c.data[1], c.data[2]))
                walk(c)
        walk(self.root)
        return out

    def packages(self) -> list[tuple[Path, str]]:
        """Every strategy line, in order: (path, label text)."""
        out = []

        def walk(n) -> None:
            for c in n.children:
                if c.data and c.data[0] == "pkg":
                    out.append((c.data[1], c.label.plain))
                walk(c)
        walk(self.root)
        return out

    def select_path(self, path: Path) -> bool:
        def walk(n):
            for c in n.children:
                if c.data and c.data[1] == path:
                    return c
                hit = walk(c)
                if hit is not None:
                    return hit
            return None
        node = walk(self.root)
        if node is not None:
            self.move_cursor(node)
        return node is not None


class ImportPane(Vertical):
    """The Strategies tab (``id="new-strategy"`` in the app's
    ContentSwitcher). :meth:`open` lists the repository; the import itself
    is the app's (:meth:`StrategyPanelApp.import_strategy`)."""

    BINDINGS = [Binding("escape", "release", "back", show=False),
                Binding("f", "favorite", "favorite", show=False)]

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        #: the highlighted preset: (its template's package path, the preset)
        self._preset: Optional[tuple[Path, presets.Preset]] = None
        self._checked: Optional[tuple[Path, str]] = None    # (source, code hash)
        self._checking: Optional[Path] = None
        self._single = False

    @property
    def ws(self):
        return self.app.ws

    def compose(self) -> ComposeResult:
        with Horizontal(id="ns-body"):
            with Vertical(id="ns-left", classes="pane") as left:
                left.border_title = "Strategies"
                with Horizontal(id="ns-tools"):
                    yield Static(id="ns-repo")             # a spacer: buttons on the right
                    yield Button("Import", id="ns-add", compact=True)
                    yield Button("Reload", id="ns-reload", compact=True)
                yield Static(id="ns-found")
                yield StrategyTree(id="ns-tree")
            with VerticalScroll(id="ns-right", classes="pane") as right:
                right.border_title = "Detail"
                yield Static(id="ns-report")
                with Horizontal(classes="ns-row", id="ns-pick-name"):
                    yield Static("Project name", classes="ns-label")
                    yield Input(id="ns-name", compact=True)
                yield Checkbox("I trust this code", id="ns-trust", compact=True)
                with Horizontal(classes="ns-row", id="ns-go-row"):
                    yield Button("Import strategy", id="ns-go", disabled=True, compact=True)
                    yield Static(id="ns-msg")
                with Horizontal(classes="ns-row", id="ns-preset-row"):
                    yield Button("Add to Main", id="ps-add", compact=True)
                    yield Button("Rename", id="ps-rename", compact=True)
                    yield Button("Export", id="ps-export", compact=True)
                    yield Button("Delete", id="ps-delete", compact=True)
                with Horizontal(classes="ns-row", id="ns-tpl-row"):
                    yield Button("☆ Favorite", id="tp-fav", compact=True)
                    yield Button("Export with strategies", id="tp-export", compact=True)

    def on_mount(self) -> None:
        self._show_picks(False)

    # ── the workspace's strategies ───────────────────────────────────────────
    def open(self) -> None:
        """Called each time the screen is shown: the workspace read again."""
        self._list_packages()
        self.query_one("#ns-tree").focus()

    def action_release(self) -> None:
        """Esc: out of a text box or dropdown first (the number keys work
        again); from anywhere else, back to Main."""
        if isinstance(self.app.focused, (Input, Picker)):
            self.query_one("#ns-tree").focus()
        else:
            self.app.action_back()

    def _list_packages(self) -> None:
        root = packages_root(self.ws)
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        tree = self.query_one("#ns-tree", StrategyTree)
        tree.load(self.ws, root)
        found = Text(style=DIM)
        if not tree.packages():
            found.append("No template yet: Import one (a strategy folder or its .zip).")
        self.query_one("#ns-found", Static).update(found)
        self.query_one("#ns-found").display = bool(found.plain)
        self._clear_report()
        tree.call_after_refresh(self._show_cursor)

    def _show_cursor(self) -> None:
        """The detail of the line the cursor is on after a reload (one on
        the same line as before sends no highlight)."""
        node = self.query_one("#ns-tree", StrategyTree).cursor_node
        if node is not None and node.data:
            self._show_node(node)

    def _reload_at(self, path: Optional[Path]) -> None:
        """Read the tree again, the cursor back on *path* (once it has lines)."""
        self._list_packages()
        tree = self.query_one("#ns-tree", StrategyTree)
        tree.focus()
        if path is not None:
            tree.call_after_refresh(self._select, path)

    def _select(self, path: Path) -> None:
        """The cursor on *path* and its detail shown (a reload that leaves
        the cursor on the same line sends no highlight)."""
        tree = self.query_one("#ns-tree", StrategyTree)
        if tree.select_path(path) and tree.cursor_node is not None:
            self._show_node(tree.cursor_node)

    def open_at(self, path: Path) -> None:
        """Shown with *path* highlighted: its check and import form open."""
        self._reload_at(path)

    def add_package(self) -> None:
        """Import: a package from anywhere copied into the workspace's
        packages/ (:mod:`.package_import`), then highlighted here."""
        from .package_import import ImportPackageScreen

        def done(dest: Optional[Path]) -> None:
            self._reload_at(dest)
        self.app.push_screen(ImportPackageScreen(self.ws), done)

    def _clear_report(self) -> None:
        self._checking = None
        self._checked = None
        self._single = False
        self._preset = None
        self._show_picks(False)
        self.query_one("#ns-report", Static).update(
            Text("Highlight a template (◆) or a strategy (↳) on the left.", style=DIM))
        self.query_one("#ns-go-row").display = False
        self.query_one("#ns-preset-row").display = False
        self.query_one("#ns-tpl-row").display = False

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if event.control.id != "ns-tree":
            return
        event.stop()
        self._show_node(event.node)

    def _show_node(self, node) -> None:
        data = node.data
        if data and data[0] == "pkg":
            if data[1] != self._checking or self._preset is not None:
                self.check(data[1])
        elif data and data[0] == "preset":
            if self._preset is None or self._preset[1].path != data[1]:
                self.show_preset(data[1], data[2])
        elif self._checking is not None or self._preset is not None:
            self._clear_report()

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        if event.control.id != "ns-tree":
            return
        event.stop()                     # not the app's "open a strategy"

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "ns-name":
            self.query_one("#ns-trust", Checkbox).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        bid = event.button.id
        if bid == "ns-reload":
            self._list_packages()
        elif bid == "ns-add":
            self.add_package()
        elif bid == "ns-go":
            self._import()
        elif bid in ("ps-add", "ps-rename", "ps-delete", "ps-export") \
                and self._preset is not None:
            self.preset_command(bid[3:])
        elif bid == "tp-export" and self._checked is not None:
            self.export_bundle(self._checked[0])
        elif bid == "tp-fav":
            self.action_favorite()

    # ── favorites: starred templates come first (here and in New Strategy) ──
    def _fav_button(self) -> None:
        on = prefs.is_favorite(self.ws, getattr(self, "_checked_name", "") or "")
        b = self.query_one("#tp-fav", Button)
        b.label = "★ Favorite" if on else "☆ Favorite"
        b.set_class(on, "-on")

    def action_favorite(self) -> None:
        """Star / unstar the template shown (the button, or f on the tree)."""
        name = getattr(self, "_checked_name", None)
        if self._checked is None or not name or not Path(self._checked[0]).is_dir():
            return
        prefs.set_favorite(self.ws, name, not prefs.is_favorite(self.ws, name))
        self._fav_button()
        self._reload_at(self._checked[0])

    def export_bundle(self, pkg: Path) -> None:
        """The template with the workspace's presets of it, as one zip in
        ``<workspace>/exports/`` (Import reads it back: a bundle)."""
        try:
            dest, n = presets.bundle(self.ws, pkg, presets.exports_dir(self.ws))
        except Exception as e:                               # noqa: BLE001
            self.app.notify(str(e), title="Cannot export", severity="error")
            return
        self.app.notify(f"{dest}\n(the template + {n} strateg{'y' if n == 1 else 'ies'})",
                        title="Exported", timeout=12)

    # ── a preset ─────────────────────────────────────────────────────────────
    def show_preset(self, file: Path, pkg: Optional[Path]) -> None:
        """The preset's detail (its settings by the template's labels) and
        its buttons; the template's import form hidden."""
        self._checking = None
        self._checked = None
        self._show_picks(False)
        self.query_one("#ns-go-row").display = False
        self.query_one("#ns-tpl-row").display = False
        try:
            p = presets.load(file)
        except presets.PresetError as e:
            self._preset = None
            self.query_one("#ns-report", Static).update(Text(f"✗ {e}", style=RED))
            self.query_one("#ns-preset-row").display = False
            return
        try:
            m = ct.load_manifest(pkg)
            h = ct.code_hash(pkg)
        except Exception:                                    # noqa: BLE001
            m, h = None, ""
        self._preset = (pkg, p)
        self.query_one("#ns-report", Static).update(preset_text(p, m, h))
        self.query_one("#ns-preset-row").display = True
        self.query_one("#ps-add", Button).disabled = m is None

    def preset_command(self, what: str) -> None:
        from .edit_screen import ConfirmScreen, TextScreen
        pkg, p = self._preset
        if what == "add":
            self.app.add_preset(pkg, p)
        elif what == "export":
            try:
                dest = presets.export(p, presets.exports_dir(self.ws))
            except OSError as e:
                self.app.notify(str(e), title="Cannot export", severity="error")
                return
            self.app.notify(str(dest), title="Strategy exported", timeout=12)
        elif what == "rename":
            def check(name: str) -> Optional[str]:
                return None if name == p.name else presets.name_error(name)

            def renamed(name: Optional[str]) -> None:
                if not name or name == p.name:
                    return
                try:
                    q = presets.rename(self.ws, p.template, p.name, name)
                except presets.PresetError as e:
                    self.app.notify(str(e), severity="error")
                    return
                self._reload_at(q.path)
            self.app.push_screen(TextScreen(
                f"Rename {p.name}", "Its new name (the ones on Main made from it keep "
                "theirs).", p.name, "Rename", check), renamed)
        elif what == "delete":
            def removed(choice: Optional[str]) -> None:
                if choice != "delete":
                    return
                try:
                    presets.remove(self.ws, p.template, p.name)
                except presets.PresetError as e:
                    self.app.notify(str(e), severity="error")
                    return
                self.app.notify(f"Deleted the saved strategy {p.name}.")
                self._reload_at(pkg)
            self.app.push_screen(ConfirmScreen(
                f"Delete the saved strategy {p.name}?",
                f"It leaves the {p.template} template's list (its file moves to "
                f"presets/{presets.REMOVED}/). The ones on Main made from it keep their settings.",
                [("cancel", "Cancel", False), ("delete", "Delete", True)]), removed)

    # ── the check ────────────────────────────────────────────────────────────
    def check(self, src: Path) -> None:
        self._preset = None
        self.query_one("#ns-preset-row").display = False
        self.query_one("#ns-tpl-row").display = False
        self._checking = src
        self._single = False
        self._checked = None
        self._show_picks(False)
        self.query_one("#ns-report", Static).update(Text("checking…", style=DIM))
        self.query_one("#ns-go-row").display = True
        self._message(Text(""))
        self._run_check(src)

    @work(thread=True, exclusive=True, group="ns-check")
    def _run_check(self, src: Path) -> None:
        try:
            chk = importer.check(self.ws, src)
        except ct.ManifestError as e:
            self.app.call_from_thread(self._checked_error, f"✗ {e}")
            return
        except Exception as e:                               # noqa: BLE001
            self.app.call_from_thread(self._checked_error, f"✗ {type(e).__name__}: {e}")
            return
        self.app.call_from_thread(self._checked_ok, chk)

    def _checked_error(self, msg: str) -> None:
        self.query_one("#ns-report", Static).update(Text(msg, style=RED))
        self._ready()

    def _checked_ok(self, chk: importer.Check) -> None:
        if chk.src != self._checking and self._checking is not None:
            return                       # the cursor moved on meanwhile
        active = []
        for s in importer.active_strategies(self.ws, chk.manifest.name):
            st = data.status(s)
            active.append((s.key, st["running"], st["live"]))
        self.query_one("#ns-report", Static).update(report_text(chk, active))
        self._single = chk.single
        if not chk.single:
            self._ready()
            return
        self.query_one("#ns-name", Input).value = importer.unique_name(self.ws,
                                                                       chk.manifest.name)
        self.query_one("#ns-trust", Checkbox).value = False
        self._checked = (chk.src, chk.code_hash)
        self._checked_name = chk.manifest.name
        self._fav_button()
        self._show_picks(True)
        self.query_one("#ns-tpl-row").display = Path(chk.src).is_dir()
        self._ready()

    def _show_picks(self, on: bool) -> None:
        for wid in ("#ns-pick-name", "#ns-trust"):
            self.query_one(wid).display = on
        if not on:
            self.query_one("#ns-go", Button).disabled = True
            self._message(Text(""))

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        self._ready()

    def on_picker_changed(self, event: Picker.Changed) -> None:
        event.stop()
        self._ready()

    def _ready(self) -> None:
        """Import strategy enabled only when everything is there; else the
        line beside it says what is missing."""
        if self._checked is None:
            why = ("a Cross-Exchange strategy: this panel imports Single-Exchange ones"
                   if self._checking and not self._single else "pick a strategy above")
        elif not self.query_one("#ns-trust", Checkbox).value:
            why = "tick \"I trust this code\""
        else:
            why = ""
        self.query_one("#ns-go", Button).disabled = bool(why)
        self._message(Text(why, style=DIM))

    # ── the import (the app's: it reloads the strategy list) ─────────────────
    def _import(self) -> None:
        if not self._checked:
            return
        if not self.query_one("#ns-trust", Checkbox).value:
            self._message(Text("✗ confirm you trust the code first", style=RED))
            return
        src, digest = self._checked
        self.query_one("#ns-go", Button).disabled = True
        self._message(Text("importing…", style=DIM))
        self.app.import_strategy(src, digest, self.query_one("#ns-name", Input).value.strip())

    def import_failed(self, msg: str) -> None:
        self._message(Text(f"✗ {msg}", style=RED))
        self._ready()

    def _message(self, t: Text) -> None:
        self.query_one("#ns-msg", Static).update(t)
