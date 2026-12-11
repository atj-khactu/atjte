"""The Backtester's Textual app (``atjte backtester``; ``--web`` serves it in
the browser, :mod:`atjte.backtester.web`). The Strategy Panel's look: the
same top line of tabs, the same panes, colours and dialogs.

Tabs (number keys or a click): 1 Backtests, 2 Templates, 3 Data,
4 Settings, 5 About.

BACKTESTS: the navigator on the left (every backtest file, in folders:
:mod:`.notebook`), the open files as tabs over the page, the page's LAYOUT
(one block, two columns, one over two, two by two) of BLOCKS — each shows
one view of the shown run (equity, price + fills, results, trades, fills,
sweep, setup, notes), picked on its own top line —, and LAMBDA, the chat
(:mod:`.agent`), on the right: every file has its own conversation. A click
on a block selects it: Lambda is told which block the user means. Run…
sets a backtest up by hand (:mod:`.run_screen`); To Strategy Panel… saves
the shown run as a template + preset the Strategy Panel adds in DRY RUN
(:func:`.library.to_panel`).
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from rich.console import Group
from rich.markdown import Markdown
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, ContentSwitcher, DataTable, Input, Static, Tree

from .. import clock as _clock
from ..panel import apps, workspaces
from ..panel.app import CSS as PANEL_CSS
from ..panel.app import CREDIT
from ..panel.edit_screen import TextScreen, open_menu
from ..panel.pickers import CSS as PICKER_CSS
from ..panel.pickers import Picker, picker
from ..panel.theme import AMBER, DIM, GREEN, RED
from . import actions, agent, bars, charts, library, notebook, sim
from .run_screen import CSS as RUN_CSS
from .run_screen import RunScreen

APP_NAME = "Backtester"
ATJTE_URL = "https://github.com/atj-khactu/atjte"
SCREENS = ["Backtests", "Templates", "Data", "Settings", "About"]
WEB = "web_driver" in os.environ.get("TEXTUAL_DRIVER", "")
LAYOUT_ICONS = {"single": "▢", "columns": "◫", "top_two": "⬒", "grid": "⊞"}
VIEW_LABELS = {"equity": "Equity", "price": "Price", "results": "Results",
               "trades": "Trades", "fills": "Fills", "sweep": "Sweep", "setup": "Setup",
               "notes": "Notes", "code": "Code", "empty": "—"}
VIEW_SHORT = {"equity": "Eq", "price": "Px", "results": "Res", "trades": "Trd",
              "fills": "Fil", "sweep": "Swp", "setup": "Set", "notes": "Not", "code": "Cod"}
TABLE_ROWS = 300

CSS = f"""
#bt {{ height: 1fr; }}
#files {{ width: 24; }}
#file-tree {{ height: 1fr; }}
#work {{ width: 2fr; }}
#doc-tabs {{ height: 1; background: #232323; padding: 0 1; }}
#toolbar {{ height: 1; padding: 0 1 0 0; }}
#layouts {{ width: 1fr; padding: 0 1; }}
#blocks {{ height: 1fr; }}
#blocks Horizontal {{ height: 1fr; }}
.block {{ width: 1fr; height: 1fr; }}
.block.-selected {{ border: round {AMBER}; border-title-color: {AMBER}; }}
.blk-views {{ height: 1; color: #b3b3b3; }}
.blk-scroll {{ height: 1fr; }}
.blk-body {{ width: 1fr; }}
#chat {{ width: 1fr; min-width: 32; max-width: 60; }}
#chat-scroll {{ height: 1fr; }}
#chat-busy {{ height: 1; color: {AMBER}; }}
#chat-input {{ background: #262626; margin: 0 0 0 0; }}
#chat-input:focus {{ background: #11463a; }}
#welcome {{ padding: 1 2; }}
#tp-list, #data-list {{ width: 1fr; }}
#tp-detail, #data-form {{ width: 1fr; }}
#tp-text {{ height: auto; }}
#tp-scroll {{ height: 1fr; }}
.form-row {{ height: 1; margin: 1 0 0 0; }}
.form-label {{ width: 18; color: #b3b3b3; }}
.form-row Input {{ width: 1fr; background: #262626; }}
.form-row Input:focus {{ background: #11463a; }}
#data-msg, #set-msg {{ height: auto; margin: 1 0 0 0; }}
#set-pane {{ padding: 0 2; }}
#set-text {{ height: auto; margin: 1 0 0 0; }}
#about {{ padding: 1 3; }}
"""


ON = f"bold {GREEN} on #11463a"          # the selected label, as the panel draws it
OFF = "#b3b3b3"


class SpanLine(Static):
    """A line of clickable labels drawn as plain text, like the Strategy
    Panel's tabs: no link underline; a click is mapped to the label under it
    by its column. ``redraw`` is called again when the line's width changes
    (labels fall back to shorter forms when they do not fit)."""

    def __init__(self, *args, redraw=None, **kw) -> None:
        super().__init__(*args, **kw)
        self._spans: list = []
        self._redraw = redraw

    @property
    def room(self) -> int:
        return self.content_size.width or 10 ** 6

    def show(self, parts) -> None:
        """``parts``: ``(text, style, on_click or None)``."""
        t = Text(no_wrap=True, overflow="ellipsis")
        spans = []
        for text, style, fn in parts:
            start = t.cell_len
            t.append(text, style=style)
            if fn is not None:
                spans.append((start, t.cell_len, fn))
        self._spans = spans
        self.update(t)

    def on_click(self, event) -> None:
        off = event.get_content_offset(self)
        if off is None:
            return
        for start, end, fn in self._spans:
            if start <= off.x < end:
                event.stop()
                fn()
                return

    def on_resize(self) -> None:
        if self._redraw is not None:
            self._redraw()


def fitting(room: int, *choices):
    """The first list of parts whose text fits ``room`` cells, else the last."""
    for parts in choices:
        if sum(len(p[0]) for p in parts) <= room:
            return parts
    return choices[-1]


def about_text() -> Text:
    t = Text()
    t.append(APP_NAME, style=f"bold {GREEN}").append("  ·  part of atjte  ·  MIT\n", style=DIM)
    t.append("by ").append(CREDIT, style=f"bold {GREEN}").append("\n\n")
    t.append("Backtest the Strategy Panel's templates — the same Single-Exchange code the "
             "panel runs — on bars, with Lambda, an AI assistant, at your side.\n\n")
    t.append("BOTH WAYS\n", style=f"bold {DIM}")
    for head, body in (
            ("From the panel", "every template imported on the Strategy Panel (its "
                               "Templates tab) is listed here and can be backtested"),
            ("To the panel", "To Strategy Panel… copies a backtested template into the "
                             "workspace's packages and saves the run's settings as a preset; "
                             "the panel's New Strategy adds it in DRY RUN"),
            ("Nothing live", "the backtester never starts a bot, never sends an order and "
                             "reads venues only through a gateway, read-only")):
        t.append(" • ", style=GREEN).append(head, style="bold").append(f" — {body}\n")
    t.append("\nHOW REAL IS A BACKTEST\n", style=f"bold {DIM}")
    t.append(sim.ASSUMPTIONS + "\n")
    t.append("\nLAMBDA\n", style=f"bold {DIM}")
    t.append("Claude, on your own Anthropic key (Settings). It works through a fixed set of "
             "actions — run a backtest, change the layout, write notes — never writes or "
             "runs code, never sees a key, and every result it quotes comes from a run.\n")
    t.append("\nOpen source: ").append(ATJTE_URL, style=Style(
        color=GREEN, underline=True, link=ATJTE_URL))
    t.append("\n\nResearch, not investment advice. Trading carries a risk of loss.\n",
             style=DIM)
    return t


# ── what a block shows ───────────────────────────────────────────────────────
def _num(v, nd=2) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    return f"{v:,}" if isinstance(v, int) else str(v)


def _signed(v, nd=2) -> Text:
    if v is None:
        return Text("—", style=DIM)
    return Text(f"{v:+,.{nd}f}".replace("-", "−"), style=GREEN if v >= 0 else RED)


def _ts(v) -> str:
    from datetime import datetime, timezone
    try:
        return datetime.fromtimestamp(float(v), timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "—"


def results_view(run: dict):
    m = run.get("metrics") or {}
    tpl = run.get("template") or {}
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0))
    t.add_column(style=DIM, no_wrap=True)
    t.add_column(justify="right", no_wrap=True)
    rows = [("Net", _signed(m.get("net"))), ("Gross", _signed(m.get("gross"))),
            ("Fees", _num(m.get("fees"))), ("Return %", _signed(m.get("return_pct")))
            if "return_pct" in m else None,
            ("Round trips", _num(m.get("round_trips"))), ("Fills", _num(m.get("fills"))),
            ("Win rate", "—" if m.get("win_rate") is None else f"{m['win_rate'] * 100:.1f} %"),
            ("Avg trade", _signed(m.get("avg_trade"), 4)),
            ("Profit factor", _num(m.get("profit_factor"))),
            ("Max drawdown", _num(m.get("max_drawdown"))),
            ("Sharpe", _num(m.get("sharpe"))),
            ("Max |pos.|", _num(m.get("max_abs_position"), 6)),
            ("Final pos.", _num(m.get("final_position"), 6)),
            ("In market", f"{(m.get('time_in_market') or 0) * 100:.1f} %"),
            ("Turnover", _num(m.get("turnover"), 0)),
            ("Market chg.", "—" if m.get("market_change_pct") is None
             else f"{m['market_change_pct']:+.2f} %"),
            ("Days", _num(m.get("days"), 1)),
            ("PO refused", _num(m.get("post_only_refused"))),
            ("Days halted", _num(m.get("days_halted"))),
            ("Errors", _num(m.get("strategy_errors")))]
    for r in rows:
        if r is not None:
            t.add_row(r[0], r[1] if isinstance(r[1], Text) else Text(str(r[1])))
    head = Text()
    head.append(f"{tpl.get('label') or tpl.get('name')}\n", style=f"bold {GREEN}")
    head.append(f"{run.get('symbol')} {run.get('timeframe')}\n", style="#b3b3b3")
    head.append(f"run {run.get('id')}\n{(run.get('t') or '')[:16]}\n", style=DIM)
    tail = Text()
    res = run.get("result") or {}
    for e in res.get("errors") or []:
        tail.append(f"\n⚠ {e}", style=RED)
    for n in run.get("notes") or []:
        tail.append(f"\nnote: {n}", style=AMBER)
    return Group(head, t, tail)


def trades_view(run: dict):
    rows = list(reversed((run.get("result") or {}).get("trades") or []))[:TABLE_ROWS]
    t = Table(box=None, header_style=DIM, pad_edge=False, padding=(0, 1, 0, 0))
    for c, j in (("OPEN", "left"), ("CLOSE", "left"), ("SIDE", "left"), ("UNITS", "right"),
                 ("ENTRY", "right"), ("EXIT", "right"), ("NET", "right")):
        t.add_column(c, justify=j, no_wrap=True)
    for r in rows:
        t.add_row(_ts(r[0]), _ts(r[1]), r[2], f"{r[3]:g}", charts.fmt(r[4]),
                  charts.fmt(r[5]), _signed(r[8], 4))
    if not rows:
        return Text("no round trips", style=DIM)
    return Group(Text(f"{len((run.get('result') or {}).get('trades') or [])} round trips, "
                      f"newest first", style=DIM), t)


def fills_view(run: dict):
    rows = list(reversed((run.get("result") or {}).get("fills") or []))[:TABLE_ROWS]
    t = Table(box=None, header_style=DIM, pad_edge=False, padding=(0, 1, 0, 0))
    for c, j in (("TIME", "left"), ("SIDE", "left"), ("UNITS", "right"), ("PRICE", "right"),
                 ("FEE", "right"), ("KEY", "left"), ("LIQ.", "left"), ("POSITION", "right")):
        t.add_column(c, justify=j, no_wrap=True)
    for r in rows:
        t.add_row(_ts(r[0]), Text(r[1], style=GREEN if r[1] == "buy" else RED), f"{r[2]:g}",
                  charts.fmt(r[3]), f"{r[4]:.4f}", str(r[5]), str(r[7]), f"{r[8]:g}")
    return t if rows else Text("no fills", style=DIM)


def sweep_view(run: dict):
    rows = run.get("sweep") or []
    if not rows:
        return Text("this run is not a sweep: give Run… a sweep (NAME=1,2,3), or ask Lambda",
                    style=DIM)
    names = list((rows[0].get("inputs") or {}).keys())
    t = Table(box=None, header_style=DIM, pad_edge=False, padding=(0, 1, 0, 0))
    t.add_column("#", justify="right")
    for n in names:
        t.add_column(n, justify="right")
    for c in ("NET", "TRIPS", "WIN %", "MAX DD", "SHARPE"):
        t.add_column(c, justify="right")
    picked = run.get("picked") or {}
    for i, r in enumerate(rows, 1):
        m = r.get("metrics") or {}
        style = f"bold {GREEN}" if r.get("inputs") == picked else ""
        t.add_row(str(i), *[Text(str(r["inputs"].get(n)), style=style) for n in names],
                  _signed(m.get("net")), _num(m.get("round_trips")),
                  "—" if m.get("win_rate") is None else f"{m['win_rate'] * 100:.0f}",
                  _num(m.get("max_drawdown")), _num(m.get("sharpe")))
    return Group(Text(f"{len(rows)} runs · best net first", style=DIM), t)


def setup_view(doc: dict, run: Optional[dict]):
    t = Text()
    if run:
        tpl = run.get("template") or {}
        t.append("TEMPLATE  ", style=DIM).append(f"{tpl.get('name')} {tpl.get('version') or ''}"
                                                f"  ({run.get('source') or ''})\n")
        t.append("BARS      ", style=DIM).append(f"{run.get('bars_id')}\n")
        t.append("\nINPUTS\n", style=f"bold {DIM}")
        for k, v in (run.get("inputs") or {}).items():
            t.append(f"  {k}", style=GREEN).append(f" = {v!r}\n")
        t.append("\nSIMULATOR\n", style=f"bold {DIM}")
        for k, v in (run.get("sim") or {}).items():
            if v not in (None, False):
                t.append(f"  {k}", style=GREEN).append(f" = {v!r}\n")
        state = (run.get("result") or {}).get("state")
        if state:
            t.append("\nSTATE AT THE END (state())\n", style=f"bold {DIM}")
            for k, v in state.items():
                t.append(f"  {k} = {v!r}\n")
        t.append("\n" + (run.get("assumptions") or ""), style=DIM)
    else:
        t.append("no run yet: Run… (or ask Lambda) to backtest a template", style=DIM)
    return t


def code_view(ws, doc: dict, run: Optional[dict]):
    """The code of the template Lambda last wrote in this file, else the
    shown run's template — to read before trusting it."""
    from rich.syntax import Syntax
    name = doc.get("code_template") or ((run or {}).get("template") or {}).get("name")
    t = library.find(ws, name) if name else None
    if t is None or t.manifest is None:
        return Text("no template yet: run a backtest, or ask Lambda to write one", style=DIM)
    try:
        code = (Path(t.path) / t.manifest.entry).read_text(encoding="utf-8")
    except OSError as e:
        return Text(f"{t.name}: {e}", style=RED)
    meta = t.manifest.metadata
    head = Text()
    head.append(f"{t.label}", style=f"bold {GREEN}").append(f"  {t.name} · {t.source}", style=DIM)
    if meta.author:
        head.append(f" · by {meta.author}", style=AMBER if "Lambda" in meta.author else DIM)
    return Group(head, Text(str(Path(t.path) / t.manifest.entry), style=DIM), Text(""),
                 Syntax(code, "python", theme="monokai", background_color="#1a1a1a",
                        line_numbers=True, word_wrap=False))


class Block(Vertical):
    """One block of the page: its view line, and the view."""

    def __init__(self, i: int) -> None:
        super().__init__(classes="pane block", id=f"blk-{i}")
        self.i = i

    def compose(self) -> ComposeResult:
        yield SpanLine(classes="blk-views", id=f"blk-views-{self.i}",
                       redraw=lambda: self.app.draw_block(self.i))
        with ScrollableContainer(classes="blk-scroll", id=f"blk-scroll-{self.i}"):
            yield Static(classes="blk-body", id=f"blk-body-{self.i}")

    def on_click(self) -> None:
        self.app.select_block(self.i)

    def on_resize(self) -> None:
        self.app.draw_block(self.i)


class FileTree(Tree):
    """The backtests list: a right click on a backtest or a folder opens its
    menu (Rename…, Delete…: "are you sure" asked in that same menu, as on the
    Strategy Panel); F2 / Delete do the same from the keyboard."""
    BINDINGS = [Binding("f2", "item_menu('rename')", "rename", show=False),
                Binding("delete", "item_menu('remove')", "delete", show=False)]

    def action_item_menu(self, what: str) -> None:
        node = self.cursor_node
        if node is not None and node.data:
            y = self.region.y + self.cursor_line - round(self.scroll_y)
            self.app.file_command(node, what, (self.region.x + 4, y + 1))

    async def _on_click(self, event) -> None:
        if event.button == 3:
            event.stop()
            event.prevent_default()
            line = (event.style.meta or {}).get("line")
            if isinstance(line, int) and line >= 0:
                node = self.get_node_at_line(line)
                if node is not None and node.data:
                    self.cursor_line = line
                    self.app.file_menu(node, (event.screen_x, event.screen_y))
            return
        await super()._on_click(event)


class OpenDoc:
    def __init__(self, path: Path, doc: dict) -> None:
        self.path = path
        self.doc = doc
        self.busy = threading.Lock()


class BacktesterApp(App):
    TITLE = APP_NAME
    CSS = PANEL_CSS + PICKER_CSS + RUN_CSS + CSS
    BINDINGS = [Binding(str(i + 1), f"screen({i})", name, show=False)
                for i, name in enumerate(SCREENS)] + [
        Binding("ctrl+n", "new_file", "new backtest", show=False),
        Binding("ctrl+r", "run", "run", show=False),
        Binding("ctrl+l", "focus_chat", "chat", show=False),
        Binding("ctrl+w", "close_tab(-1)", "close tab", show=False),
    ]

    def __init__(self, ws=None) -> None:
        super().__init__()
        self.ws = ws if ws is not None else workspaces.resolve()
        agent.load_keys(self.ws)
        self.tz = _clock.zone(self.ws)
        self.screen_i = 0
        self.docs: list[OpenDoc] = []
        self.active = -1
        self.selected_block: Optional[int] = None
        self._layout_built: Optional[str] = None
        self._rebuild_lock = None
        self._busy_run = threading.Lock()
        self._tpl_rows: list = []
        self._bar_rows: list = []

    # ── layout ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield SpanLine(id="nav", redraw=self.render_nav)
            yield Static(CREDIT, id="credit")
        yield Static(id="strip")
        yield Static(id="error")
        with ContentSwitcher(initial="bt", id="main"):
            with Horizontal(id="bt"):
                with Vertical(id="files", classes="pane") as f:
                    f.border_title = "Backtests"
                    with Horizontal(classes="ctl"):
                        yield Static(classes="ctl-spacer")
                        yield Button("New", id="f-new", compact=True)
                        yield Button("Folder", id="f-folder", compact=True)
                    yield FileTree("backtests", id="file-tree")
                with Vertical(id="work"):
                    yield SpanLine(id="doc-tabs", redraw=self.render_tabs)
                    with Horizontal(id="toolbar", classes="ctl"):
                        yield SpanLine(id="layouts", redraw=self.render_layouts)
                        yield Button("Run…", id="b-run", compact=True)
                        yield Button("To Strategy Panel…", id="b-export", compact=True)
                    yield Vertical(id="blocks")
                with Vertical(id="chat", classes="pane") as c:
                    c.border_title = "λ Lambda"
                    yield VerticalScroll(Static(id="chat-log"), id="chat-scroll")
                    yield Static(id="chat-busy")
                    yield Input(placeholder="Ask Lambda…  (Enter)", id="chat-input",
                                compact=True)
            with Horizontal(id="templates"):
                with Vertical(id="tp-list", classes="pane") as tl:
                    tl.border_title = "Templates"
                    with Horizontal(classes="ctl"):
                        yield Static(classes="ctl-spacer")
                        yield Button("Backtest", id="tp-run", compact=True)
                        yield Button("To packages", id="tp-copy", compact=True)
                    yield Tree("", id="t-tpl")
                with Vertical(id="tp-detail", classes="pane") as td:
                    td.border_title = "Detail"
                    yield VerticalScroll(Static(id="tp-text"), id="tp-scroll")
            with Horizontal(id="data"):
                with Vertical(id="data-list", classes="pane") as dl:
                    dl.border_title = "Bar sets"
                    yield DataTable(id="t-bars", cursor_type="row")
                with VerticalScroll(id="data-form", classes="pane") as df:
                    df.border_title = "Get bars"
                    yield Static(Text("THROUGH A GATEWAY (read-only)", style=f"bold {GREEN}"))
                    with Horizontal(classes="form-row"):
                        yield Static("Gateway", classes="form-label")
                        yield picker([], None, id="d-gw")
                    with Horizontal(classes="form-row"):
                        yield Static("Symbol", classes="form-label")
                        yield Input(placeholder="as the gateway names it, e.g. BTC/USDC:USDC",
                                    id="d-symbol", compact=True)
                    with Horizontal(classes="form-row"):
                        yield Static("Timeframe", classes="form-label")
                        yield picker([(t, t) for t in bars.TIMEFRAMES], "1h", id="d-tf")
                    with Horizontal(classes="form-row"):
                        yield Static("Days", classes="form-label")
                        yield Input("90", id="d-days", compact=True)
                    with Horizontal(classes="ctl form-row"):
                        yield Static(classes="ctl-spacer")
                        yield Button("Fetch", id="d-fetch", compact=True)
                    yield Static(Text("\nFROM A CSV FILE", style=f"bold {GREEN}"))
                    with Horizontal(classes="form-row"):
                        yield Static("File", classes="form-label")
                        yield Input(placeholder="path to a .csv: time, open, high, low, "
                                                "close[, volume]", id="d-csv", compact=True)
                    with Horizontal(classes="form-row"):
                        yield Static("Symbol", classes="form-label")
                        yield Input(placeholder="its name (optional)", id="d-csv-symbol",
                                    compact=True)
                    with Horizontal(classes="ctl form-row"):
                        yield Static(classes="ctl-spacer")
                        yield Button("Import", id="d-import", compact=True)
                    yield Static(id="data-msg")
            with VerticalScroll(id="settings-screen", classes="pane") as se:
                se.border_title = "Settings"
                with Vertical(id="set-pane"):
                    yield Static(id="set-text")
                    with Horizontal(classes="form-row"):
                        yield Static("API key", classes="form-label")
                        yield Input(placeholder="paste a key — Save writes it to env/.env "
                                                "as ANTHROPIC_API_KEY", password=True,
                                    id="s-key", compact=True)
                    with Horizontal(classes="form-row"):
                        yield Static("Model", classes="form-label")
                        yield Input(agent.Settings().model, id="s-model", compact=True)
                    with Horizontal(classes="form-row"):
                        yield Static("Effort", classes="form-label")
                        yield picker([(e, e) for e in agent.EFFORTS], agent.Settings().effort,
                                     id="s-effort")
                    with Horizontal(classes="ctl form-row"):
                        yield Static(classes="ctl-spacer")
                        yield Button("Save", id="s-save", compact=True)
                    yield Static(id="set-msg")
            with VerticalScroll(id="about-screen", classes="pane") as ab:
                ab.border_title = "About"
                yield Static(about_text(), id="about")

    def on_mount(self) -> None:
        for table in self.query(DataTable):
            table.cursor_foreground_priority = "renderable"
        tpl_tree = self.query_one("#t-tpl", Tree)
        tpl_tree.show_root, tpl_tree.guide_depth = False, 3
        self.query_one("#t-bars", DataTable).add_columns("ID", "SYMBOL", "TF", "BARS", "FROM",
                                                         "TO", "SOURCE")
        self.query_one("#file-tree", Tree).show_root = False
        self.render_nav()
        self.reload_files()
        _folders, files = notebook.listing(self.ws)
        if files:
            newest = max(files, key=lambda e: e.mtime)
            self.open_file(newest.path)
        else:
            self.render_page()
        self.render_settings()
        self.set_interval(1.0, self.render_nav)

    # ── the top lines ────────────────────────────────────────────────────────
    def render_nav(self) -> None:
        try:
            nav = self.query_one("#nav", SpanLine)
        except NoMatches:
            return

        def tabs(compact: bool):
            out = []
            for i, name in enumerate(SCREENS):
                on = i == self.screen_i
                label = f" {i + 1} {name} " if (on or not compact) else f"{i + 1} {name}"
                sep = " " if compact and i < len(SCREENS) - 1 else ""
                out.append((label, ON if on else OFF, lambda i=i: self.action_screen(i)))
                if sep:
                    out.append((sep, "", None))
            return out
        # the dropdown: Strategy Panel | Backtester (atjte.panel.apps)
        head = [(apps.title("backtester"), f"bold {GREEN}",
                 (lambda: apps.open_switcher(self, "backtester")) if apps.has_switcher()
                 else None), ("  ", "", None)]
        parts = fitting(nav.room, head + tabs(False), head + tabs(True))
        # the workspace's timezone, as the panel shows it (atjte.clock)
        clock = ("   " + _clock.now(self.tz).strftime("%H:%M:%S") + " " + _clock.label(self.tz),
                 DIM, None)
        if sum(len(p[0]) for p in parts) + len(clock[0]) <= nav.room:
            parts = parts + [clock]
        nav.show(parts)
        self.render_strip()

    def render_strip(self) -> None:
        t = Text()
        t.append("workspace ", style=DIM).append(self.ws.root.name, style="bold")
        files = getattr(self, "_strip_cache", [])
        t.append("   │   backtests ", style=DIM).append(str(len(files)))
        src = agent.key_source(self.ws)
        t.append("   │   Lambda ", style=DIM)
        t.append(f"key {src}" if src else "no API key (Settings)",
                 style=GREEN if src else AMBER)
        try:
            self.query_one("#strip", Static).update(t)
        except NoMatches:
            pass

    def action_screen(self, i: int) -> None:
        if not 0 <= i < len(SCREENS):
            return
        self.screen_i = i
        ids = ["bt", "templates", "data", "settings-screen", "about-screen"]
        self.query_one("#main", ContentSwitcher).current = ids[i]
        if SCREENS[i] == "Templates":
            self.load_templates()
        elif SCREENS[i] == "Data":
            self.load_data()
        elif SCREENS[i] == "Settings":
            self.render_settings()
        self.render_nav()

    def error(self, text: str) -> None:
        w = self.query_one("#error", Static)
        w.update(Text(text, style=RED) if text else "")
        w.display = bool(text)

    # ── files ────────────────────────────────────────────────────────────────
    def reload_files(self) -> None:
        tree = self.query_one("#file-tree", Tree)
        tree.clear()
        folders, files = notebook.listing(self.ws)
        self._strip_cache = files
        nodes = {"": tree.root}

        def node_of(folder: str):
            if folder in nodes:
                return nodes[folder]
            parent, _, name = folder.rpartition("/")
            n = node_of(parent).add(Text(name, style="#b3b3b3"), data=("folder", folder),
                                    expand=True)
            nodes[folder] = n
            return n
        for f in folders:
            node_of(f)
        for e in sorted(files, key=lambda e: e.rel.lower()):
            folder = e.rel.rpartition("/")[0]
            open_ = any(d.path.resolve() == e.path.resolve() for d in self.docs)
            node_of(folder).add_leaf(Text(e.title, style=GREEN if open_ else ""),
                                     data=("file", str(e.path)))
        tree.root.expand()

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        data = event.node.data
        if event.control.id == "file-tree" and data and data[0] == "file":
            self.open_file(Path(data[1]))

    def open_file(self, path: Path) -> None:
        for i, d in enumerate(self.docs):
            if d.path.resolve() == Path(path).resolve():
                self.switch_tab(i)
                return
        try:
            doc = notebook.load(path)
        except (OSError, ValueError) as e:
            self.error(f"{path.name}: {e}")
            return
        self.docs.append(OpenDoc(Path(path), doc))
        self.switch_tab(len(self.docs) - 1)
        self.reload_files()

    def switch_tab(self, i: int) -> None:
        if not 0 <= i < len(self.docs):
            return
        self.active = i
        self.selected_block = None
        self.render_page()

    def action_tab(self, i: int) -> None:
        self.switch_tab(i)

    def action_close_tab(self, i: int) -> None:
        if i < 0:
            i = self.active
        if not 0 <= i < len(self.docs):
            return
        self.docs.pop(i)
        self.active = min(self.active, len(self.docs) - 1) if self.docs else -1
        self.render_page()
        self.reload_files()

    def action_new_file(self, folder: str = "") -> None:
        if not folder:
            node = self.query_one("#file-tree", Tree).cursor_node
            if node is not None and node.data:
                if node.data[0] == "folder":
                    folder = node.data[1]
                else:
                    rel = Path(node.data[1]).parent.relative_to(notebook.root(self.ws))
                    folder = "" if str(rel) == "." else rel.as_posix()
        p = notebook.create(self.ws, "Backtest", folder)
        self.reload_files()
        self.open_file(p)

    @property
    def cur(self) -> Optional[OpenDoc]:
        return self.docs[self.active] if 0 <= self.active < len(self.docs) else None

    # ── the page ─────────────────────────────────────────────────────────────
    def render_page(self) -> None:
        self.render_tabs()
        self.render_layouts()
        self.call_later(self.rebuild_blocks)      # only redraws when the layout is the same
        self.render_chat()

    def render_tabs(self) -> None:
        parts = []
        for i, d in enumerate(self.docs):
            parts.append((f" {d.doc.get('title') or d.path.stem} ",
                          ON if i == self.active else OFF, lambda i=i: self.switch_tab(i)))
            parts.append(("× ", "#6f6f6f", lambda i=i: self.action_close_tab(i)))
            parts.append(("│", "#3a3a3a", None))
        parts.append((" + ", f"bold {GREEN}", self.action_new_file))
        if not self.docs:
            parts.append(("  a new backtest (Ctrl+N), or pick one on the left", DIM, None))
        self.query_one("#doc-tabs", SpanLine).show(parts)

    def render_layouts(self) -> None:
        d = self.cur
        line = self.query_one("#layouts", SpanLine)
        short = {"single": "One", "columns": "Two", "top_two": "1 + 2", "grid": "2 × 2"}

        def chips(labels: Optional[dict], head: str):
            out = [(head, DIM, None)] if head else []
            for name in notebook.LAYOUTS:
                on = d is not None and d.doc["layout"] == name
                text = f" {LAYOUT_ICONS[name]} {labels[name]} " if labels else \
                    f" {LAYOUT_ICONS[name]} "
                out.append((text, ON if on else OFF, lambda n=name: self.action_layout(n)))
            return out
        line.show(fitting(line.room, chips(notebook.LAYOUT_LABELS, "Layout "),
                          chips(short, "Layout "), chips(short, ""), chips(None, "")))

    async def rebuild_blocks(self, _layout: Optional[str] = None) -> None:
        """The blocks for the shown file's layout (serialized: the latest wins)."""
        import asyncio
        if self._rebuild_lock is None:
            self._rebuild_lock = asyncio.Lock()
        async with self._rebuild_lock:
            d = self.cur
            layout = d.doc["layout"] if d else None
            if layout == self._layout_built and self.query(Block if layout else "#welcome"):
                self.draw_blocks()
                return
            box = self.query_one("#blocks", Vertical)
            await box.remove_children()
            self._layout_built = layout
            if layout is None:
                await box.mount(Static(Text.assemble(
                    ("Backtester\n\n", f"bold {GREEN}"),
                    ("Ctrl+N (or + above) starts a backtest file. Then Run… — or ask Lambda on "
                     "the right: \"backtest the grid ladder on BTC 1h for 90 days\".\n\n", ""),
                    ("Bars come from the Data tab (a gateway, read-only, or a CSV). Templates "
                     "are the Strategy Panel's, plus the built-in ones (Templates tab).", DIM)),
                    id="welcome"))
                return
            b = [Block(i) for i in range(notebook.LAYOUTS[layout])]
            tree = {"single": lambda: [b[0]],
                    "columns": lambda: [Horizontal(b[0], b[1])],
                    "top_two": lambda: [b[0], Horizontal(b[1], b[2])],
                    "grid": lambda: [Horizontal(b[0], b[1]), Horizontal(b[2], b[3])]}[layout]()
            await box.mount(*tree)
        self.call_after_refresh(self.draw_blocks)

    def action_layout(self, layout: str) -> None:
        d = self.cur
        if d is None:
            return
        notebook.set_layout(d.doc, layout)
        notebook.save(d.path, d.doc)
        self.selected_block = None
        self.render_page()

    def action_block_view(self, i: int, view: str) -> None:
        d = self.cur
        if d is None or not 0 <= i < len(d.doc["blocks"]):
            return
        d.doc["blocks"][i]["view"] = view
        notebook.save(d.path, d.doc)
        self.draw_block(i)

    def select_block(self, i: int) -> None:
        self.selected_block = None if self.selected_block == i else i
        for b in self.query(Block):
            b.set_class(b.i == self.selected_block, "-selected")

    def draw_blocks(self) -> None:
        for b in self.query(Block):
            self.draw_block(b.i)

    def draw_block(self, i: int) -> None:
        d = self.cur
        try:
            blk = self.query_one(f"#blk-{i}", Block)
            views = self.query_one(f"#blk-views-{i}", SpanLine)
            body = self.query_one(f"#blk-body-{i}", Static)
            scroll = self.query_one(f"#blk-scroll-{i}", ScrollableContainer)
        except NoMatches:
            return
        if d is None or i >= len(d.doc["blocks"]):
            return
        view = d.doc["blocks"][i].get("view") or "empty"
        blk.border_title = f"{i + 1} · {VIEW_LABELS.get(view, view)}"
        blk.set_class(i == self.selected_block, "-selected")
        def chips(compact: bool, short: bool = False):
            out = []
            for v, label in VIEW_LABELS.items():
                if v == "empty":
                    continue
                on = v == view
                if short and not on:
                    label = VIEW_SHORT[v]
                text = f" {label} " if (on or not compact) else f"{label} "
                out.append((text, ON if on else "#9e9e9e",
                            lambda v=v: self.action_block_view(i, v)))
            return out
        short = chips(True, True)
        first = [c for c in short if c[1] == ON] + [c for c in short if c[1] != ON]
        views.show(fitting(views.room, chips(False), chips(True), short, first))
        w = max(20, scroll.content_size.width or blk.size.width - 4)
        h = max(6, scroll.content_size.height or blk.size.height - 3)
        try:
            r = self.view_renderable(d.doc, view, w, h)
            if view in ("results", "trades", "fills", "sweep", "code"):
                # a table keeps its natural width; a narrow block scrolls sideways
                from rich.measure import Measurement
                natural = Measurement.get(self.console, self.console.options.update_width(400),
                                          r).maximum
                body.styles.width = max(natural, w)
            else:
                body.styles.width = "1fr"
            body.update(r)
        except Exception as e:                               # noqa: BLE001
            body.update(Text(f"could not draw: {type(e).__name__}: {e}", style=RED))

    def view_renderable(self, doc: dict, view: str, w: int, h: int):
        run = notebook.current_run(doc)
        if view == "notes":
            return Markdown(doc.get("notes") or "_no notes yet — write here through Lambda "
                                                 "(\"note what we found\")_")
        if view == "setup":
            return setup_view(doc, run)
        if view == "code":
            return code_view(self.ws, doc, run)
        if view == "empty":
            return Text("pick a view on the line above", style=DIM)
        if run is None:
            return Text("no run yet: Run… (Ctrl+R) or ask Lambda", style=DIM)
        res = run.get("result") or {}
        curve = res.get("curve") or []
        if view == "equity":
            ts = [p[0] for p in curve]
            eq_h = max(4, int(h * 0.68))
            top = charts.line(ts, [p[1] for p in curve], w, eq_h, zero=True,
                              title="equity (quote ccy)")
            bottom = charts.line(ts, [p[2] for p in curve], w, max(4, h - eq_h - 1),
                                 color="#fbbf24", zero=True, title="position (base units)")
            return Group(top, Text(""), bottom)
        if view == "price":
            marks = [(f[0], f[3], f[1]) for f in res.get("fills") or []][-400:]
            return charts.line([p[0] for p in curve], [p[3] for p in curve], w, h,
                               color="#b3b3b3", markers=marks,
                               title=f"{run.get('symbol')} close · ▲ buys ▼ sells")
        if view == "results":
            return results_view(run)
        if view == "trades":
            return trades_view(run)
        if view == "fills":
            return fills_view(run)
        if view == "sweep":
            return sweep_view(run)
        return Text("")

    # ── running a backtest ───────────────────────────────────────────────────
    def action_run(self) -> None:
        d = self.cur
        if d is None:
            self.action_new_file()
            d = self.cur
        self.push_screen(RunScreen(self.ws, d.doc.get("setup") or {},
                                   library.templates(self.ws), bars.bar_sets(self.ws)),
                         self._run_job)

    def _run_job(self, job: Optional[dict]) -> None:
        d = self.cur
        if not job or d is None:
            return
        if not self._busy_run.acquire(blocking=False):
            self.error("a backtest is running already")
            return
        self.query_one("#chat-busy", Static).update(Text("backtesting…", style=AMBER))

        def work():
            try:
                ctx = self.context_for(d)
                actions.backtest(ctx, job["template"], job["inputs"], job["bars"], job["sim"],
                                 job.get("sweep"), job.get("since"), job.get("until"))
                self.call_from_thread(self.error, "")
            except actions.ActionError as e:
                self.call_from_thread(self.error, f"backtest: {e}")
            except Exception:                                # noqa: BLE001
                self.call_from_thread(self.error, traceback.format_exc()[-600:])
            finally:
                self._busy_run.release()
                self.call_from_thread(self.render_busy)
        self.run_worker(work, thread=True, group="run")

    def context_for(self, d: OpenDoc) -> actions.Context:
        def changed():
            self.call_from_thread(self.after_change, d)

        def progress(text: str):
            self.say(d, "step", text)
        return actions.Context(self.ws, d.doc, d.path, changed=changed, progress=progress)

    def after_change(self, d: OpenDoc) -> None:
        if d is self.cur:
            self.render_page()
        self.reload_files()

    def action_export(self) -> None:
        d = self.cur
        run = notebook.current_run(d.doc) if d else None
        if run is None:
            self.error("no run to send: run a backtest first")
            return
        tpl = (run.get("template") or {}).get("name") or "strategy"
        sym = "".join(c for c in (run.get("symbol") or "").split("/")[0].lower() if c.isalnum())
        default = f"{tpl}_{sym}"[:40].strip("_")
        text = ("The run's template goes into the workspace's packages (when not there) and its "
                "settings into a preset of it. On the Strategy Panel: New Strategy → "
                f"{tpl} → the preset adds it in DRY RUN.\n\nPreset name:")
        from .. import presets

        def check(name: str):
            return presets.name_error(name.strip())

        def done(name: Optional[str]) -> None:
            if not name:
                return
            try:
                out = actions.export_run(self.context_for(d), name.strip())
            except Exception as e:                           # noqa: BLE001
                self.error(f"to the Strategy Panel: {e}")
                return
            self.error("")
            self.say(d, "step", f"saved preset {out['preset']} of {out['template']}"
                                + (" (template copied to packages)" if out["copied"] else ""))
        self.push_screen(TextScreen("To the Strategy Panel", text, default, "Save", check),
                         done)

    # ── Lambda ───────────────────────────────────────────────────────────────
    def say(self, d: OpenDoc, role: str, text: str) -> None:
        """A chat line (from any thread)."""
        d.doc.setdefault("chat", []).append({"role": role, "text": text,
                                             "t": time.strftime("%H:%M")})
        if threading.current_thread() is threading.main_thread():
            self.render_chat()
        else:
            self.call_from_thread(self.render_chat)

    def render_chat(self) -> None:
        d = self.cur
        log = self.query_one("#chat-log", Static)
        if d is None:
            log.update(Text("Lambda works in a backtest file: open or start one.", style=DIM))
            return
        parts = []
        lines = d.doc.get("chat") or []
        if not lines:
            parts.append(Text("Ask for a backtest in plain words — \"run the Bollinger "
                              "reversion on the BTC bars, 2 st. dev., then sweep the window\" — "
                              "or for what a result means.", style=DIM))
        for line in lines[-120:]:
            role, text = line.get("role"), line.get("text") or ""
            if role == "user":
                parts.append(Text.assemble(("\nyou  ", f"bold {AMBER}"), (text, "")))
            elif role == "assistant":
                parts.append(Text("\nλ", style=f"bold {GREEN}"))
                parts.append(Markdown(text))
            else:
                parts.append(Text(f"  · {text}", style=DIM))
        log.update(Group(*parts))
        self.call_after_refresh(self.query_one("#chat-scroll", VerticalScroll).scroll_end,
                                animate=False)
        self.render_busy()

    def render_busy(self) -> None:
        d = self.cur
        busy = d is not None and d.busy.locked()
        text = "Lambda is working…" if busy else ("backtesting…" if self._busy_run.locked()
                                                   else "")
        self.query_one("#chat-busy", Static).update(Text(text, style=AMBER))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "chat-input":
            self.send_chat(event.value)
        elif event.input.id in ("d-symbol", "d-days"):
            self.fetch_bars()
        elif event.input.id in ("d-csv", "d-csv-symbol"):
            self.import_csv()
        elif event.input.id in ("s-key", "s-model"):
            self.save_settings()

    def send_chat(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        d = self.cur
        if d is None:
            p = notebook.create(self.ws, "Backtest")
            self.reload_files()
            self.open_file(p)
            d = self.cur
        if not d.busy.acquire(blocking=False):
            self.error("Lambda is still working on this file")
            return
        self.query_one("#chat-input", Input).value = ""
        self.say(d, "user", text)
        block = None if self.selected_block is None else self.selected_block + 1
        self.render_busy()

        def work():
            try:
                ctx = self.context_for(d)
                reply = agent.run_turn(ctx, text, say=lambda r, t: self.say(d, r, t),
                                       block=block)
                self.say(d, "assistant", reply)
            except Exception as e:                           # noqa: BLE001
                self.say(d, "assistant", f"Something went wrong: {type(e).__name__}: {e}")
            finally:
                try:
                    notebook.save(d.path, d.doc)
                except OSError:
                    pass
                d.busy.release()
                self.call_from_thread(self.render_busy)
        self.run_worker(work, thread=True, group="lambda")

    def action_focus_chat(self) -> None:
        self.action_screen(0)
        self.query_one("#chat-input", Input).focus()

    # ── templates ────────────────────────────────────────────────────────────
    def load_templates(self) -> None:
        """The panel's Templates look: sections (the workspace's, the built-in
        ones) split by a rule, one ◆ line per template."""
        tree = self.query_one("#t-tpl", Tree)
        keep = self._tpl().name if self._tpl() else None
        tree.clear()
        self._tpl_rows = library.templates(self.ws)
        sections = (("WORKSPACE", [t for t in self._tpl_rows if t.source != "builtin"]),
                    ("BUILT-IN", [t for t in self._tpl_rows if t.source == "builtin"]))
        line_at = None
        for i, (title, rows) in enumerate(sections):
            if i:
                tree.root.add_leaf(Text("─" * 300, style="#3a3a3a"), data=None)
            head = Text(title, style=f"bold {GREEN}").append(f"  {len(rows)}", style=DIM)
            node = tree.root.add(head, data=None, allow_expand=True)
            for t in rows:
                leaf = node.add_leaf(self.template_label(t), data=t.name)
                if t.name == keep:
                    line_at = leaf
            if not rows:
                node.add_leaf(Text("none yet: import one on the Strategy Panel's Templates "
                                   "tab", style=DIM), data=None)
            node.expand()
        tree.root.expand()
        if line_at is not None:
            self.call_after_refresh(tree.move_cursor, line_at)
        self.show_template()

    @staticmethod
    def template_label(t: library.Template) -> Text:
        if t.error:
            return Text(f"✗ {t.name}  (strategy.json unreadable)", style=RED)
        line = Text("◆ ", style=GREEN if t.runnable else DIM)
        line.append(t.label, style="bold" if t.runnable else DIM)
        if not t.runnable:
            line.append("  Cross-Exchange", style=DIM)
        elif t.source == "installed":
            line.append("  installed", style=DIM)
        return line

    def _tpl(self) -> Optional[library.Template]:
        try:
            node = self.query_one("#t-tpl", Tree).cursor_node
        except NoMatches:
            return None
        name = node.data if node is not None else None
        return next((t for t in self._tpl_rows if t.name == name), None) if name else None

    def show_template(self) -> None:
        t = self._tpl()
        out = Text()
        if t is None:
            self.query_one("#tp-text", Static).update(Text(
                "Highlight a template (◆) on the left.", style=DIM))
            return
        out.append(t.label, style=f"bold {GREEN}").append(f"   {t.name} · {t.source}\n",
                                                          style=DIM)
        out.append(str(t.path) + "\n", style=DIM)
        if not t.runnable:
            out.append(f"\n{t.why_not}\n", style=AMBER)
        if t.manifest:
            out.append("\n" + (t.manifest.description or "") + "\n")
            out.append("\nINPUTS\n", style=f"bold {DIM}")
            for i in t.inputs():
                out.append(f"  {i['name']}", style=GREEN)
                out.append(f"  {i['type']}", style=DIM)
                if "default" in i:
                    out.append(f"  = {i['default']!r}")
                if i.get("required"):
                    out.append("  required", style=AMBER)
                out.append(f"\n    {i['label']}\n", style=DIM)
        self.query_one("#tp-text", Static).update(out)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if event.control.id == "t-tpl":
            self.show_template()

    # ── data ─────────────────────────────────────────────────────────────────
    def load_data(self) -> None:
        tbl = self.query_one("#t-bars", DataTable)
        tbl.clear()
        self._bar_rows = bars.bar_sets(self.ws)
        for s in self._bar_rows:
            sm = s.summary()
            tbl.add_row(s.id, s.symbol, s.timeframe, f"{s.rows:,}", sm["from"] or "—",
                        sm["to"] or "—", s.source, key=s.id)
        try:
            gws = bars.venue_gateways(self.ws)
        except Exception:                                    # noqa: BLE001
            gws = []
        opts = [(f"{g['gateway']}  ({g['exchange']}{', running' if g['running'] else ''})",
                 g["gateway"]) for g in gws]
        gw = self.query_one("#d-gw", Picker)
        gw.set_options(opts, gw.value if any(v == gw.value for _l, v in opts)
                       else (opts[0][1] if opts else None))

    def _data_msg(self, text: str, style: str = "") -> None:
        self.query_one("#data-msg", Static).update(Text(text, style=style))

    def fetch_bars(self) -> None:
        gw = self.query_one("#d-gw", Picker).value
        sym = self.query_one("#d-symbol", Input).value.strip()
        tf = self.query_one("#d-tf", Picker).value or "1h"
        try:
            days = int(self.query_one("#d-days", Input).value or 90)
        except ValueError:
            self._data_msg("days: a whole number", RED)
            return
        if not gw or not sym:
            self._data_msg("pick a gateway and type a symbol", RED)
            return
        self._data_msg(f"fetching {sym} {tf}, {days} days, through {gw}…", AMBER)

        def work():
            ok, out = bars.fetch_in_process(self.ws, gw, sym, tf, days)
            self.call_from_thread(self._data_msg, ("done: " if ok else "failed: ") + out,
                                  GREEN if ok else RED)
            if ok:
                self.call_from_thread(self.load_data)
        self.run_worker(work, thread=True, group="fetch")

    def import_csv(self) -> None:
        path = self.query_one("#d-csv", Input).value.strip().strip('"')
        sym = self.query_one("#d-csv-symbol", Input).value.strip()
        if not path:
            self._data_msg("the CSV file's path", RED)
            return
        try:
            s = bars.import_csv(self.ws, Path(path), symbol=sym)
        except Exception as e:                               # noqa: BLE001
            self._data_msg(f"import: {e}", RED)
            return
        self._data_msg(f"imported {s.rows:,} bars as {s.id}", GREEN)
        self.load_data()

    # ── settings ─────────────────────────────────────────────────────────────
    def render_settings(self) -> None:
        t = Text()
        t.append("LAMBDA — CLAUDE\n", style=f"bold {GREEN}")
        src = agent.key_source(self.ws)
        if src:
            t.append("A key is set: ", style=DIM).append(src, style=GREEN)
            t.append(" (from the environment or the workspace's env/.env; never shown).\n",
                     style=DIM)
        else:
            t.append("No ANTHROPIC_API_KEY. Paste one below (it is written to the workspace's "
                     "env/.env by name and never shown again), or sign in with `ant auth "
                     "login` in a terminal.\n", style=AMBER)
        t.append("Model and effort apply to the next message. Refused requests fall back "
                 "to another model by themselves (server-side fallback).", style=DIM)
        self.query_one("#set-text", Static).update(t)

    def save_settings(self) -> None:
        from ..panel.gateway_ctl import set_env
        key = self.query_one("#s-key", Input).value.strip()
        model = self.query_one("#s-model", Input).value.strip() or agent.DEFAULT_MODEL
        effort = self.query_one("#s-effort", Picker).value or agent.DEFAULT_EFFORT
        values = {"ATJTE_LAMBDA_MODEL": model, "ATJTE_LAMBDA_EFFORT": effort}
        if key:
            values["ANTHROPIC_API_KEY"] = key
        try:
            set_env(Path(self.ws.env_file), values)
        except OSError as e:
            self.query_one("#set-msg", Static).update(Text(f"could not save: {e}", style=RED))
            return
        os.environ.update(values)
        self.query_one("#s-key", Input).value = ""
        self.query_one("#set-msg", Static).update(Text(
            "saved" + (" — the key is set" if key else ""), style=GREEN))
        self.render_settings()

    # ── buttons ──────────────────────────────────────────────────────────────
    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "f-new":
            self.action_new_file()
        elif bid == "f-folder":
            def made(name: Optional[str]) -> None:
                if name and name.strip():
                    notebook.make_folder(self.ws, name)
                    self.reload_files()
            self.push_screen(TextScreen("New folder", "Its name (a/b for a folder in a "
                                        "folder):", "", "Create"), made)
        elif bid == "b-run":
            self.action_run()
        elif bid == "b-export":
            self.action_export()
        elif bid == "tp-run":
            t = self._tpl()
            if t is None or not t.runnable:
                self.error(f"{t.name if t else 'that'}: {t.why_not if t else 'pick a template'}")
                return
            self.action_screen(0)
            if self.cur is None:
                self.action_new_file()
            self.cur.doc["setup"] = {**(self.cur.doc.get("setup") or {}), "template": t.name}
            self.action_run()
        elif bid == "tp-copy":
            self.copy_template()
        elif bid == "d-fetch":
            self.fetch_bars()
        elif bid == "d-import":
            self.import_csv()
        elif bid == "s-save":
            self.save_settings()

    def copy_template(self) -> None:
        t = self._tpl()
        if t is None:
            return
        if t.source == "package":
            self.error(f"{t.name} is in the workspace's packages already")
            return
        from ..panel import package_import
        try:
            dest, _m = package_import.add_to_workspace(self.ws, t.path)
        except Exception as e:                               # noqa: BLE001
            self.error(f"copy {t.name}: {e}")
            return
        self.error("")
        self.load_templates()
        self.query_one("#tp-text", Static).update(Text(
            f"{t.name} copied to {dest}: the Strategy Panel's Templates tab lists it.",
            style=GREEN))

    # ── a backtest's (or folder's) menu: rename, delete ─────────────────────
    def file_menu(self, node, at: tuple[int, int]) -> None:
        """Right click on a backtest or a folder in the list: its menu at the
        pointer (the panel's strategy menu)."""
        def picked(what: Optional[str]) -> None:
            if what:
                self.file_command(node, what, at)
        open_menu(self.screen, [("rename", "Rename…"), ("remove", "Delete…")], at, picked)

    def _docs_under(self, kind: str, target: str) -> list:
        """The open files the item holds (the file itself, or a folder's)."""
        if kind == "file":
            return [d for d in self.docs if d.path.resolve() == Path(target).resolve()]
        folder = notebook.folder_path(self.ws, target)
        return [d for d in self.docs if folder in d.path.resolve().parents]

    def file_command(self, node, what: str, at: tuple[int, int] = (4, 4)) -> None:
        """A menu pick (or F2 / Delete) on a backtest or folder *node*."""
        if node is None or not node.data or node.data[0] not in ("file", "folder"):
            return
        kind, target = node.data
        try:
            held = self._docs_under(kind, target)
        except ValueError as e:
            self.error(str(e))
            return
        if any(d.busy.locked() for d in held) or (self._busy_run.locked() and self.cur in held):
            self.notify("Lambda or a backtest is still working on it: wait for it to finish.",
                        severity="warning")
            return
        name = Path(target).stem if kind == "file" else Path(target).name
        if what == "rename":
            def check(new: str) -> Optional[str]:
                new = new.strip()
                if not new:
                    return "a name"
                if notebook.safe_name(new) != new:
                    return "letters, digits, spaces, - and _ only"
                return None

            def renamed(new: Optional[str]) -> None:
                if not new or new.strip() == name:
                    return
                try:
                    if kind == "file":
                        dest = notebook.rename(self.ws, Path(target), new.strip())
                        for d in held:
                            d.path, d.doc["title"] = dest, dest.stem
                    else:
                        old = notebook.folder_path(self.ws, target)
                        dest = notebook.rename_folder(self.ws, target, new.strip())
                        for d in held:
                            d.path = dest / d.path.resolve().relative_to(old)
                except (OSError, ValueError) as e:
                    self.notify(str(e), title="Cannot rename", severity="error")
                    return
                self.notify(f"Renamed {name} to {dest.stem if kind == 'file' else dest.name}.")
                self.reload_files()
                self.render_page()
            what_ = "backtest" if kind == "file" else "folder"
            self.push_screen(TextScreen(
                f"Rename {name}", f"The {what_}'s new name"
                + (" (its runs, notes and chat stay with it)." if kind == "file"
                   else " (its backtests move with it)."), name, "Rename", check), renamed)
        elif what == "remove":
            def removed(choice: Optional[str]) -> None:
                if choice != "remove":
                    return
                try:
                    dest = (notebook.remove(self.ws, Path(target)) if kind == "file"
                            else notebook.remove_folder(self.ws, target))
                except (OSError, ValueError) as e:
                    self.notify(str(e), title="Cannot delete", severity="error")
                    return
                shown = self.cur
                self.docs = [d for d in self.docs if d not in held]
                self.active = (self.docs.index(shown) if shown in self.docs
                               else min(self.active, len(self.docs) - 1))
                self.notify(f"Deleted {name}: moved to {dest.parent.name}/{dest.name}.")
                self.reload_files()
                self.render_page()
            sub = ("moved to backtests/_removed/, nothing erased" if kind == "file" else
                   "it and every backtest in it: moved to backtests/_removed/")
            open_menu(self.screen, [
                (None, Text(f"Delete {name}?", style=f"bold {AMBER}")),
                (None, Text(sub, style=DIM)),
                ("remove", Text("Yes, delete", style=f"bold {RED}")),
                ("cancel", "Cancel")], at, removed, highlight="cancel")

def main(ws=None) -> None:
    if not WEB:
        apps.run("backtester", ws)    # the terminal: the dropdown swaps the app in place
        return
    ws = ws if ws is not None else workspaces.resolve()
    workspaces.activate(ws)
    if WEB:
        from atjte.panel.webfix import patch_lone_escape
        patch_lone_escape()   # Esc in a browser tab (webfix)
    BacktesterApp(ws).run()
    if WEB:
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    main()
