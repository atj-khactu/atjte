"""The Simulator's app (Textual, the Strategy Panel's look and layout).

Main, as on the panel: the workspace's strategies grouped by gateway on
the left (with the highlighted one's replay figures under them), the
REPLAY on the right: pick the bars (timeframe, days), Replay runs the
strategy's own template code with its settings over them
(:mod:`.replay`), then the run PLAYS: the price with its fills, the
equity, the position and the last fills advance bar by bar (Space play /
pause, ← → a step, Home / End, + − the speed). Nothing here trades or
writes a strategy's files.
"""
from __future__ import annotations

import ast
import os
import sys
import threading
from typing import Optional

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import ContentSwitcher, DataTable, Static

from atjte import custom_types as ct

from .. import clock as _clock
from ..backtester import charts
from ..backtester.app import OFF, ON, SpanLine, _signed, _ts, fitting, results_view
from ..backtester.run_screen import parse_value
from ..panel import apps, data, workspaces
from ..panel.app import CREDIT
from ..panel.app import CSS as PANEL_CSS
from ..panel.edit_screen import TextScreen
from ..panel.theme import AMBER, DIM, GREEN, RED
from . import replay

APP_NAME = "Simulator"
SCREENS = ["Replay", "About"]
WEB = "web_driver" in os.environ.get("TEXTUAL_DRIVER", "")
GW_ROW = "gw:"
SPEEDS = (1, 4, 16, 64)
#: playback ticks per second (each tick moves ``speed`` bars)
TICK_S = 0.1
FILL_ROWS = 8

CSS = PANEL_CSS + """
#sim { height: 1fr; }
#sim-left { width: 2fr; }
#sim-strat { height: 3fr; }
#sim-figs { height: 2fr; }
#sim-right { width: 3fr; height: 1fr; }
#sim-ctl, #sim-play, #sim-now { height: 1; }
#sim-body { height: 1fr; }
#about { padding: 1 3; }
"""


def about_text() -> Text:
    t = Text()
    t.append("Simulator\n\n", style=f"bold {GREEN}")
    t.append("Replays a strategy on Main over its market's history: the strategy's own "
             "template code, with the settings it has on the Strategy Panel, bar by bar. "
             "The run plays like a recording: the price and its fills, the position and the "
             "equity advance as it goes.\n\n", style="#ededed")
    t.append("Bars come through the strategy's gateway on a READ-ONLY lease (Fetch), or "
             "from the panel's chart cache. A strategy that reads its own candles gets them "
             "from the replay's bars, only those closed at the replay's clock. A replay "
             "never trades and never changes the strategy: Values… sets a value for the "
             "replay only.\n\n", style=DIM)
    t.append("Fills are simulated: a resting order fills whole at its price when the next "
             "bar trades through it; an MT5 symbol fires at market. Fees and the half "
             "spread are the Backtester's defaults.\n\n", style=DIM)
    t.append("Keys: Enter replay · Space play / pause · ← → a step · Home / End · "
             "+ − speed · f fetch bars", style=DIM)
    return t


class StrategyTable(DataTable):
    """The strategies: ↑ ↓ pick one, the playback keys drive the replay
    (a row table has no use for ← → Home End)."""
    BINDINGS = [Binding("left", "app.step(-1)", "back", show=False),
                Binding("right", "app.step(1)", "forward", show=False),
                Binding("home", "app.seek(0)", "start", show=False),
                Binding("end", "app.seek(-1)", "end", show=False),
                Binding("space", "app.play", "play / pause", show=False)]


class SimulatorApp(App):
    TITLE = APP_NAME
    CSS = CSS
    BINDINGS = [Binding(str(i + 1), f"screen({i})", name, show=False)
                for i, name in enumerate(SCREENS)] + [
        Binding("enter", "replay", "replay", show=False),
        Binding("space", "play", "play / pause", show=False),
        Binding("left", "step(-1)", "back", show=False),
        Binding("right", "step(1)", "forward", show=False),
        Binding("home", "seek(0)", "start", show=False),
        Binding("end", "seek(-1)", "end", show=False),
        Binding("plus,equals_sign", "speed(1)", "faster", show=False),
        Binding("minus", "speed(-1)", "slower", show=False),
        Binding("f", "fetch", "fetch bars", show=False),
        Binding("r", "refresh", "refresh", show=False),
    ]

    def __init__(self, ws=None) -> None:
        super().__init__()
        self.ws = ws if ws is not None else workspaces.resolve()
        self.tz = _clock.zone(self.ws)
        self.screen_i = 0
        self.strats: dict[str, data.Strategy] = {}
        self.groups: dict[str, str] = {}
        self._keys: list[str] = []
        self.key: Optional[str] = None
        self.timeframe: dict[str, str] = {}
        self.days: dict[str, int] = {}
        #: per strategy: this replay's own values (never written back)
        self.overrides: dict[str, dict] = {}
        self.result: Optional[dict] = None
        self.tl: Optional[replay.Timeline] = None
        self.playing = False
        self.speed_i = 1
        self.busy = ""
        self._lock = threading.Lock()
        self._timer = None

    # ── layout ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield SpanLine(id="nav", redraw=self.render_nav)
            yield Static(CREDIT, id="credit")
        yield Static(id="strip")
        yield Static(id="error")
        with ContentSwitcher(initial="sim", id="main"):
            with Horizontal(id="sim"):
                with Vertical(id="sim-left"):
                    with Vertical(id="sim-strat", classes="pane") as p:
                        p.border_title = "Strategies"
                        yield StrategyTable(id="t-strat", cursor_type="row")
                    with VerticalScroll(id="sim-figs", classes="pane") as p:
                        p.border_title = "Results"
                        yield Static(id="figs")
                with Vertical(id="sim-right", classes="pane") as p:
                    p.border_title = "Replay"
                    yield SpanLine(id="sim-ctl", redraw=self.render_controls)
                    yield SpanLine(id="sim-play", redraw=self.render_controls)
                    yield Static(id="sim-now")
                    with VerticalScroll(id="sim-body"):
                        yield Static(id="sim-chart")
            with VerticalScroll(id="about-box"):
                yield Static(about_text(), id="about")

    def on_mount(self) -> None:
        t = self.query_one("#t-strat", DataTable)
        t.add_columns("STRATEGY", "SYMBOL", "LAST REPLAY")
        self.action_refresh()
        self.set_interval(1.0, self.render_nav)
        t.focus()

    # ── the nav line and the strip ────────────────────────────────────────────
    def render_nav(self) -> None:
        try:
            nav = self.query_one("#nav", SpanLine)
        except NoMatches:
            return
        head = [(apps.title("simulator"), f"bold {GREEN}",
                 (lambda: apps.open_switcher(self, "simulator")) if apps.has_switcher()
                 else None), ("  ", "", None)]
        tabs = []
        for i, name in enumerate(SCREENS):
            tabs += [(f" {i + 1} {name} ", ON if i == self.screen_i else OFF,
                      (lambda i=i: self.action_screen(i))), (" ", "", None)]
        clock = [("  " + _clock.now(self.tz).strftime("%H:%M:%S") + " "
                  + _clock.label(self.tz), DIM, None)]
        nav.show(fitting(nav.room, head + tabs + clock, head + tabs))

    def render_strip(self) -> None:
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append("workspace ", style=DIM)
        t.append(self.ws.root.name, style="bold")
        t.append(f"   strategies {len(self.strats)}", style=DIM)
        if self.busy:
            t.append(f"   {self.busy}", style=f"bold {AMBER}")
        self.query_one("#strip", Static).update(t)

    def error(self, msg: str) -> None:
        e = self.query_one("#error", Static)
        e.update(Text(msg, style=RED))
        e.display = bool(msg)

    def action_screen(self, i: int) -> None:
        self.screen_i = int(i)
        self.query_one("#main", ContentSwitcher).current = ("sim", "about-box")[self.screen_i]
        self.render_nav()

    # ── the strategies ───────────────────────────────────────────────────────
    def action_refresh(self) -> None:
        self.ws = workspaces.resolve() if self.ws is None else self.ws
        self.tz = _clock.zone(self.ws)
        self.strats = data.strategies(self.ws)
        self.groups = data.strategy_gateways(self.strats, data.gateways(self.ws))
        self.render_strategies()
        self.render_strip()
        if self.key is None and self._keys:
            first = next((k for k in self._keys if not k.startswith(GW_ROW)), None)
            if first:
                self.show(first)
                self.query_one("#t-strat", DataTable).move_cursor(
                    row=self._keys.index(first), animate=False)

    def render_strategies(self) -> None:
        groups: dict[str, list] = {}
        for key, s in self.strats.items():
            g = (self.groups.get(key) or "") if s.assigned else ""
            groups.setdefault(g, []).append(key)
        rows = []
        for name in sorted(groups, key=lambda n: (n == "", n.lower())):
            n = len(groups[name])
            rows.append((GW_ROW + name, [
                Text("▾ " + (name or "Unassigned"), style=f"bold {GREEN if name else AMBER}"),
                Text(f"{n} strateg{'y' if n == 1 else 'ies'}", style=DIM), ""]))
            for key in groups[name]:
                s = self.strats[key]
                last = replay.load_last(self.ws, s)
                net = (last or {}).get("metrics", {}).get("net")
                rows.append((key, [Text("  " + s.project, style="bold"),
                                   Text(s.symbol or "—", style=DIM),
                                   _signed(net) if net is not None else Text("—", style=DIM)]))
        t = self.query_one("#t-strat", DataTable)
        row = t.cursor_row
        t.clear()
        for key, cells in rows:
            t.add_row(*cells, key=key)
        self._keys = [k for k, _ in rows]
        if self.key in self._keys:
            t.move_cursor(row=self._keys.index(self.key), animate=False)
        elif rows:
            t.move_cursor(row=min(max(row, 0), len(rows) - 1), animate=False)
        if not rows:
            self.query_one("#sim-chart", Static).update(Text(
                "No strategies in this workspace: add one on the Strategy Panel "
                "(New Strategy), then replay it here.", style=DIM))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        key = str(event.row_key.value or "")
        if key and not key.startswith(GW_ROW) and key != self.key:
            self.show(key)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = str(event.row_key.value or "")
        if key and not key.startswith(GW_ROW):
            self.action_replay()

    @property
    def strategy(self) -> Optional[data.Strategy]:
        return self.strats.get(self.key or "")

    def show(self, key: str) -> None:
        """The strategy's last replay, at its end (paused)."""
        self.key = key
        self.pause()
        s = self.strategy
        if s is None:
            return
        self.timeframe.setdefault(key, replay.default_timeframe(s))
        self.days.setdefault(key, replay.DEFAULT_DAYS)
        last = replay.load_last(self.ws, s)
        if last is not None and key not in self.overrides:
            self.overrides[key] = dict(last.get("overrides") or {})
        self.set_result(last)
        self.error("")

    def set_result(self, result: Optional[dict]) -> None:
        self.result = result
        self.tl = replay.Timeline(result) if result else None
        self.render_all()

    # ── the replay pane ──────────────────────────────────────────────────────
    def render_all(self) -> None:
        self.render_controls()
        self.render_frame()
        self.render_figures()

    def render_controls(self) -> None:
        s = self.strategy
        try:
            ctl = self.query_one("#sim-ctl", SpanLine)
            play = self.query_one("#sim-play", SpanLine)
        except NoMatches:
            return
        if s is None:
            ctl.show([("Highlight a strategy on the left.", DIM, None)])
            play.show([])
            return
        tf, days = self.timeframe.get(s.key, "1h"), self.days.get(s.key, 30)
        parts = [("Bars ", DIM, None)]
        for x in replay.TIMEFRAMES:
            parts += [(f" {x} ", ON if x == tf else OFF, (lambda x=x: self.set_tf(x))),
                      ("", "", None)]
        parts.append(("  ", "", None))
        for d in replay.DAYS:
            parts += [(f" {d}d ", ON if d == days else OFF, (lambda d=d: self.set_days(d)))]
        busy = bool(self.busy)
        tail = [("   ", "", None),
                (" Fetch ", OFF if busy else f"bold {GREEN}", None if busy else self.action_fetch),
                ("  ", "", None),
                (" Values… ", OFF if busy else f"bold {GREEN}",
                 None if busy else self.action_values),
                ("  ", "", None),
                (" ▶ Replay ", OFF if busy else f"bold #1a1a1a on {GREEN}",
                 None if busy else self.action_replay)]
        ctl.show(fitting(ctl.room, parts + tail, parts[1:] + tail))
        if self.tl is None or not len(self.tl):
            play.show([("no replay yet: Replay (Enter) runs it over the bars above", DIM,
                        None)])
            return
        sp = SPEEDS[self.speed_i]
        pp = [(" ⏮ ", OFF, lambda: self.action_seek(0)), (" ◀ ", OFF,
                                                          lambda: self.action_step(-1)),
              (" ⏸ Pause " if self.playing else " ▶ Play ", ON, self.action_play),
              (" ▶ ", OFF, lambda: self.action_step(1)), (" ⏭ ", OFF,
                                                          lambda: self.action_seek(-1)),
              ("   speed ", DIM, None)]
        for i, x in enumerate(SPEEDS):
            pp.append((f" {x}× ", ON if x == sp else OFF, (lambda i=i: self.set_speed(i))))
        pp.append((f"   bar {self.tl.i + 1:,} / {len(self.tl):,}", DIM, None))
        play.show(fitting(play.room, pp, pp[:5]))

    def render_frame(self) -> None:
        try:
            now = self.query_one("#sim-now", Static)
            chart = self.query_one("#sim-chart", Static)
        except NoMatches:
            return
        s = self.strategy
        if s is None:
            now.update("")
            return
        if self.tl is None or not len(self.tl):
            now.update(Text(f"{s.project} · {s.label} · {s.market}", style="#b3b3b3"))
            chart.update(Text(self._hint(s), style=DIM))
            return
        f = self.tl.frame()
        assert f is not None
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(_ts(f.ts) + " UTC", style="bold")
        t.append("   price ", style=DIM)
        t.append(charts.fmt(f.close))
        t.append("   position ", style=DIM)
        t.append(f"{f.position:g}", style=GREEN if f.position > 0 else RED if f.position < 0
                 else "#ededed")
        t.append("   PnL ", style=DIM)
        t.append_text(_signed(f.equity))
        t.append(f"   fills {f.fills}  round trips {f.trades}", style=DIM)
        now.update(t)
        curve, fills = self.tl.upto()
        full = self.tl.curve
        x_range = (full[0][0], full[-1][0])
        width = max(40, (chart.parent.content_size.width if chart.parent else 80) - 1)
        avail = (chart.parent.content_size.height if chart.parent else 30) or 30
        ph = max(8, int(avail * 0.55))
        eh = max(5, avail - ph - FILL_ROWS - 3)
        closes = [p[3] for p in full]
        eqs = [p[1] for p in full]
        price = charts.line([p[0] for p in curve], [p[3] for p in curve], width, ph,
                            color="#b3b3b3", title="Price + fills",
                            markers=[(x[0], x[3], x[1]) for x in fills[-400:]],
                            x_range=x_range, y_range=(min(closes), max(closes)))
        equity = charts.line([p[0] for p in curve], [p[1] for p in curve], width, eh,
                             zero=True, title="PnL (equity)", x_range=x_range,
                             y_range=(min(eqs + [0.0]), max(eqs + [0.0])))
        chart.update(Group(price, Text(""), equity, Text(""), self._fills_table(fills)))

    def _hint(self, s: data.Strategy) -> str:
        tf = self.timeframe.get(s.key, "1h")
        days = self.days.get(s.key, 30)
        path = replay.bars_file(self.ws, s, tf)
        lines = []
        if path is None:
            lines.append(f"No {tf} bars of this market yet: Fetch (f) reads {days} days "
                         f"through its gateway (read-only)." if s.assigned else
                         "It has no gateway: pick one on the Strategy Panel to fetch its "
                         "bars (or import a CSV of its market in the Backtester).")
        elif not replay.covers(path, days):
            lines.append(f"The {tf} bars do not reach back {days} days or up to now: Fetch "
                         f"(f) to update them, or Replay on what is there.")
        else:
            lines.append(f"{tf} bars ready. Replay (Enter) runs the strategy over the last "
                         f"{days} days.")
        need = replay.missing(s, self.overrides.get(s.key))
        if need:
            lines.append(f"It has no value for {', '.join(need)}: set it on the Strategy "
                         f"Panel, or Values… for this replay only.")
        return "\n\n".join(lines)

    def _fills_table(self, fills: list):
        rows = list(reversed(fills))[:FILL_ROWS]
        if not rows:
            return Text("no fills yet", style=DIM)
        t = Table(box=None, header_style=DIM, pad_edge=False, padding=(0, 1, 0, 0),
                  title=f"Last fills ({len(fills)} so far)", title_justify="left",
                  title_style="bold #b3b3b3")
        for c, j in (("TIME", "left"), ("SIDE", "left"), ("UNITS", "right"),
                     ("PRICE", "right"), ("KEY", "left"), ("POSITION", "right")):
            t.add_column(c, justify=j, no_wrap=True)
        for r in rows:
            t.add_row(_ts(r[0]), Text(r[1], style=GREEN if r[1] == "buy" else RED),
                      f"{r[2]:g}", charts.fmt(r[3]), str(r[5]), f"{r[8]:g}")
        return t

    def render_figures(self) -> None:
        try:
            figs = self.query_one("#figs", Static)
        except NoMatches:
            return
        r = self.result
        if not r:
            figs.update(Text("no replay yet", style=DIM))
            return
        r = dict(r, id=f"{r.get('timeframe')} · {r.get('days')}d")
        over = r.get("overrides") or {}
        note = Text("")
        if over:
            note = Text("replay-only values: " + ", ".join(f"{k}={v!r}" for k, v in
                                                          over.items()), style=AMBER)
        figs.update(Group(results_view(r), note))

    # ── controls ─────────────────────────────────────────────────────────────
    def set_tf(self, tf: str) -> None:
        if self.key:
            self.timeframe[self.key] = tf
            self.render_all()

    def set_days(self, d: int) -> None:
        if self.key:
            self.days[self.key] = int(d)
            self.render_all()

    def set_speed(self, i: int) -> None:
        self.speed_i = max(0, min(len(SPEEDS) - 1, int(i)))
        self.render_controls()

    def action_speed(self, d: int) -> None:
        self.set_speed(self.speed_i + int(d))

    def action_play(self) -> None:
        if self.tl is None or not len(self.tl):
            return
        if self.playing:
            self.pause()
        else:
            if self.tl.at_end:
                self.tl.seek(0)
            self.playing = True
            self._timer = self.set_interval(TICK_S, self._tick)
        self.render_controls()
        self.render_frame()

    def pause(self) -> None:
        self.playing = False
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick(self) -> None:
        if self.tl is None:
            self.pause()
            return
        self.tl.step(SPEEDS[self.speed_i])
        if self.tl.at_end:
            self.pause()
        self.render_controls()
        self.render_frame()

    def action_step(self, n: int) -> None:
        if self.tl is not None and len(self.tl):
            self.pause()
            self.tl.step(int(n))
            self.render_controls()
            self.render_frame()

    def action_seek(self, i: int) -> None:
        if self.tl is not None and len(self.tl):
            self.pause()
            self.tl.seek(len(self.tl) - 1 if int(i) < 0 else int(i))
            self.render_controls()
            self.render_frame()

    def action_values(self) -> None:
        """This replay's own values: NAME=value, … (never written back)."""
        s = self.strategy
        if s is None or self.busy:
            return
        cur = dict(self.overrides.get(s.key) or {})
        for name in replay.missing(s, cur):
            cur.setdefault(name, "")
        text = ", ".join(f"{k}=" + ("" if v == "" else repr(v)) for k, v in cur.items())
        inputs = {i.name: i for i in (s.manifest.inputs if s.manifest else [])}

        def parse(raw: str) -> dict:
            out = {}
            for part in [p for p in raw.split(",") if p.strip()]:
                name, eq, val = part.partition("=")
                name = name.strip().upper()
                if not eq or not name:
                    raise ValueError(f"{part.strip()!r}: NAME=value")
                if not val.strip():
                    continue
                inp = inputs.get(name)
                if inp is not None:
                    out[name] = parse_value(inp, val)
                else:                         # an engine limit the template does not list
                    try:
                        out[name] = ast.literal_eval(val.strip())
                    except (ValueError, SyntaxError):
                        raise ValueError(f"{name}: {val.strip()!r} is not a value") from None
            return out

        def check(raw: str) -> Optional[str]:
            try:
                vals = parse(raw)
            except (ValueError, TypeError) as e:
                return str(e)
            m = s.manifest
            if m is not None:
                bad = ct.check_values(m, {**replay.values_for(s), **vals})
                bad = [b for b in bad if b.split(":")[0] in vals]
                if bad:
                    return bad[0]
            return None

        def done(raw: Optional[str]) -> None:
            if raw is None:
                return
            self.overrides[s.key] = parse(raw)
            self.render_all()
        self.push_screen(TextScreen(
            f"Values for this replay — {s.project}",
            "NAME=value, separated by commas. Used by this replay only: the strategy's "
            "settings on the Strategy Panel stay as they are. Empty = the strategy's own.",
            text, "Use", check), done)

    def action_fetch(self) -> None:
        s = self.strategy
        if s is None or self.busy:
            return
        tf, days = self.timeframe.get(s.key, "1h"), self.days.get(s.key, 30)
        self.busy = f"fetching {days} days of {tf} bars through its gateway…"
        self.render_strip()
        self.render_controls()
        self.run_worker(lambda: self._fetch(s, tf, days), thread=True, exclusive=True,
                        group="sim")

    def _fetch(self, s: data.Strategy, tf: str, days: int) -> None:
        try:
            out = replay.fetch(self.ws, s, tf, days)
            msg, err = out or "bars fetched", ""
        except replay.ReplayError as e:
            msg, err = "", str(e)
        self.call_from_thread(self._fetched, msg, err)

    def _fetched(self, msg: str, err: str) -> None:
        self.busy = ""
        self.error(err)
        if msg:
            self.notify(msg, title="Bars")
        self.render_strip()
        self.render_all()

    def action_replay(self) -> None:
        s = self.strategy
        if s is None or self.busy:
            return
        if self.screen_i != 0:
            self.action_screen(0)
        tf, days = self.timeframe.get(s.key, "1h"), self.days.get(s.key, 30)
        self.pause()
        self.busy = f"replaying {s.label} over {days} days of {tf} bars…"
        self.render_strip()
        self.render_controls()
        over = dict(self.overrides.get(s.key) or {})
        self.run_worker(lambda: self._replay(s, tf, days, over), thread=True, exclusive=True,
                        group="sim")

    def _replay(self, s: data.Strategy, tf: str, days: int, over: dict) -> None:
        out = replay.run(self.ws, s, tf, days, overrides=over)
        self.call_from_thread(self._replayed, s.key, out)

    def _replayed(self, key: str, out: dict) -> None:
        self.busy = ""
        self.render_strip()
        if not out.get("ok"):
            self.error(out.get("error") or "the replay failed")
            self.render_controls()
            return
        self.error("")
        self.render_strategies()
        if key == self.key:
            self.set_result(out)
            if self.tl is not None and len(self.tl):
                self.tl.seek(0)            # and play it from the start
                self.action_play()


def main(ws=None) -> None:
    if not WEB:
        apps.run("simulator", ws)      # the terminal: the dropdown swaps the app in place
        return
    ws = ws if ws is not None else workspaces.resolve()
    workspaces.activate(ws)
    from atjte.panel.webfix import patch_lone_escape
    patch_lone_escape()                # Esc in a browser tab (webfix)
    SimulatorApp(ws).run()
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
