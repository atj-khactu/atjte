"""The Strategy Panel's Textual app (``atjte panel``; ``atjte panel --web``
serves it in the browser, :mod:`atjte.panel.web`).

Screens (number keys or a click on the tab): 1 Main (the overview) — the
Single-Exchange strategies, "New Strategy", the gateways' accounts —,
2 Templates — the workspace's strategy packages and its saved strategies, the
check, Import strategy (:mod:`.import_screen`) —, 3 Gateways, 4 Reporting (PnL), 5 System (the
machine's CPU, memory, disk and the atjte processes: :mod:`.system`),
6 Settings (the browser version's font size), 7 About. Main's right pane has two tabs:
Chart, and Settings — the highlighted strategy's Start / Stop / Restart, its
input settings edited in place (:mod:`.settings_form`; kept unsaved until
Save changes) and its terminal output. Enter on a strategy opens its
Settings tab; Esc goes back.

Everything comes from :mod:`atjte.panel.data` (files atjte writes), read
on a worker thread every :data:`REFRESH_S`.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime
import time
import traceback
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.css.query import NoMatches
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (Button, ContentSwitcher, DataTable, Input, Markdown, OptionList,
                             Sparkline, Static)
from textual.widgets.option_list import Option

from .. import clock as _clock
from .. import notify
from .. import custom_types as ct
from .. import presets
from .. import settings_io
from .. import workspace as _workspace
from . import apps, data, edit, gateway_ctl, ibgw, import_screen, importer, prefs, procs, system, workspaces
from .edit_screen import ConfirmScreen, TextScreen, _Prompt, ask, open_menu
from .pickers import CSS as PICKER_CSS
from .pickers import FilterSelect, Picker
from .settings_form import CSS as FORM_CSS
from .settings_form import SettingsForm
from .gateway_form import CSS as GW_FORM_CSS
from .gateway_form import GatewayForm, new_draft
from .theme import AMBER, DIM, GREEN, RED, age, num, right, signed

APP_NAME = "Strategy Panel"
CREDIT = "ATJ Research"
ATJTE_URL = "https://github.com/atj-khactu/atjte"
#: the tabs, in order; a tab's number key is its place here + 1
SCREENS = ["Main", "Strategies", "Gateways", "Reporting", "System", "Settings", "About"]
STRATEGIES = SCREENS.index("Strategies")
SETTINGS = SCREENS.index("Settings")
SYSTEM = SCREENS.index("System")
#: how often the System tab re-reads the machine while it is open
SYSTEM_EVERY_S = 2.0
ABOUT = SCREENS.index("About")
#: the screens with a table: tab -> (its ContentSwitcher id, what gets focus)
BUILT = {"Main": ("overview", "#t-strat"), "Reporting": ("pnl", "#t-days"),
         "Gateways": ("gateways", "#t-gw")}
#: the old "+ Add new strategy" row's key (no longer a row)
NEW_ROW = "_new_strategy"
#: the Gateways list's New gateway row (a draft, set up on its Detail pane)
GW_DRAFT = "_new_gateway"
#: a gateway's header row in Main's strategy table (its key's prefix)
GW_ROW = "gw:"
#: run in a browser tab by atjte.panel.web (textual-serve's driver)
WEB = "web_driver" in os.environ.get("TEXTUAL_DRIVER", "")
#: how a browser session reloads its page (set by the web server)
URL_ENV = "ATJTE_PANEL_URL"
#: how the app tells its browser page where the chart goes (web.py's page
#: catches ``window.open`` of this scheme: panel_chart.js)
CHART_SCHEME = "atjte-panel:"
#: the Gateways list's IB Gateway row (atjte.panel.ibgw: on a Linux server)
GW_IBGW = "_ib_gateway"
#: where the browser page draws IB Gateway's screen (web_static/panel_ibgw.js)
IBGW_SCHEME = "atjte-ibgw:"
#: a text the browser page puts on the clipboard (panel_copy.js): the
#: terminal's own clipboard does not reach the browser's
COPY_SCHEME = "atjte-copy:"
#: the text chart's PnL days (a terminal has no Lightweight chart)
CHART_TEXT_DAYS = 14
#: the right pane's tabs on Main
RIGHT_TABS = ("Overview", "PnL", "Settings", "Docs")
TAB_CHART, TAB_PNL, TAB_SETTINGS, TAB_DOCS = range(len(RIGHT_TABS))
#: lines of the bot's terminal output the Settings tab shows
LOG_LINES = 200
GW_LOG_LINES = 200
REFRESH_S = 2.0
PNL_REFRESH_S = 30.0
PNL_DAYS = 30


def atjte_version() -> str:
    try:
        from .. import __version__
        return __version__
    except Exception:                                        # noqa: BLE001
        return "?"


def link(url: str, label: Optional[str] = None) -> Text:
    return Text(label or url.removeprefix("https://"),
                style=Style(color=GREEN, underline=True, link=url,
                            meta={"@click": f"app.open_url({url!r})"}))


def about_text() -> Text:
    t = Text()
    t.append(APP_NAME, style=f"bold {GREEN}").append(
        f"  ·  atjte {atjte_version()}  ·  MIT\n", style=DIM)
    t.append("by ").append(CREDIT, style=f"bold {GREEN}").append("\n\n")
    t.append("The workspace's Single-Exchange strategies — one venue market, quoted by an "
             "imported strategy type's own code (atjte.sdk.single_exchange) — and the way to "
             "add one: \"New Strategy\" on Main imports a strategy package "
             "(a folder holding strategy.json and its code).\n\n")
    t.append("WHAT IT READS\n", style=f"bold {DIM}")
    for head, body in (
            ("Bots", "each strategy's heartbeat (bot_state.json), report/ and log"),
            ("Gateways", "gateway.json, the heartbeat and the accounts each one publishes"),
            ("Nothing else", "no venue, no gateway socket: it never sends an order")):
        t.append(" • ", style=GREEN).append(head, style="bold").append(f" — {body}\n")
    t.append("\nRUNNING A STRATEGY\n", style=f"bold {DIM}")
    t.append("The panel does not start bots. Start its gateway, then:\n")
    t.append("   atjte bot <workspace>/strategies/<project>/strategies/<name>\n", style=GREEN)
    t.append("A new strategy is in DRY RUN (LIVE_TRADING = False) until its file says otherwise.\n")
    t.append("\nOPEN SOURCE\n", style=f"bold {DIM}")
    t.append("Part of atjte, MIT licensed: ").append_text(link(ATJTE_URL))
    t.append("\nThe browser version's charts are TradingView Lightweight Charts™ "
             "(Apache-2.0, © TradingView, Inc.): ").append_text(
        link("https://www.tradingview.com/lightweight-charts/"))
    t.append("\n\nRISK\n", style=f"bold {DIM}")
    t.append("Trading carries a risk of loss. Imported strategy code runs with the bot's "
             "rights: import only code you trust.\n", style=DIM)
    return t


def status_text(st: dict) -> Text:
    if st.get("running"):
        if st.get("quoting") is False:           # up, but no order out (its reason: the header)
            return Text("● NOT QUOTING", style=AMBER)
        return Text("● RUNNING", style=GREEN)
    return Text("○ STOPPED", style=DIM)


# ── an account's page (Main's right pane) ─────────────────────────────────────
def _tbl(*cols: tuple[str, str]):
    from rich.table import Table
    t = Table(box=None, show_edge=False, pad_edge=False, padding=(0, 2, 0, 0),
              header_style=DIM, expand=False)
    for name, just in cols:
        t.add_column(name, justify=just, no_wrap=True)
    return t


def _qty(v) -> str:
    return "—" if v is None else f"{v:,.8f}".rstrip("0").rstrip(".")


def _px(v) -> str:
    if v is None:
        return "—"
    return f"{v:,.2f}" if abs(v) >= 100 else f"{v:,.6g}"


def ibgw_word(st: dict) -> tuple[str, str]:
    """IB Gateway's state in a word or two, and its colour."""
    if not st.get("supported") and not st.get("installed"):
        return "not available here", DIM
    if st.get("installing"):
        return "installing…", AMBER
    if not st.get("installed"):
        return ("install failed", RED) if st.get("error") else ("not installed", DIM)
    svc = st.get("service")
    if svc in ("active", "activating"):
        if st.get("api_up"):
            return "● logged in", GREEN
        return ("○ waiting for login", AMBER) if st.get("screen_up") else ("○ starting", AMBER)
    if svc == "failed":
        return "✕ failed", RED
    return "○ stopped", DIM


def ibgw_info(st: dict) -> Text:
    """The Detail pane's lines for IB Gateway on this server."""
    t = Text()
    t.append("IB Gateway on this server\n", style=f"bold {GREEN}")
    t.append("Interactive Brokers' own app, for the atjte IBKR gateway: run here, "
             "logged in on its screen below\n\n", style=DIM)

    def kv(k, v, style=""):
        t.append(f"{k:<12}", style=DIM)
        t.append(f"{v}\n", style=style)
    if not st.get("supported") and not st.get("installed"):
        kv("not here", st.get("why") or "—", AMBER)
        return t
    word, style = ibgw_word(st)
    kv("status", word, style)
    m = st.get("mode") or "paper"
    kv("mode", f"{m}  (API on 127.0.0.1:{st.get('api_port')}, this machine only)",
       RED if m == "live" else "")
    if st.get("installed"):
        kv("version", f"IB Gateway {st.get('version') or '—'}  ·  IBC {st.get('ibc') or '—'}")
        kv("service", f"{ibgw.UNIT}: {st.get('service')}")
    if st.get("mem_mb") is not None:
        kv("memory", f"{st['mem_mb']} MB available", AMBER if st["mem_mb"] < 1000 else "")
    if st.get("error"):
        kv("error", st["error"], RED)
    if not st.get("installed") and not st.get("installing"):
        t.append("\nInstall sets up IB Gateway with a virtual screen, shown here in the "
                 "browser. You log in on that screen; no password is stored on the server. "
                 "IBKR's two-factor approval comes to your phone.\n", style=DIM)
    elif st.get("installed"):
        t.append(f"\nPoint an IBKR gateway (New gateway, venue ibkr) at port "
                 f"{st.get('api_port')}. IB Gateway restarts daily at {ibgw.RESTART_AT} New York "
                 f"time and stays logged in; IBKR asks for a full login about once a week.\n",
                 style=DIM)
    return t


def account_view(row: dict, nav: list[dict], tz=None):
    """An account as its gateway published it (``account_state.json``):
    the figures, the positions, the open orders, and the daily NAV the
    panel recorded."""
    from rich.console import Group
    a = row.get("raw") or {}
    errs = a.get("errors") or {}
    ccy = row.get("ccy") or a.get("currency") or ""
    parts: list = []

    def head(title: str, extra: str = "") -> None:
        parts.append(Text.assemble(("\n" if parts else "", ""), (title, f"bold {GREEN}"),
                                   (f"  {extra}" if extra else "", DIM)))

    t_age = time.time() - row["t"] if row.get("t") else None
    head("ACCOUNT", f"{row.get('kind') or ''} gateway {row.get('gateway')}"
                    + (f" · updated {age(t_age)} ago" if t_age is not None else ""))
    kv = _tbl(("", "left"), ("", "right"), ("", "left"))
    kv.show_header = False
    margin = a.get("margin") or {}
    summ = a.get("summary") or {}

    def line(name, v, unit=ccy, style=""):
        kv.add_row(Text(name, style=DIM), v if isinstance(v, Text) else Text(v, style=style),
                   Text(unit, style=DIM))
    line("NAV (equity)", num(row.get("equity")), style="bold")
    for b in a.get("balances") or []:
        line(f"balance {b.get('currency') or ''}", num(b.get("total")), "")
        if b.get("free") is not None:
            line("  free", num(b.get("free")), "")
    if a.get("credit"):
        line("credit", num(a.get("credit")))
    line("unrealized", signed(summ.get("upnl")) if summ.get("upnl") is not None else "—")
    if margin:
        line("margin used", num(margin.get("used")))
        line("margin free", num(margin.get("free")))
        if margin.get("level") is not None:
            line("margin level", f"{margin['level']:,.0f}", "%")
        if margin.get("leverage"):
            line("leverage", f"1:{margin['leverage']:,.0f}", "")
    parts.append(kv)
    for what, why in errs.items():
        parts.append(Text(f"✗ {what}: {why}", style=RED))

    # positions
    pos = a.get("positions")
    head("POSITIONS", "" if pos is None else str(len(pos)))
    if pos is None:
        parts.append(Text("not read" + (f": {errs['positions']}" if "positions" in errs else ""),
                          style=AMBER))
    elif not pos:
        parts.append(Text("flat", style=DIM))
    else:
        mt5 = any("magic" in p for p in pos)
        t = _tbl(("SYMBOL", "left"), ("SIDE", "left"), ("SIZE", "right"), ("ENTRY", "right"),
                 ("MARK", "right"), ("UNREAL.", "right"),
                 *((("SWAP", "right"), ("MAGIC", "right")) if mt5 else (("LIQ.", "right"),)),
                 ("BOT", "left"))
        for p in pos:
            side = str(p.get("side") or "")
            cells = [p.get("symbol") or "", Text(side.upper(), style=GREEN if side in ("long", "buy")
                                                 else RED),
                     _qty(p.get("size")), _px(p.get("entry")), _px(p.get("mark")),
                     signed(p.get("upnl"))]
            cells += ([num(p.get("swap")), str(p.get("magic") or "—")] if mt5
                      else [_px(p.get("liq"))])
            cells.append(Text(p.get("client") or "—", style=DIM))
            t.add_row(*cells)
        parts.append(t)

    # orders
    orders = a.get("orders")
    head("OPEN ORDERS", "" if orders is None else str(len(orders)))
    if orders is None:
        parts.append(Text("not read" + (f": {errs['orders']}" if "orders" in errs else ""),
                          style=AMBER))
    elif not orders:
        parts.append(Text("none", style=DIM))
    else:
        t = _tbl(("SYMBOL", "left"), ("SIDE", "left"), ("TYPE", "left"), ("PRICE", "right"),
                 ("AMOUNT", "right"), ("LEFT", "right"), ("OWNER", "left"))
        for o in orders:
            side = str(o.get("side") or "")
            owner = str(o.get("owner") or "")
            t.add_row(o.get("symbol") or "", Text(side.upper(), style=GREEN if side == "buy" else RED),
                      o.get("type") or "", _px(o.get("price")), _qty(o.get("amount")),
                      _qty(o.get("remaining")),
                      Text(owner + (f" · {o['client']}" if o.get("client") else ""),
                           style=AMBER if owner in ("foreign", "orphan") else DIM))
        parts.append(t)

    # daily NAV
    head("DAILY NAV", f"{ccy} · the last value of each day, recorded while the panel runs")
    if not nav:
        parts.append(Text("none yet: today's appears within a minute", style=DIM))
    else:
        t = _tbl(("DATE", "left"), ("NAV", "right"), ("CHANGE", "right"), ("%", "right"),
                 ("", "left"))
        rows = nav[-60:]
        changes = [None] + [(b["nav"] - a_["nav"]) if None not in (a_["nav"], b["nav"]) else None
                            for a_, b in zip(rows, rows[1:])]
        peak = max((abs(c) for c in changes if c), default=0.0) or 1.0
        for r, c in reversed(list(zip(rows, changes))):
            prev = (r["nav"] - c) if c is not None and r["nav"] is not None else None
            pct = (c / prev * 100) if c is not None and prev else None
            bar = Text("█" * max(1, round(abs(c) / peak * 16)) if c else "",
                       style=GREEN if (c or 0) > 0 else RED)
            t.add_row(Text(r["date"], style=DIM), num(r["nav"]),
                      signed(c) if c is not None else Text("—", style=DIM),
                      signed(pct) if pct is not None else Text(""), bar)
        parts.append(t)
    return Group(*parts)


#: an account file older than this: its dot turns amber ("stale")
ACCOUNT_STALE_S = 120.0


# ── the data, on a worker thread ─────────────────────────────────────────────
class Model:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.selected: Optional[str] = None
        self.account: Optional[str] = None       # the account shown on the right
        self._pnl: dict = {}
        self._pnl_t = 0.0
        self.pnl_now = False

    def refresh(self) -> dict:
        t0 = time.time()
        strats = data.strategies(self.ws)
        status = {k: data.status(s) for k, s in strats.items()}
        gws = data.gateways(self.ws)
        tz = _clock.zone(self.ws)
        sgw = data.strategy_gateways(strats, gws)
        # the account's NAV today, where kept (the account's ONE live bot)
        data.attach_nav_today(strats, status, gws, sgw)
        accounts = data.account_rows(gws, data.spot_marks(strats, status, sgw))
        data.record_nav(self.ws, accounts, _clock.day_key(tz=tz))
        out = {"strategies": strats, "status": status, "gateways": gws,
               "accounts": accounts, "tz": tz,
               "strategy_gateway": sgw,
               "ibgw": ibgw.status() if ibgw.shown() else None}
        if self.account:
            out["account_nav"] = (self.account, data.nav_history(self.ws, self.account))
        if self.pnl_now or time.time() - self._pnl_t > PNL_REFRESH_S \
                or set(self._pnl.get("by_strategy") or {}) - set(strats):
            by = {k: data.daily_pnl(s, PNL_DAYS) for k, s in strats.items()}
            self._pnl = {"by_strategy": by, "daily": data.daily_total(by)}
            self._pnl_t = time.time()
            self.pnl_now = False
        out.update(self._pnl)
        s = strats.get(self.selected or "")
        if s is not None:
            out["detail"] = {"key": s.key, "status": status[s.key],
                             "sections": data.settings_sections(s, self.ws),
                             "log": data.log_tail(s, LOG_LINES),
                             "price": _rough_price(self.ws, s)}
        out["took_s"] = time.time() - t0
        out["root"] = self.ws.root
        return out


def _rough_price(ws, s):
    """The settings form's rough USD figures: a price of the coin (or None)."""
    from . import bars, feed
    try:
        return bars.rough_price(ws, s, lambda: feed.reader().usd_price(ws, s))
    except Exception:                                        # noqa: BLE001
        return None


# ── the app ──────────────────────────────────────────────────────────────────
CSS = f"""
Screen {{ background: #1a1a1a; color: #ededed; overflow: hidden; }}
* {{ scrollbar-background: #262626; scrollbar-background-hover: #262626;
     scrollbar-background-active: #262626; scrollbar-color: #00a37c;
     scrollbar-color-hover: #00d9a5; scrollbar-color-active: {GREEN};
     scrollbar-corner-color: #262626;
     scrollbar-size-vertical: 1; scrollbar-size-horizontal: 1; }}
/* a one-row text box scrolls with the cursor: a scrollbar there would cover
   the text itself (a long pasted key showed as a green bar, not its dots) */
Input {{ scrollbar-size-horizontal: 0; }}
#main {{ height: 1fr; }}
#main > * {{ height: 1fr; }}
#top {{ height: 1; background: #303030; }}
#nav {{ width: 1fr; height: 1; background: #303030; padding: 0 1; }}
#credit {{ width: auto; padding: 0 1; color: {GREEN}; text-style: bold; background: #303030; }}
#strip {{ height: 1; padding: 0 1; color: #ededed; }}
.pane {{ border: round #555555; border-title-color: #b3b3b3; background: #1a1a1a; padding: 0 1; }}
.pane:focus-within {{ border: round {GREEN}; border-title-color: {GREEN}; }}
DataTable {{ background: #1a1a1a; height: 1fr; scrollbar-size-vertical: 1; }}
DataTable > .datatable--header {{ background: #1a1a1a; color: {DIM}; text-style: none; }}
DataTable > .datatable--cursor {{ background: #2e2e2e; text-style: none; }}
DataTable:focus > .datatable--cursor {{ background: #11463a; text-style: bold; }}
DataTable > .datatable--hover {{ background: #262626; }}
/* an open dropdown: a "lifted" panel straight under the field, a lighter
   grey than the field and the page, no border (the field stays as it is,
   its arrow up) */
Select > SelectOverlay, Select.-textual-compact > SelectOverlay {{
    border: none !important; padding: 0 !important; background: #383838;
    max-height: 14;
}}
/* the value one column in, lined up with the choices under it */
Select > SelectCurrent, Select.-textual-compact > SelectCurrent {{ padding: 0 1 !important; }}
Select > SelectOverlay > .option-list--option {{ padding: 0 1 !important; }}
Select > SelectOverlay > .option-list--option-highlighted,
Select > SelectOverlay:focus > .option-list--option-highlighted {{
    background: #11463a; color: {GREEN}; text-style: bold;
}}
Select > SelectOverlay > .option-list--option-hover {{ background: #454545; }}
Tree {{ background: #1a1a1a; color: #ededed; }}
Tree:focus {{ background-tint: #000000 0%; }}
Tree > .tree--cursor {{ background: #2e2e2e; color: #ededed; text-style: none; }}
Tree:focus > .tree--cursor {{ background: #11463a; color: {GREEN}; text-style: bold; }}
Tree > .tree--highlight-line {{ background: #262626; }}
Tree > .tree--guides, Tree > .tree--guides-hover {{ color: #3a3a3a; }}
Tree > .tree--guides-selected, Tree:focus > .tree--guides-selected {{ color: #00a37c; }}
Tree:focus > .tree--guides, Tree:focus > .tree--guides-hover {{ color: #555555; }}
#ov-left {{ width: 1fr; }}
#ov-strat {{ height: 2fr; }}
/* "New Strategy": a button row at the top of the pane, like New gateway */
#ov-add-menu {{ display: none; overlay: screen; constrain: none; width: 56; height: auto;
               max-height: 16; border: round {GREEN}; background: #141414; padding: 0;
               border-title-color: {GREEN}; border-title-style: bold; }}
#ov-add-menu.-open {{ display: block; }}
#ov-add-menu > .option-list--option {{ padding: 0 1; }}
#ov-add-menu > .option-list--option-highlighted,
#ov-add-menu:focus > .option-list--option-highlighted {{
    background: #11463a; color: {GREEN}; text-style: bold; }}
#ov-low {{ height: 1fr; }}
#ov-chart {{ width: 2fr; height: 1fr; }}  /* the left column (strategies, accounts) a third */
#ov-tabs {{ height: 1; }}
#ov-right {{ height: 1fr; }}
#ov-chart-body {{ height: 1fr; }}
#ov-settings {{ height: 1fr; }}
#ov-docs {{ height: 1fr; padding: 0 1; }}
#docs-md {{ background: transparent; }}
#docs-md MarkdownH1, #docs-md MarkdownH2, #docs-md MarkdownH3, #docs-md MarkdownH4 {{
    color: {GREEN}; background: transparent; text-style: bold; }}
#docs-md MarkdownTableContent > .header {{ color: {GREEN}; }}
#docs-md MarkdownBullet {{ color: {GREEN}; }}
#docs-md MarkdownBlock > .code_inline {{ color: {GREEN}; background: {GREEN} 10%; }}
#docs-md MarkdownBlockQuote {{ border-left: outer {GREEN} 50%; }}
#bot-msg {{ height: auto; }}
#bot-changes {{ width: 1fr; }}
#bot-log-head, #gw-log-head {{ height: 1; margin: 1 0 0 0; color: {DIM}; }}
#bot-log, #gw-log {{ height: 1fr; background: #111111; }}
#gw-list {{ width: 1fr; }}
#gw-detail {{ width: 1fr; }}
.ctl {{ height: 1; }}
.ctl-spacer {{ width: 1fr; }}
.ctl Button {{ background: #11463a; color: {GREEN}; text-style: bold; min-width: 9;
               margin: 0 0 0 2; }}
#bot-save-ctl {{ margin: 1 0 0 0; display: none; }}
.ctl Button:focus {{ background: #00a37c; color: #1a1a1a; }}
.ctl Button:disabled {{ background: #262626; color: #6f6f6f; text-style: none;
                        text-opacity: 100%; opacity: 100%; }}
.ctl Button.-danger {{ background: #6b1f1f; color: #ffd6d6; }}
.ctl Button.-danger:focus {{ background: #a33a3a; color: #ffffff; }}
.confirm {{ height: auto; margin: 1 0 0 0; display: none; }}
.confirm Static {{ height: auto; color: {AMBER}; }}
#gw-msg {{ height: auto; }}
#gw-scroll {{ height: auto; max-height: 30%; margin: 1 0 0 0; }}
#gw-log {{ min-height: 4; }}
#ib-ctl, #ib-screen {{ display: none; }}
#ib-screen {{ height: 3fr; min-height: 14; margin: 1 0 0 0; border: round #555555;
              border-title-color: #b3b3b3; }}
#ib-screen-text {{ color: {DIM}; }}
.ctl Button.-seg {{ background: #262626; color: #9e9e9e; text-style: none; min-width: 7; }}
.ctl Button.-seg.-on {{ background: #11463a; color: {GREEN}; text-style: bold; }}
#st-left {{ width: 1fr; }}
#pnl-chart {{ height: 9; }}
#pnl-chart Sparkline {{ height: 6; margin: 1 0 0 0; }}
#pnl-chart Sparkline > .sparkline--max-color {{ color: {GREEN}; }}
#pnl-chart Sparkline > .sparkline--min-color {{ color: #1f6b59; }}
#pnl-none {{ color: {DIM}; height: 6; content-align: center middle; }}
#pnl-days {{ width: 1fr; }}
#pnl-totals {{ width: 1fr; }}
#about {{ padding: 1 3; }}
#sys-body {{ padding: 1 3; }}
#set-head {{ padding: 1 3 0 3; }}
#font-sizes {{ height: 1; margin: 1 3 0 3; }}
#set-note {{ padding: 1 3; color: {DIM}; }}
#ws-head {{ padding: 1 3 0 3; }}
#ws-row, #ws-add-row {{ height: 1; margin: 1 3 0 3; }}
#gw-remote-row {{ height: 1; margin: 0 0 1 0; }}
#gw-remote-input {{ width: 1fr; background: #262626; }}
#gw-remote-input:focus {{ background: #11463a; }}
#ws-label, #ws-add-label {{ width: 12; }}
#ws-select {{ width: 1fr; max-width: 110; }}
#ws-path {{ width: 1fr; max-width: 48; }}
#ws-use {{ margin: 0 0 0 1; background: #11463a; color: {GREEN}; text-style: bold; }}
#ws-use:focus {{ background: #00a37c; color: #1a1a1a; }}
#ws-select Input, #ws-path {{ background: #262626; }}
#ws-select Input:focus, #ws-path:focus {{ background: #11463a; }}
#ws-note {{ padding: 1 3 0 3; color: {DIM}; }}
#tz-head {{ padding: 1 3 0 3; }}
#tz-row {{ height: 1; margin: 1 3 0 3; }}
#tz-label {{ width: 12; }}
#tz-select {{ width: 44; }}
#tz-select Input {{ background: #262626; }}
#tz-select Input:focus {{ background: #11463a; }}
#tz-note {{ padding: 1 3; color: {DIM}; }}
#nt-head {{ padding: 1 3 0 3; }}
.nt-row {{ height: 1; margin: 1 3 0 3; }}
.nt-row .nt-label {{ width: 12; }}
.nt-row Button {{ min-width: 6; margin: 0 1 0 0; background: #262626; color: #b3b3b3; }}
.nt-row Button.-on {{ background: #11463a; color: {GREEN}; text-style: bold; }}
.nt-row Button:focus {{ background: #00a37c; color: #1a1a1a; }}
.nt-row Button.nt-level {{ min-width: 10; }}
.nt-row Input {{ width: 1fr; max-width: 34; margin: 0 1 0 0; background: #262626; }}
.nt-row Input:focus {{ background: #11463a; }}
.nt-row .nt-ok {{ width: auto; margin: 0 0 0 1; }}
#nt-save-row {{ height: 1; margin: 1 3 0 3; }}
#nt-save-row Button {{ min-width: 9; margin: 0 1 0 0; background: #11463a; color: {GREEN};
                       text-style: bold; }}
#nt-save-row Button:focus {{ background: #00a37c; color: #1a1a1a; }}
#nt-note {{ padding: 1 3; color: {DIM}; }}
#error {{ height: auto; max-height: 6; color: {RED}; padding: 0 1; display: none; }}
"""


class StrategyTable(DataTable):
    """Main's strategies: remembers when it was last clicked, so a click on
    the highlighted row (a double click) is told from Enter. A click on a
    gateway's header row collapses / expands its strategies (the cursor
    stays where it was). A strategy is renamed, duplicated, saved or deleted
    on its Settings tab."""
    clicked_t = 0.0

    async def _on_click(self, event) -> None:
        row = (event.style.meta or {}).get("row")
        if isinstance(row, int) and 0 <= row < self.row_count:
            key = str(self.ordered_rows[row].key.value or "")
            if event.button == 3:              # no menu here: the Settings tab has them
                event.stop()
                event.prevent_default()
                return
            if key.startswith(GW_ROW):
                event.stop()
                event.prevent_default()
                self.app.toggle_group(key[len(GW_ROW):])
                return
        self.clicked_t = time.monotonic()
        await super()._on_click(event)


def pane(widget, title: str, id: Optional[str] = None):
    box = Vertical(widget, classes="pane", id=id)
    box.border_title = title
    return box


def _pct_style(pct) -> str:
    return {"ok": GREEN, "warn": AMBER, "bad": RED}[system.level(pct)]


def _bar(pct, width: int = 24) -> Text:
    """A use bar: filled in the level's colour, the rest #262626. Drawn in
    ▇ (seven eighths of a cell), not █, so the pane's black shows as a thin
    line between bars on adjacent rows."""
    t = Text()
    if pct is None:
        return t.append("─" * width, style="#262626")
    n = max(0, min(width, round(width * pct / 100.0)))
    t.append("▇" * n, style=_pct_style(pct))
    t.append("▇" * (width - n), style="#262626")
    return t


def _risk_line(t: Text, label: str, value, limit, unit: str = "USD") -> None:
    """One limit: its figure, its limit and the share used (amber from 80 %,
    red at 100 %)."""
    t.append(f"{label:<16}", style=DIM)
    if limit is None:
        t.append("off\n", style=DIM)
        return
    v = float(value or 0.0)
    share = v / float(limit) if limit else 0.0
    style = RED if share >= 1 else AMBER if share >= 0.8 else GREEN
    t.append(f"{v:,.0f}", style=style)
    t.append(f" of {float(limit):,.0f} {unit}  ", style="#d4d4d4")
    t.append(f"{share:.0%}\n", style=style)


def risk_text(t: Text, risk: Optional[dict], running: bool) -> None:
    """The Detail pane's RISK LIMITS section (:mod:`atjte.gateways.risk`)."""
    if not risk or not risk.get("on"):
        return
    lim = risk.get("limits") or {}
    t.append("\nRISK LIMITS\n", style=f"bold {DIM}")
    accounts = risk.get("accounts") or {}
    if not running or not accounts:
        t.append("Configured: ", style=DIM)
        t.append(", ".join(f"{k.replace('_', ' ')} {v}" for k, v in lim.items()
                           if v is not None) + "\n", style="#d4d4d4")
        t.append("Checked while the gateway runs.\n", style=DIM)
        return
    for name, st in accounts.items():
        t.append(f"{name}\n", style="bold")
        if st.get("halted"):
            t.append("HALTED  ", style=f"bold {RED}")
            t.append(f"{st['halted']}\n", style=RED)
            t.append("New orders refused until the next day or Reset risk halt.\n", style=DIM)
        dd_lim = st.get("drawdown_limit_usd")
        if st.get("max_daily_drawdown") is not None:
            if dd_lim is None:
                t.append(f"{'drawdown':<16}", style=DIM)
                t.append("not checked yet (no day NAV)\n", style=AMBER)
            else:
                _risk_line(t, "drawdown", max(0.0, st.get("drawdown") or 0.0), dd_lim)
                pnl, peak = st.get("pnl"), st.get("peak")
                t.append(f"{'':<16}day PnL ", style=DIM)
                t.append(signed(pnl) if pnl is not None else Text("—", style=DIM))
                t.append("  ·  high ", style=DIM)
                t.append(signed(peak) if peak is not None else Text("—", style=DIM))
                if st.get("nav_age_s"):
                    t.append(f"  ·  NAV {age(st['nav_age_s'])} old",
                             style=AMBER if st["nav_age_s"] > 120 else DIM)
                t.append("\n")
        _risk_line(t, "daily volume", st.get("volume_usd"), st.get("max_daily_volume_usd"))
        _risk_line(t, "hourly volume", st.get("hour_volume_usd"), st.get("max_hourly_volume_usd"))
        if st.get("unpriced"):
            t.append(f"No USD rate for {', '.join(st['unpriced'])}: counted at par.\n",
                     style=AMBER)


def system_text(snap: "system.Snapshot") -> Table:
    """The System tab's body: the machine, its use, the atjte processes."""
    from rich.console import Group

    def head(title: str) -> Text:
        return Text(title, style=f"bold {GREEN}")

    def use_row(t: Table, label: str, pct, detail: str) -> None:
        t.add_row(label, _bar(pct),
                  right("—" if pct is None else f"{pct:.0f}%", _pct_style(pct) if pct is not None else DIM),
                  Text(detail, style="#9e9e9e"))

    mach = Table.grid(padding=(0, 3))
    mach.add_column(style="#9e9e9e")
    mach.add_column(style="#d4d4d4")
    mach.add_row("Region", snap.host)
    mach.add_row("System", snap.os)
    mach.add_row("Cores", str(snap.cores))
    mach.add_row("Up", age(snap.uptime_s))

    use = Table.grid(padding=(0, 2))
    use.add_column(style="#9e9e9e", min_width=8)
    use.add_column()
    use.add_column(justify="right", min_width=5)
    use.add_column()
    load = ("load " + " · ".join(f"{x:.2f}" for x in snap.load) + " (1 · 5 · 15 min)") if snap.load else ""
    use_row(use, "CPU", snap.cpu_pct, load)
    if snap.mem_total:
        used = snap.mem_used
        use_row(use, "Memory", 100.0 * used / snap.mem_total,
                f"{system.size(used)} of {system.size(snap.mem_total)} · {system.size(snap.mem_avail)} free")
    if snap.swap_total:
        sw_used = snap.swap_total - (snap.swap_free or 0)
        use_row(use, "Swap", 100.0 * sw_used / snap.swap_total,
                f"{system.size(sw_used)} of {system.size(snap.swap_total)}")
    for path, used, total in snap.disks:
        use_row(use, "Disk", 100.0 * used / total if total else None,
                f"{system.size(used)} of {system.size(total)} · {system.size(total - used)} free · {path}")

    procs = Table(box=None, show_edge=False, pad_edge=False, header_style="#9e9e9e",
                  padding=(0, 2))
    procs.add_column("PROCESS", style="#d4d4d4")
    procs.add_column("ROLE", style="#9e9e9e")
    procs.add_column("PID", justify="right", style="#9e9e9e")
    procs.add_column("CPU", justify="right")
    procs.add_column("MEMORY", justify="right", style="#d4d4d4")
    procs.add_column("RUNNING", justify="right", style="#d4d4d4")
    for p in snap.procs:
        cpu = "—" if p.cpu_pct is None else f"{p.cpu_pct:.1f}%"
        procs.add_row(p.name, p.role, str(p.pid),
                      Text(cpu, style=DIM if p.cpu_pct is None else
                           _pct_style(p.cpu_pct / max(1, snap.cores) * 1.0)),
                      system.size(p.rss), age(p.age_s))
    if snap.procs:
        procs.add_section()
        procs.add_row(Text("Total", style="bold"), "", "",
                      Text(f"{sum(p.cpu_pct or 0 for p in snap.procs):.1f}%", style="bold"),
                      Text(system.size(sum(p.rss for p in snap.procs)), style="bold"), "")
    parts = [head("MACHINE"), mach, Text(""), head("USE"), use, Text(""), head("ATJTE PROCESSES")]
    parts.append(procs if snap.procs else Text("none found (only read on Linux)", style=DIM))
    parts.append(Text(""))
    parts.append(Text(f"Read every {SYSTEM_EVERY_S:g} s while this tab is open. CPU of a process: "
                      f"100% = one core of {snap.cores}. Amber from 80% use, red from 90%.",
                      style=DIM))
    return Group(*parts)


class StrategyPanelApp(App):
    TITLE = APP_NAME
    CSS = CSS + import_screen.CSS + FORM_CSS + PICKER_CSS + GW_FORM_CSS
    BINDINGS = [Binding(str(i + 1), f"screen({i})", name, show=False)
                for i, name in enumerate(SCREENS)] + [
        Binding("enter", "open", "open strategy", show=False),
        Binding("escape", "back", "back", show=False),
        Binding("tab", "focus_next", "next pane", show=False),
        Binding("r", "refresh", "refresh", show=False),
    ]
    #: the nav line's tab columns as last drawn (render_nav), for the clicks
    _tab_spans: list[tuple[int, int]] = []

    def __init__(self, ws=None) -> None:
        super().__init__()
        self.ws = ws if ws is not None else workspaces.resolve()
        self.model = Model(self.ws)
        #: the workspace's timezone (re-read with every refresh)
        self.tz = _clock.zone(self.ws)
        self.data: dict = {}
        self.screen_i = 0
        self._busy = threading.Lock()
        self._strategy_keys: list[str] = []
        #: the gateway groups on Main collapsed by a click on their header
        self._collapsed: set[str] = set()
        #: the New gateway row's draft (``gateway_form.new_draft``), or None
        self._gw_draft: Optional[dict] = None
        #: the gateway (``kind/name``) to highlight once the list has it
        self._gw_select: Optional[str] = None
        #: a strategy whose group is opened at the next draw (just added, or
        #: just moved to another gateway by its Settings tab)
        self._follow: Optional[str] = None
        #: load once more when the running load ends (a workspace switch)
        self._load_again = False
        #: the gateway a Delete confirmation is open for
        self._gw_confirm: Optional[Path] = None
        #: Main's right pane: 0 Chart, 1 Settings
        self.right_tab = 0
        #: the right pane shows the highlighted strategy, or an account
        self.right_mode = "strategy"
        self._right_spans: list[tuple[int, int]] = []
        #: per strategy key: its unsaved setting changes {row key: (setting, value)}
        self.pending: dict[str, dict] = {}
        #: per strategy key: its settings file when the first change was made
        self.pending_digest: dict[str, str] = {}
        self._shown_key: Optional[str] = None
        #: build the settings form again at the next draw (after a save / discard)
        self._form_force = False

    # ── layout ───────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(id="nav")
            yield Static(CREDIT, id="credit")
        yield Static(id="strip")
        yield Static(id="error")
        with ContentSwitcher(initial="overview", id="main"):
            with Horizontal(id="overview"):
                # left half: the strategies over the accounts; right half, full
                # height: the highlighted strategy's chart (in the browser
                # version the page draws a Lightweight chart over this pane)
                with Vertical(id="ov-left"):
                    with Vertical(id="ov-strat", classes="pane") as st_:
                        st_.border_title = "Strategies"
                        with Horizontal(id="ov-strat-head", classes="ctl"):
                            yield Static(classes="ctl-spacer")
                            yield Button("New Strategy", id="ov-add", compact=True)
                        yield OptionList(id="ov-add-menu")
                        yield StrategyTable(id="t-strat", cursor_type="row")
                    yield pane(DataTable(id="t-acct", cursor_type="row"),
                               "Accounts", "ov-low")
                with Vertical(id="ov-chart", classes="pane") as oc:
                    oc.border_title = "Overview"
                    yield Static(id="ov-tabs")
                    # the bot's state and Start / Stop / Restart: on every tab
                    with Horizontal(classes="ctl", id="bot-ctl"):
                        yield Static(id="bot-state", classes="ctl-spacer")
                        yield Button("Start", id="bot-start", compact=True)
                        yield Button("Stop", id="bot-stop", compact=True)
                        yield Button("Restart", id="bot-restart", compact=True)
                    # unsaved setting changes: Save / Discard under Start / Stop /
                    # Restart, on every tab (no pop-up on Start or Restart)
                    with Horizontal(classes="ctl", id="bot-save-ctl"):
                        yield Static(id="bot-save-note", classes="ctl-spacer")
                        yield Button("Save", id="bot-save-top", compact=True)
                        yield Button("Discard", id="bot-discard-top", compact=True)
                    yield Static(id="bot-msg")
                    with ContentSwitcher(initial="ov-chart-body", id="ov-right"):
                        yield VerticalScroll(Static(id="ov-chart-text"), id="ov-chart-body")
                        yield VerticalScroll(Static(id="acct-text"), id="ov-account")
                        yield VerticalScroll(Markdown(id="docs-md"), id="ov-docs")
                        with Vertical(id="ov-settings"):
                            yield SettingsForm(id="bot-form")
                            with Horizontal(classes="ctl"):
                                yield Static(id="bot-changes")
                                yield Button("Save changes", id="bot-save", compact=True)
                                yield Button("Discard", id="bot-discard", compact=True)
                            yield Static("CONSOLE", id="bot-log-head")
                            yield VerticalScroll(Static(id="st-logtext"), id="bot-log")
            with Vertical(id="pnl"):
                with Vertical(id="pnl-chart", classes="pane") as ch:
                    ch.border_title = f"Daily realized PnL — last {PNL_DAYS} days"
                    yield Static(id="pnl-cap")
                    yield Sparkline([0], id="pnl-spark")
                    yield Static(f"no realized PnL in the last {PNL_DAYS} days", id="pnl-none")
                with Horizontal():
                    yield pane(DataTable(id="t-days", cursor_type="row"), "By date", "pnl-days")
                    yield pane(DataTable(id="t-tot", cursor_type="row"),
                               f"Totals — {PNL_DAYS} days", "pnl-totals")
            with Horizontal(id="gateways"):
                with Vertical(id="gw-list", classes="pane") as gl:
                    gl.border_title = "Gateways"
                    with Horizontal(classes="ctl"):
                        yield Static(classes="ctl-spacer")
                        yield Button("Add remote", id="gw-remote", compact=True)
                        yield Button("New gateway", id="gw-new", compact=True)
                    with Horizontal(id="gw-remote-row"):
                        yield Input(placeholder="paste the atjgw://… connection string from "
                                                "the gateway host's page", password=True,
                                    id="gw-remote-input")
                        yield Button("Add", id="gw-remote-add", compact=True)
                        yield Button("Cancel", id="gw-remote-cancel", compact=True)
                    yield DataTable(id="t-gw", cursor_type="row")
                with Vertical(id="gw-detail", classes="pane") as gd:
                    gd.border_title = "Detail"
                    with Horizontal(classes="ctl", id="ib-ctl"):
                        yield Static(id="ib-state", classes="ctl-spacer")
                        yield Button("Paper", id="ib-paper", compact=True, classes="-seg")
                        yield Button("Live", id="ib-live", compact=True, classes="-seg")
                        yield Button("Install", id="ib-install", compact=True)
                        yield Button("Start", id="ib-start", compact=True)
                        yield Button("Stop", id="ib-stop", compact=True)
                        yield Button("Restart", id="ib-restart", compact=True)
                    with Horizontal(classes="ctl", id="gw-ctl"):
                        yield Static(id="gw-state", classes="ctl-spacer")
                        yield Button("Start", id="gw-start", compact=True)
                        yield Button("Stop", id="gw-stop", compact=True)
                        # a key pair venue's (Revolut X): shown for it alone
                        yield Button("Generate keys", id="gw-keys", compact=True)
                        yield Button("Copy public key", id="gw-copy", compact=True)
                        # a gateway halted by its own risk limits (atjte.gateways.risk)
                        yield Button("Reset risk halt", id="gw-risk-reset", compact=True,
                                     classes="-danger")
                        yield Button("Delete", id="gw-delete", compact=True)
                    with Vertical(id="gw-confirm", classes="confirm"):
                        yield Static(id="gw-confirm-text")
                        with Horizontal(classes="ctl"):
                            yield Button("Delete", id="gw-delete-go", compact=True,
                                         classes="-danger")
                            yield Button("Cancel", id="gw-delete-cancel", compact=True)
                    yield Static(id="gw-msg")
                    yield VerticalScroll(Static(id="gw-info"), id="gw-scroll")
                    # IB Gateway's screen: the browser page draws it over this
                    with Vertical(id="ib-screen") as ibs:
                        ibs.border_title = "IB Gateway screen"
                        yield Static(id="ib-screen-text")
                    yield GatewayForm(id="gw-form")
                    yield Static("CONSOLE", id="gw-log-head")
                    yield VerticalScroll(Static(id="gw-logtext"), id="gw-log")
            yield import_screen.ImportPane(id="new-strategy")
            with VerticalScroll(id="settings-screen", classes="pane") as se:
                se.border_title = "Settings"
                yield Static(Text("WORKSPACE", style=f"bold {GREEN}"), id="ws-head")
                with Horizontal(id="ws-row"):
                    yield Static("Workspace", id="ws-label")
                    yield FilterSelect(self.workspace_options(), str(self.ws.root),
                                       id="ws-select")
                with Horizontal(id="ws-add-row"):
                    yield Static("New name", id="ws-add-label")
                    yield Input(placeholder="the new workspace's name — Enter",
                                id="ws-path", compact=True, max_length=40)
                    yield Button("Create", id="ws-use", compact=True)
                yield Static(id="ws-note")
                yield Static(id="set-head")
                yield Static(id="font-sizes")
                yield Static(id="set-note")
                yield Static(id="tz-head")
                with Horizontal(id="tz-row"):
                    yield Static("Timezone", id="tz-label")
                    yield FilterSelect(self.timezone_options(), _clock.zone_name(self.ws),
                                       placeholder="type a city to find it", id="tz-select")
                yield Static(id="tz-note")
                yield Static(Text("NOTIFICATIONS", style=f"bold {GREEN}"), id="nt-head")
                for c in notify.CHANNELS:
                    with Horizontal(classes="nt-row", id=f"nt-row-{c}"):
                        yield Static(notify.LABELS[c], classes="nt-label")
                        yield Button("Off", id=f"nt-on-{c}", compact=True)
                        yield Button("critical", id=f"nt-lv-{c}", compact=True,
                                     classes="nt-level")
                        for n in notify.SECRETS[c]:
                            yield Input(placeholder=n, id=f"nt-in-{n}", compact=True,
                                        password=True)
                        yield Button("Test", id=f"nt-test-{c}", compact=True)
                        yield Static(id=f"nt-ok-{c}", classes="nt-ok")
                with Horizontal(id="nt-save-row"):
                    yield Button("Save", id="nt-save", compact=True)
                yield Static(id="nt-note")
            with VerticalScroll(id="system-screen", classes="pane") as sy:
                sy.border_title = "System"
                yield Static(id="sys-body")
            with VerticalScroll(id="about-screen", classes="pane") as ab:
                ab.border_title = "About"
                yield Static(about_text(), id="about")

    def on_mount(self) -> None:
        for table in self.query(DataTable):
            # the highlighted row keeps each cell's own colour
            table.cursor_foreground_priority = "renderable"
        self.query_one("#t-strat", DataTable).add_columns(
            "STRATEGY", "STATUS", "MODE",
            # over the figures, not their currency: each cell ends in " USDC"
            Text("TODAY" + " " * (CCY_W + 1), justify="right"))
        # two lines an account: name and equity, then its figures (dim)
        acct_t = self.query_one("#t-acct", DataTable)
        acct_t.add_columns("ACCOUNT", Text("EQUITY", justify="right"))
        acct_t.show_header = False
        self.query_one("#t-gw", DataTable).add_columns(
            "GATEWAY", "CONNECTOR", "VENUE", "PORT", "NETWORK", "STATUS", "PID", "CLIENTS", "HB")
        self.query_one("#t-days", DataTable).add_columns("DATE", "DAY NET", "CUMULATIVE")
        self.query_one("#t-tot", DataTable).add_columns("STRATEGY", "NET", "DAYS")
        self.query_one("#ws-add-row").display = False
        self.query_one("#gw-remote-row").display = False
        self.render_nav()
        self.render_right_tabs()
        self.query_one("#strip", Static).update(Text("reading the workspace…", style=DIM))
        self.query_one("#t-strat", DataTable).focus()
        self.set_interval(REFRESH_S, self.action_refresh)
        self.set_interval(1.0, self.render_nav)
        self.set_interval(SYSTEM_EVERY_S, self.render_system)
        self.set_interval(0.5, self.sync_chart)
        self.set_interval(0.5, self.sync_ibgw)
        if WEB:
            self.set_interval(2.0, self.exit_if_server_gone)
        self.call_after_refresh(self.place_add_button)
        self.action_refresh()

    def on_descendant_focus(self, event) -> None:
        w = event.widget
        wid = getattr(w, "id", None)
        if wid == "t-acct":
            self.show_account(self.highlighted_account())
        elif wid == "t-strat" and self.right_mode == "account":
            self.show_right_tab(self.right_tab)

    def on_resize(self, _event) -> None:
        self.render_nav()
        self.call_after_refresh(self.place_add_button)

    def place_add_button(self) -> None:
        """The New Strategy menu under the button's right end."""
        pane_ = self.query_one("#ov-strat")
        menu = self.query_one("#ov-add-menu")
        mx = max(0, pane_.content_size.width - int(menu.styles.width.value))   # shown or not
        if menu.styles.offset.x.value != mx:
            menu.styles.offset = (mx, 0)

    # ── "New Strategy": a menu of the workspace's strategies ─────────
    ADD_IMPORT = "import"

    ADD_BACK = "back"
    ADD_DEFAULTS = "defaults"

    def toggle_add_menu(self) -> None:
        menu = self.query_one("#ov-add-menu", OptionList)
        if menu.has_class("-open"):
            self.close_add_menu()
            return
        self.fill_add_menu(None)

    def fill_add_menu(self, level: Optional[Path]) -> None:
        """The menu's first level (*level* None): the templates — one with
        presets opens its own level (▸), one without is added at once —
        then Import. A template's level: Defaults, then its presets."""
        menu = self.query_one("#ov-add-menu", OptionList)
        root = import_screen.packages_root(self.ws)
        favs = set(prefs.favorites(self.ws))
        found = import_screen.favorites_first(
            [e for e in import_screen.entries(self.ws, root) if not e.broken], favs)
        self._add_paths: dict[str, Path] = {}
        self._add_levels: dict[str, Path] = {}
        self._add_presets: dict[str, tuple[Path, presets.Preset]] = {}
        self._add_level = level
        opts: list = []
        entry = next((e for e in found if e.path == level), None) if level else None
        if entry is not None:
            opts.append(Option(Text("‹ All templates", style=DIM), id=self.ADD_BACK))
            opts.append(None)
            opts.append(Option(Text(entry.label, style=f"bold {GREEN}"), disabled=True))
            self._add_paths[self.ADD_DEFAULTS] = entry.path
            opts.append(Option(Text("◆ Defaults", style="bold").append(
                "   every input at its default", style=DIM), id=self.ADD_DEFAULTS))
            for pr in presets.list_presets(self.ws, entry.package.name):
                pid = f"s{len(self._add_presets)}"
                self._add_presets[pid] = (entry.path, pr)
                line = Text("↳ " + pr.name)
                line.append(f"   {pr.market_text}", style=DIM)
                opts.append(Option(line, id=pid))
        else:
            self._add_level = None
            for rows in ([e for e in found],):
                if not rows:
                    continue
                opts.append(Option(Text("TEMPLATES", style=f"bold {GREEN}"), disabled=True))
                for e in rows:
                    n_pre = len(presets.list_presets(self.ws, e.package.name)) \
                        if e.package is not None else 0
                    line = Text("★ ", style=f"bold {AMBER}") if import_screen.is_fav(e, favs) \
                        else Text("◆ ")
                    line.append(e.label)
                    if n_pre:
                        oid = f"t{len(self._add_levels)}"
                        self._add_levels[oid] = e.path
                        line.append(f"   ▸ {n_pre} saved strateg{'ies' if n_pre > 1 else 'y'}",
                                    style=GREEN)
                    else:
                        oid = f"p{len(self._add_paths)}"
                        self._add_paths[oid] = e.path
                    if e.users:
                        line.append(f"   {e.users} on Main", style=DIM)
                    elif e.package is None:
                        line.append("   .zip", style=DIM)
                    if e.package is not None and not e.state.startswith("installed") \
                            or "other code" in e.state:
                        # picking it installs this code: say which, before
                        try:
                            h = ct.code_hash(e.path)[:12]
                        except OSError:
                            h = "?"
                        line.append(f"   {'new' if e.state == 'new' else 'changed'} code {h}",
                                    style=AMBER)
                    opts.append(Option(line, id=oid))
            if opts:
                opts.append(None)
            opts.append(Option(Text("+ Import from a folder or .zip…", style=f"bold {GREEN}"),
                               id=self.ADD_IMPORT))
        menu.clear_options()
        menu.add_options(opts)
        menu.border_title = " Add a strategy "
        menu.add_class("-open")
        first = next((i for i, o in enumerate(opts) if o is not None and not o.disabled
                      and o.id != self.ADD_BACK), 0)
        menu.highlighted = first
        menu.focus()
        self.call_after_refresh(self.place_add_button)

    def close_add_menu(self) -> None:
        menu = self.query_one("#ov-add-menu", OptionList)
        if menu.has_class("-open"):
            menu.remove_class("-open")
            if self.focused is menu:
                self.query_one("#t-strat", DataTable).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "ov-add-menu":
            return
        event.stop()
        oid = event.option.id or ""
        if oid == self.ADD_BACK:
            self.fill_add_menu(None)
            return
        if oid in getattr(self, "_add_levels", {}):
            self.fill_add_menu(self._add_levels[oid])
            return
        self.close_add_menu()
        pane_ = self.query_one("#new-strategy", import_screen.ImportPane)
        if oid == self.ADD_IMPORT:
            self.show_new_strategy()
            pane_.add_package()
        elif oid in getattr(self, "_add_paths", {}):
            self.add_package(self._add_paths[oid])
        elif oid in getattr(self, "_add_presets", {}):
            self.add_preset(*self._add_presets[oid])

    # ── New Strategy → a package: its row added at once ─────────────────────
    def add_package(self, path: Path) -> None:
        """Add the package as a strategy at once (off the loop: it installs
        the code), UNASSIGNED — no gateway, no symbol — in DRY RUN; its
        Settings tab then picks the gateway, the symbol and the rest."""
        def add() -> None:
            try:
                dest = importer.add(self.ws, path)
            except Exception as e:                           # noqa: BLE001
                self.call_from_thread(self.notify, str(e), title="Cannot add this strategy",
                                      severity="error", timeout=12)
                return
            self.call_from_thread(self._added, f"{dest.parent.parent.name}/{dest.name}")
        self.run_worker(add, thread=True, group="add")

    def add_preset(self, path: Path, preset: "presets.Preset") -> None:
        """Add the package as a strategy with *preset*'s settings, in DRY
        RUN, through the one gateway that can take its market (else under
        Unassigned with the symbol filled in)."""
        def add() -> None:
            try:
                dest, notes = importer.add_preset(self.ws, path, preset)
            except Exception as e:                           # noqa: BLE001
                self.call_from_thread(self.notify, str(e), title="Cannot add this strategy",
                                      severity="error", timeout=12)
                return
            self.call_from_thread(self._added, f"{dest.parent.parent.name}/{dest.name}",
                                  notes)
        self.run_worker(add, thread=True, group="add")

    def _added(self, key: str, notes: Optional[list[str]] = None) -> None:
        self.model.pnl_now = True
        if notes is None:
            self.notify(f"Added as {key}, in DRY RUN, under Unassigned. Pick its GATEWAY "
                        f"and SYMBOL on its Settings tab.", title="Strategy added", timeout=8)
        else:
            self.notify(f"Added as {key}, in DRY RUN, " + "\n".join(notes),
                        title="Saved strategy added", timeout=12)
        # highlighted (Settings tab open) once the reload lists it
        self._open_when_listed = key
        self._follow = key
        self.action_refresh()

    def on_descendant_blur(self, event) -> None:
        if getattr(event.widget, "id", None) == "ov-add-menu":
            self.call_after_refresh(self._add_menu_left)

    def _add_menu_left(self) -> None:
        if self.focused is None or getattr(self.focused, "id", None) != "ov-add-menu":
            self.query_one("#ov-add-menu").remove_class("-open")

    @property
    def main_shown(self) -> bool:
        """The main screen is the one on top (no dialog open): everything
        that draws on it or switches its tabs waits for that."""
        return bool(self.screen_stack) and self.screen is self.screen_stack[0]

    # ── loading ──────────────────────────────────────────────────────────────
    def action_refresh(self) -> None:
        if self._busy.locked():
            return
        self.run_worker(self._load, thread=True, group="load")

    def _load(self) -> None:
        if not self._busy.acquire(blocking=False):
            return
        try:
            out = self.model.refresh()
            self.call_from_thread(self.render_all, out, None)
        except Exception:                                    # noqa: BLE001
            self.call_from_thread(self.render_all, None, "".join(
                traceback.format_exc().strip().splitlines(True)[-4:]))
        finally:
            self._busy.release()
        if self._load_again:
            # a workspace switch came while this load read the old one
            self._load_again = False
            try:
                self.call_from_thread(self.action_refresh)
            except RuntimeError:                             # the app is closing
                pass

    # ── the top line ─────────────────────────────────────────────────────────
    @staticmethod
    def nav_labels(screen_i: int, compact: bool) -> list[tuple[str, str]]:
        """The tabs as ``(label, separator after it)``: padded and touching,
        or COMPACT for a narrow window (only the selected one padded)."""
        if not compact:
            return [(f" {i + 1} {name} ", "") for i, name in enumerate(SCREENS)]
        return [(f" {i + 1} {name} " if i == screen_i else f"{i + 1} {name}",
                 "" if i == len(SCREENS) - 1 else " ") for i, name in enumerate(SCREENS)]

    def render_nav(self) -> None:
        if not self.main_shown:
            return
        try:
            nav = self.query_one("#nav", Static)
        except NoMatches:                 # a screen swap or shutdown in progress
            return
        head = apps.title("panel") + "  "        # the dropdown: Strategy Panel | Backtester
        labels = self.nav_labels(self.screen_i, compact=False)
        if len(head) + sum(len(a) + len(b) for a, b in labels) > nav.content_size.width > 0:
            labels = self.nav_labels(self.screen_i, compact=True)
        t = Text()
        t.append(head, style=f"bold {GREEN}")
        spans = []
        for i, (label, sep) in enumerate(labels):
            start = t.cell_len
            t.append(label, style=f"bold {GREEN} on #11463a" if i == self.screen_i else "#b3b3b3")
            spans.append((start, t.cell_len))
            t.append(sep)
        self._tab_spans = spans
        # the workspace's timezone (atjte.clock: the bots' risk day too)
        clock = "   " + _clock.now(self.tz).strftime("%H:%M:%S") + " " + _clock.label(self.tz)
        if t.cell_len + len(clock) <= nav.content_size.width:
            t.append(clock, style=DIM)
        nav.update(t)

    def nav_tab_at(self, x: int) -> Optional[int]:
        for i, (start, end) in enumerate(self._tab_spans):
            if start <= x < end:
                return i
        return None

    @staticmethod
    def font_size_at(x: int) -> Optional[int]:
        pos = 0
        for size in prefs.FONT_SIZES:
            width = len(f" {size} ")
            if pos <= x < pos + width:
                return size
            pos += width + 1
        return None

    def on_click(self, event) -> None:
        # by column, not @click links: a link is painted in Textual's link
        # colour, which hid the selected tab's highlight
        wid = getattr(event.widget, "id", None)
        if wid not in ("nav", "font-sizes", "ov-tabs"):
            return
        offset = event.get_content_offset(event.widget)
        if offset is None:
            return
        if wid == "nav":
            if apps.has_switcher() and offset.x < len(apps.title("panel")):
                apps.open_switcher(self, "panel")
                return
            i = self.nav_tab_at(offset.x)
            if i is not None:
                self.action_screen(i)
        elif wid == "ov-tabs":
            i = next((n for n, (a, b) in enumerate(self._right_spans) if a <= offset.x < b),
                     None)
            if i is not None and (i != self.right_tab or self.right_mode == "account"):
                self.show_right_tab(i)
        else:
            size = self.font_size_at(offset.x)
            if size is not None:
                self.choose_font_size(size)

    def exit_if_server_gone(self) -> None:
        """In a browser tab the web server feeds this process's stdin; a
        server that died closes it and ends Textual's input thread. Nothing
        can reach this session any more: exit."""
        thread = getattr(self._driver, "_key_thread", None)
        if thread is not None and thread.ident is not None and not thread.is_alive():
            self.exit()

    # ── rendering ────────────────────────────────────────────────────────────
    def render_all(self, out: Optional[dict], error: Optional[str]) -> None:
        if not self.is_running or not self.main_shown or not self.query("#error"):
            return                       # a dialog is open: the next refresh draws
        if out is not None and out.get("root") != self.ws.root:
            return                       # read before a workspace switch
        if out is not None:
            self.tz = out.get("tz", self.tz)
        err = self.query_one("#error", Static)
        if error:
            err.display = True
            err.update(error)
            return
        err.display = False
        self.data = out
        for part in (self.render_strip, self.render_overview, self.render_gateways,
                     self.render_pnl, self.render_bot, self.render_account):
            try:
                part()
            except Exception:                                # noqa: BLE001
                err.display = True
                err.update(part.__name__ + ": " + "".join(
                    traceback.format_exc().strip().splitlines(True)[-3:]))

    @staticmethod
    def fill(table: DataTable, rows: list) -> None:
        """Put ``rows`` (``[(key, cells)]``) in the table without moving the
        reader: unchanged rows are not redrawn, changed ones keep the cursor
        row and the scroll position."""
        def cell(c):
            # rich's Text == ignores the style: a colour change must count
            return (c.plain, str(c.style), tuple(c.spans)) if isinstance(c, Text) else c
        stamp = [(row[0], tuple(map(cell, row[1])), row[2] if len(row) > 2 else 1)
                 for row in rows]
        if getattr(table, "_panel_stamp", None) == stamp:
            return
        table._panel_stamp = stamp
        row, x, y = table.cursor_row, table.scroll_x, table.scroll_y
        table.clear()
        for item in rows:
            # (key, cells) or (key, cells, height): a row of several lines
            table.add_row(*item[1], key=item[0], height=item[2] if len(item) > 2 else 1)
        if rows:
            table.move_cursor(row=min(max(row, 0), len(rows) - 1), animate=False, scroll=False)
        table.scroll_to(x, y, animate=False, immediate=True)

    def render_strip(self) -> None:
        d = self.data
        totals = [r for r in d["accounts"] if r.get("total")]
        sts = d["status"].values()
        gws = d["gateways"]
        t = Text()
        t.append("equity ", style=DIM)
        if not totals:
            t.append("—", style="bold")
        for i, r in enumerate(totals):
            if i:
                t.append("  +  ", style=DIM)
            t.append(num(r.get("equity")), style="bold").append(f" {r['ccy']}", style=DIM)
        t.append("   unrealized ", style=DIM)
        for i, r in enumerate(totals or [{}]):
            if i:
                t.append(" ")
            t.append_text(signed(r.get("upnl")))
        t.append("   │   ", style=DIM)
        t.append("bots ", style=DIM).append(f"{sum(1 for s in sts if s['running'])}/{len(d['status'])}")
        t.append("   gateways ", style=DIM).append(
            f"{sum(1 for g in gws if g.running)}/{len(gws)}")
        # the workspace is changed on the Settings tab, not here
        t.append("   │   workspace ", style=DIM).append(self.ws.root.name, style="bold")
        t.append(f"   {d['took_s']:.1f}s", style=DIM)
        self.query_one("#strip", Static).update(t)

    def render_overview(self) -> None:
        d = self.data
        rows = []
        # grouped by gateway: a header row per gateway, its strategies under
        # it; last, UNASSIGNED — a strategy whose gateway or symbol is not set
        # yet (New Strategy adds one so), or whose gateway is gone
        by_gw = d.get("strategy_gateway") or {}
        gws = {g.name: g for g in d["gateways"]}
        groups: dict[str, list] = {}
        for key, s in d["strategies"].items():
            group = (by_gw.get(key) or "") if s.assigned else ""
            groups.setdefault(group, []).append(key)
            if key == self._follow:
                self._collapsed.discard(group)
                self._follow = None
        order = sorted(groups, key=lambda n: (n == "", n.lower()))
        for name in order:
            g = gws.get(name)
            shut = name in self._collapsed
            head = Text(("▸ " if shut else "▾ ") + (name or "Unassigned"),
                        style=f"bold {GREEN if name else AMBER}")
            gstate = Text("")
            if g is not None:
                gstate = Text("● RUNNING", style=GREEN) if g.running else                     Text("○ STOPPED", style=DIM)
            n = len(groups[name])
            head.append(f"  {n} strateg{'y' if n == 1 else 'ies'}", style=DIM)
            rows.append((GW_ROW + name, [head, gstate, "", ""]))
            if not shut:
                for key in groups[name]:
                    rows.append(self._strategy_row(d, key))
        table = self.query_one("#t-strat", DataTable)
        was = self.highlighted_strategy()
        self._strategy_keys = [k for k, _ in rows]
        self.fill(table, rows)
        if was in self._strategy_keys and table.cursor_row != self._strategy_keys.index(was):
            # rows came or went above it (a group collapsed, a strategy added):
            # the cursor stays on the same strategy
            table.move_cursor(row=self._strategy_keys.index(was), animate=False)
        self._skip_header(table)
        self._render_overview_rest(d)

    # ── a strategy's menu: rename, remove ────────────────────────────────────
    def strategy_command(self, key: str, what: str,
                         at: tuple[int, int] = (4, 4)) -> None:
        """A right-click menu's pick (or F2 / Delete) on strategy *key*; *at* =
        where that menu was, for Remove's question (asked in a menu there, no
        window over the page: the user's wish, 2026-12-11)."""
        s = (self.data or {}).get("strategies", {}).get(key)
        if s is None:
            return
        proj = s.dir.parent.parent
        if self.pending.get(key):
            self.notify(f"{proj.name} has unsaved settings: save or discard them first.",
                        severity="warning")
            return
        if what == "preset":
            self.save_preset(s)
            return
        if what == "rename":                     # the name Main shows: a running bot keeps on
            def named(name: Optional[str]) -> None:
                if name is None:
                    return
                try:
                    data.set_display_name(proj, name)
                except OSError as e:
                    self.notify(f"Cannot rename: {e}", severity="error")
                    return
                self.notify(f"Renamed to {name.strip() or s.type_label}.")
                self.action_refresh()
            ask(self, TextScreen(
                "Rename strategy", f"The name shown for it (empty: its template's, "
                f"{s.type_label}). Its project folder stays {proj.name}.",
                s.label, "Rename",
                lambda n: f"at most {data.MAX_NAME} characters" if len(n.strip()) > data.MAX_NAME
                else None), named)
            return
        if what == "duplicate":
            try:
                dest = importer.duplicate_project(self.ws, proj)
            except ValueError as e:
                self.notify(str(e), title="Cannot duplicate", severity="error")
                return
            self.notify(f"{proj.name} duplicated as {dest.parent.parent.name}: the same "
                        f"settings, in DRY RUN, under Unassigned (pick its GATEWAY and "
                        f"SYMBOL on its Settings tab).", title="Strategy duplicated", timeout=8)
            self._follow = f"{dest.parent.parent.name}/{dest.name}"
            self._open_when_listed = self._follow
            self.action_refresh()
            return
        if data.status(s)["running"]:
            self.notify(f"{proj.name}'s bot is running: stop it first.", severity="warning")
            return
        if what == "folder":
            def check(name: str) -> Optional[str]:
                return None if name == proj.name else importer.name_error(self.ws, name)

            def renamed(name: Optional[str]) -> None:
                if not name or name == proj.name:
                    return
                try:
                    dest = importer.rename_project(self.ws, proj, name)
                except ValueError as e:
                    self.notify(str(e), severity="error")
                    return
                self._follow = f"{dest.name}/{s.dir.name}"
                self._open_when_listed = None
                self.notify(f"Renamed {proj.name} to {dest.name}.")
                self.action_refresh()
            ask(self, TextScreen(
                f"Rename {proj.name}", "The project's new name (its folder under "
                "strategies/; its settings, state and report move with it).",
                proj.name, "Rename", check), renamed)
        elif what == "remove":
            def removed(choice: Optional[str]) -> None:
                if choice != "remove":
                    return
                if data.status(s)["running"]:
                    self.notify(f"{proj.name}'s bot is running: stop it first.",
                                severity="warning")
                    return
                try:
                    dest = importer.remove_project(self.ws, proj)
                except ValueError as e:
                    self.notify(str(e), severity="error")
                    return
                self.notify(f"Removed {proj.name}: moved to {dest}.")
                self.action_refresh()
            open_menu(self.screen, [
                (None, Text(f"Remove {proj.name}?", style=f"bold {AMBER}")),
                (None, Text("moved to archive/, nothing erased", style=DIM)),
                ("remove", Text("Yes, remove", style=f"bold {RED}")),
                ("cancel", "Cancel")], at, removed, highlight="cancel")

    def save_preset(self, s: data.Strategy) -> None:
        """The strategy's settings (and its market) saved as a preset of its
        template — a name asked, a taken one replaced only on confirmation."""
        if s.manifest is None:
            self.notify(f"{s.project}: its template is not installed.", severity="error")
            return
        tpl = s.manifest.name

        def write(name: str, replace: bool) -> None:
            try:
                p = importer.save_preset(self.ws, s.project_dir, name, replace=replace)
            except ValueError as e:
                self.notify(str(e), title="Cannot save the strategy", severity="error")
                return
            self.notify(f"{tpl} ▸ {p.name}: {len(p.inputs)} settings, {p.market_text}. "
                        f"Strategies lists it.", title="Strategy saved")

        def named(name: Optional[str]) -> None:
            if not name:
                return
            if presets.preset_path(self.ws, tpl, name).exists():
                ask(self, ConfirmScreen(
                    f"Replace the saved strategy {name}?",
                    f"{tpl} already has a saved strategy named {name}. Ones on Main made from it "
                    f"keep their settings either way.",
                    [("cancel", "Cancel", False), ("replace", "Replace", True)]),
                    lambda c: write(name, True) if c == "replace" else None)
                return
            write(name, False)
        ask(self, TextScreen(
            f"Save {s.project}",
            f"Saved to Templates → Strategies ({s.type_label}): its settings and its market "
            f"({s.market if s.symbol else 'none'}), never its gateway, account or run "
            f"mode. New Strategy offers it under the template.",
            presets.slugify(s.project) or tpl, "Save", presets.name_error), named)

    def toggle_group(self, name: str) -> None:
        """A gateway's header row clicked: its strategies hidden / shown."""
        self._collapsed ^= {name}
        if self.data:
            self.render_overview()

    def _strategy_row(self, d: dict, key: str) -> tuple:
        """One strategy's row (indented under its gateway)."""
        s = d["strategies"][key]
        st = d["status"][key]
        mode = Text("LIVE", style=f"bold {GREEN}") if st["live"] else Text("DRY", style=AMBER)
        # today: the ACCOUNT's NAV change net of transfers where its gateway
        # keeps one and this is the account's only live bot (the whole account,
        # in its NAV currency); else the bot's
        # risk day figure, only while that day is today (a bot stopped
        # yesterday still has yesterday's in its last heartbeat)
        # every row ends in its currency, padded to one width, so the
        # figures line up (USD beside USDC, a bot's beside an account's)
        nav = st.get("nav_today")
        if nav is not None:
            today, cur = signed(nav["pnl"]), str(nav["currency"] or "")
        else:
            today = signed(st.get("day_pnl") if st.get("day") == _clock.day_key(tz=self.tz) else None)
            cur = quote_ccy(s.symbol)
        today.append(" " + cur.ljust(CCY_W)[:CCY_W], style=DIM)
        name = Text("  " + s.label, style="bold")
        if not st.get("running"):                  # a stopped bot's row: all grey
            name.style = DIM
            mode.style = DIM
            today.style = DIM
        return (key, [name, status_text(st), mode, today])

    def _skip_header(self, table: DataTable, step: int = 1) -> None:
        """A gateway's header row is not a strategy: the cursor moves off it
        (in the direction it travelled, else the other way)."""
        keys = self._strategy_keys
        i = table.cursor_row
        if not keys or not (0 <= i < len(keys)) or not keys[i].startswith(GW_ROW):
            return
        for j in list(range(i + step, len(keys) if step > 0 else -1, step)) +                 list(range(i - step, -1 if step > 0 else len(keys), -step)):
            if not keys[j].startswith(GW_ROW):
                table.move_cursor(row=j, animate=False)
                return

    def _render_overview_rest(self, d: dict) -> None:
        self.render_chart_text()
        added = getattr(self, "_open_when_listed", None)
        if added and added in self._strategy_keys:
            self._open_when_listed = None
            self.call_after_refresh(self.open_strategy, added)
        acct = []
        for i, r in enumerate(d["accounts"]):
            if r.get("total"):
                eq = Text(justify="right")
                eq.append(("≈ " if r.get("unpriced") else "") + num(r.get("equity")), style="bold")
                eq.append(f" {r.get('ccy') or ''}", style="#b3b3b3")
                acct.append((f"total{i}", [Text("Total", style="bold"), eq]))
                continue
            acct.append(("acct:" + str(r.get("key") or r["name"]), self.account_cells(r), 2))
        if not acct:
            acct.append(("none", [Text("no running gateway publishes an account", style=DIM), ""]))
        table = self.query_one("#t-acct", DataTable)
        first_total = next((i for i, r in enumerate(d["accounts"]) if r.get("total")), None)
        if first_total:
            acct.insert(first_total, ("sep", self.rule_row(table, acct)))
        self.fill(table, acct)

    @staticmethod
    def account_cells(r: dict) -> list:
        """An account's two lines: ``● name`` and its equity, then free · in
        orders (spot) or margin · uPnL · orders · positions, dim."""
        stale = r.get("t") is not None and time.time() - float(r["t"]) > ACCOUNT_STALE_S
        errs = r.get("errors") or []
        name = Text()
        name.append("● ", style=AMBER if (stale or errs) else GREEN)
        name.append(str(r.get("name") or "—"), style="bold")
        name.append("\n  ")
        bits = [("free ", num(r.get("free")))]
        if r.get("spot"):
            if r.get("in_orders"):
                bits.append(("in orders ", num(r.get("in_orders"))))
        elif r.get("used"):
            bits.append(("margin ", num(r.get("used"))))
        for j, (k, v) in enumerate(bits):
            name.append(("" if j == 0 else " · ") + k, style=DIM)
            name.append(v, style="#b3b3b3")
        if r.get("upnl") is not None:
            name.append(" · uPnL ", style=DIM)
            name.append_text(signed(r.get("upnl")))
        n_ord, n_pos = r.get("orders"), r.get("positions")
        if n_ord:
            name.append(f" · {n_ord} order{'' if n_ord == 1 else 's'}", style=DIM)
        if n_pos:
            name.append(f" · {n_pos} position{'' if n_pos == 1 else 's'}", style=DIM)
        elif n_pos is not None and not r.get("spot"):
            name.append(" · flat", style=DIM)
        if errs:
            name.append(" · read errors: " + ", ".join(errs), style=AMBER)
        elif stale:
            name.append(" · stale", style=AMBER)
        eq = Text(justify="right")
        eq.append(("≈ " if r.get("unpriced") else "") + num(r.get("equity")), style="bold")
        eq.append(f" {r.get('ccy') or ''}", style="#b3b3b3")
        eq.append("\n")
        return [name, eq]

    @staticmethod
    def rule_row(table: DataTable, rows: list) -> list:
        """A separator row: a ─ rule as wide as each column is drawn, so it
        widens nothing."""
        def width(c) -> int:
            t = c if isinstance(c, Text) else Text(str(c))
            return max((Text(line).cell_len for line in t.plain.split("\n")), default=0)

        cells = []
        for j, col in enumerate(table.columns.values()):
            # the column as drawn (a DataTable keeps a width after clear()), or
            # what this fill puts in it
            w = max([col.content_width, col.label.cell_len]
                    + [width(row[1][j]) for row in rows if j < len(row[1])])
            cells.append(Text("─" * w, style=DIM))
        return cells

    def render_gateways(self) -> None:
        rows = []
        for g in self.data["gateways"]:
            if g.error:
                stat = Text("✕ " + g.error, style=RED)
            elif g.remote is not None and not g.running and g.remote.get("error"):
                stat = Text("○ UNREACHABLE", style=AMBER)
            elif g.running and gateway_ctl.risk_halted(g):
                stat = Text("● RISK HALT", style=f"bold {RED}")
            else:
                stat = Text("● RUNNING", style=GREEN) if g.running else Text("○ STOPPED", style=DIM)
            rows.append((f"{'remote' if g.remote is not None else g.kind}/{g.dir.name}", [
                g.name, f"{g.kind} ↗ {g.remote['host']}" if g.remote is not None else g.kind, data.venue_label(g.exchange) if g.exchange else "—",
                right(g.port or "—"), g.network or "—", stat,
                right(g.state.get("pid") if g.running else "—", DIM),
                right(g.clients if g.clients is not None else "—"),
                right(age(g.state_age_s), DIM)]))
        ib = self.data.get("ibgw")
        if ib is not None:
            word, style = ibgw_word(ib)
            rows.append((GW_IBGW, [
                "IB Gateway", "ibkr app", "Interactive Brokers",
                right(ib["api_port"] if ib.get("installed") else "—"),
                ib.get("mode") or "—", Text(word, style=style), "—", "—", "—"]))
        d = self._gw_draft
        if d is not None:
            rows.append((GW_DRAFT, [
                Text("＋ " + (d["name"].strip() or "new gateway"), style=f"bold {AMBER}"),
                d["kind"], "—", "—", "—", Text("not created", style=AMBER), "—", "—", "—"]))
        table = self.query_one("#t-gw", DataTable)
        self.fill(table, rows)
        if self._gw_select:
            i = next((j for j, (k, _c) in enumerate(rows) if k == self._gw_select), None)
            if i is not None:
                self._gw_select = None
                table.move_cursor(row=i)
        self.render_gateway_detail()

    def on_gateway_form_created(self, event: GatewayForm.Created) -> None:
        self._gw_draft = None
        self._gw_select = f"{event.folder.parent.name}/{event.folder.name}"
        self.gateway_message(event.text, GREEN)
        self.action_refresh()
        self.query_one("#t-gw", DataTable).focus()

    def on_gateway_form_dropped(self, event: GatewayForm.Dropped) -> None:
        self._gw_draft = None
        self.render_gateways()
        self.query_one("#t-gw", DataTable).focus()

    def new_gateway(self) -> None:
        """New gateway: a draft row at the end of the list (the one already
        there, if any), highlighted, its settings on the Detail pane."""
        if self._gw_draft is None:
            self._gw_draft = new_draft()
        self.render_gateways()
        table = self.query_one("#t-gw", DataTable)
        table.move_cursor(row=self.draft_row())            # the last row
        self.render_gateway_detail()
        self.call_after_refresh(lambda: self.query_one("#gf-kind").focus())

    def draft_row(self) -> int:
        """The New gateway draft's row: last, after the IB Gateway row."""
        return len((self.data or {}).get("gateways") or []) + (self.ibgw_row() is not None)

    def ibgw_row(self) -> Optional[int]:
        """The IB Gateway row's index in the list (None: not listed)."""
        if not self.data or self.data.get("ibgw") is None:
            return None
        return len(self.data.get("gateways") or [])

    def ibgw_selected(self) -> bool:
        i = self.ibgw_row()
        return i is not None and self.query_one("#t-gw", DataTable).cursor_row == i

    def ibgw_layout(self, on: bool) -> None:
        """The Detail pane for IB Gateway (its controls and screen) or for a
        gateway of the workspace (its own)."""
        self.query_one("#ib-ctl").display = on
        self.query_one("#gw-ctl").display = not on
        if on:
            self.query_one("#gw-confirm").display = False
            self._gw_confirm = None

    def render_gateway_detail(self) -> None:
        table = self.query_one("#t-gw", DataTable)
        gws = self.data.get("gateways") or []
        form = self.query_one("#gw-form", GatewayForm)
        if self.ibgw_selected():
            if form.pending and form.g is not None:
                self.ask_save_gateway(form)
                return
            self.render_ibgw_detail()
            return
        self.ibgw_layout(False)
        self.query_one("#ib-screen").display = False
        if self._gw_draft is not None and table.cursor_row == self.draft_row():
            if form.pending and form.g is not None:
                self.ask_save_gateway(form)
                return
            self.gateway_buttons(None)
            self.query_one("#gw-info", Static).update(Text("New gateway", style=f"bold {AMBER}"))
            self.query_one("#gw-logtext", Static).update("")
            self._gw_log_shown = None
            form.load_new(self.ws, self._gw_draft)
            return
        if not gws or table.cursor_row < 0 or table.cursor_row >= len(gws):
            self.query_one("#gw-info", Static).update(
                Text("No gateway in this workspace yet: New gateway sets one up.",
                     style=DIM))
            self.query_one("#gw-logtext", Static).update("")
            self._gw_log_shown = None
            self.query_one("#gw-form", GatewayForm).load(self.ws, None)
            self.gateway_buttons(None)
            return
        g = gws[table.cursor_row]
        if form.pending and form.g is not None and form.g.dir != g.dir:
            self.ask_save_gateway(form)               # the form keeps the old one meanwhile
        else:
            form.load(self.ws, g)
        self.gateway_buttons(g)
        t = Text()
        t.append(g.name + "\n", style=f"bold {GREEN}")
        t.append(f"{g.kind}  ·  {g.dir}\n\n", style=DIM)

        def kv(k, v, style=""):
            t.append(f"{k:<12}", style=DIM)
            t.append(f"{v}\n", style=style)
        state = gateway_ctl.state(g)
        kv("status", state, GREEN if state == "running" else AMBER if state in (
            "starting", "stopping") else DIM)
        if g.remote is not None:
            kv("host", f"{g.remote['host']}:{g.port}  (remote, over Tailscale)")
            kv("its page", f"http://{g.remote['host']}:{g.remote['status_port']}/")
            if g.remote.get("source") and g.remote["source"] != g.name:
                kv("there", g.remote["source"])
            if g.remote.get("error") and not g.running:
                kv("unreachable", g.remote["error"], AMBER)
        else:
            kv("port", g.port or "—")
            if g.host != "127.0.0.1":
                kv("listens on", f"{g.host} (the tailnet)")
        kv("network", g.network or "—")
        if g.accounts:
            kv("accounts", ", ".join(g.accounts))
        if g.error:
            kv("error", g.error, RED)
        kp = self.gateway_keypair(g)
        if kp is not None:
            t.append(f"\nKEY PAIR  {kp['algorithm']}\n", style=f"bold {DIM}")
            if kp["error"]:
                t.append(f"{kp['name']} in gateway.env: {kp['error']}. Generate keys makes "
                         f"a new one.\n", style=RED)
            elif kp["public"]:
                t.append("The public key: copy it to the venue where its API key is made, "
                         "then save that API key below. The private key stays in this "
                         "gateway's gateway.env.\n", style=DIM)
                t.append(kp["public"], style=GREEN)
            else:
                t.append("None yet: Generate keys makes one. The venue's API key is made from "
                         "its public key, shown here; the private key stays in this "
                         "gateway's gateway.env.\n", style=AMBER)
        risk_text(t, gateway_ctl.risk_of(g), g.running)
        for a in (g.accounts_doc or {}).get("accounts") or []:
            t.append(f"\nACCOUNT {a.get('account')}\n", style=f"bold {DIM}")
            kv("equity", num(a.get("equity")))
            for b in (a.get("balances") or [])[:4]:
                kv(str(b.get("currency") or ""), num(b.get("total")))
            for p in (a.get("positions") or [])[:8]:
                kv(str(p.get("symbol")), f"{p.get('side')} {p.get('size')} @ {p.get('entry')}"
                   f"  upnl {num(p.get('upnl'))}")
            if a.get("errors"):
                kv("errors", ", ".join(sorted(a["errors"])), AMBER)
        self.query_one("#gw-info", Static).update(t)
        log = g.log_tail(GW_LOG_LINES)
        if (g.dir, log) != getattr(self, "_gw_log_shown", None):       # redrawn when it changed
            self._gw_log_shown = (g.dir, log)
            self.query_one("#gw-logtext", Static).update(
                Text(log) if log else Text("no output yet: the gateway has not run", style=DIM))
        box = self.query_one("#gw-log", VerticalScroll)
        if box.scroll_y >= box.max_scroll_y - 1 or getattr(self, "_gw_log_of", None) != g.name:
            self._gw_log_of = g.name
            box.call_after_refresh(box.scroll_end, animate=False)

    # ── IB Gateway on this server (atjte.panel.ibgw) ─────────────────────────
    def render_ibgw_detail(self) -> None:
        st = (self.data or {}).get("ibgw") or {}
        self.ibgw_layout(True)
        self.query_one("#gw-form", GatewayForm).load(self.ws, None)
        ok, inst, busy = bool(st.get("supported")), bool(st.get("installed")), \
            bool(st.get("installing"))
        running = st.get("service") in ("active", "activating")
        word, style = ibgw_word(st)
        badge = Text("IB Gateway", style=f"bold {GREEN}")
        badge.append(f"  {word}", style=style)
        self.query_one("#ib-state", Static).update(badge)
        btn = lambda i: self.query_one(i, Button)              # noqa: E731
        btn("#ib-install").disabled = not ok or busy or inst
        btn("#ib-start").disabled = not inst or busy or running
        btn("#ib-stop").disabled = not inst or not running
        btn("#ib-restart").disabled = not inst or not running
        for m in ibgw.MODES:
            b = btn(f"#ib-{m}")
            b.disabled = not ok or busy
            b.set_class(st.get("mode") == m, "-on")
        self.query_one("#gw-info", Static).update(ibgw_info(st))
        screen = self.query_one("#ib-screen")
        screen.display = inst
        self.query_one("#ib-screen-text", Static).update(Text(
            "IB Gateway's screen shows here in the browser version of the panel."
            if not WEB else "" if st.get("screen_up") else
            "The screen is not up: Start IB Gateway.", style=DIM))
        log = st.get("log") or ""
        shown = (GW_IBGW, log)
        if shown != getattr(self, "_gw_log_shown", None):
            self._gw_log_shown = shown
            self.query_one("#gw-logtext", Static).update(
                Text(log) if log else Text("no output yet", style=DIM))
            box = self.query_one("#gw-log", VerticalScroll)
            box.call_after_refresh(box.scroll_end, animate=False)

    def ibgw_action(self, bid: str) -> None:
        st = (self.data or {}).get("ibgw") or {}
        try:
            if bid in ("ib-paper", "ib-live"):
                m = bid[3:]
                if m == st.get("mode"):
                    return
                if st.get("installed") and st.get("service") in ("active", "activating"):
                    def done(choice: Optional[str]) -> None:
                        if choice == "go":
                            self._ibgw_do(lambda: ibgw.set_mode(m))
                    ask(self, ConfirmScreen(
                        f"IB Gateway: {m}",
                        f"Switch IB Gateway to {m}? It restarts and waits for a {m} login on "
                        f"its screen. Its API moves to port {ibgw.API_PORTS[m]}: point the "
                        f"atjte IBKR gateway there.",
                        [("go", f"Switch to {m}", m == "live"), ("cancel", "Cancel", False)]), done)
                    return
                self._ibgw_do(lambda: ibgw.set_mode(m))
            elif bid == "ib-install":
                m = st.get("mode") or "paper"
                mem = st.get("mem_mb")

                def go(choice: Optional[str]) -> None:
                    if choice == "go":
                        self._ibgw_do(lambda: ibgw.start_install(m))
                ask(self, ConfirmScreen(
                    "Install IB Gateway",
                    f"Install on this server: Ubuntu's Xvfb, x11vnc and noVNC packages, IBKR's "
                    f"stable IB Gateway (about 300 MB from interactivebrokers.com) and IBC (from "
                    f"github.com/IbcAlpha/IBC), as the atjte-ibgw service started at boot. It "
                    f"uses about 0.5-1 GB of memory"
                    + (f" ({mem} MB available now)" if mem is not None else "") +
                    f". No password is stored: you log in on its screen here ({m}).",
                    [("go", "Install", False), ("cancel", "Cancel", False)]), go)
            elif bid in ("ib-start", "ib-stop", "ib-restart"):
                self._ibgw_do(lambda: ibgw.control(bid[3:]))
        except (RuntimeError, ValueError, OSError) as e:
            self.gateway_message(f"✗ {e}", RED)

    def _ibgw_do(self, fn) -> None:
        """An IB Gateway action off the UI thread (systemctl can take seconds)."""
        def work() -> None:
            try:
                msg, style = fn(), GREEN
            except (RuntimeError, ValueError, OSError) as e:
                msg, style = f"✗ {e}", RED
            self.call_from_thread(self.gateway_message, msg, style)
            self.call_from_thread(self.action_refresh)
        self.gateway_message("working…", AMBER)
        self.run_worker(work, thread=True, group="ibgw")

    def ibgw_state(self) -> dict:
        """Where the browser page draws IB Gateway's screen: the screen pane's
        content, in terminal cells, while the Gateways page shows it."""
        st = (self.data or {}).get("ibgw") or {}
        show = (self.main_shown and st.get("installed")
                and self.query_one("#main", ContentSwitcher).current == "gateways"
                and self.ibgw_selected() and not self.screen.query(_Prompt))
        if not show:
            return {"v": 1, "show": False}
        r = self.query_one("#ib-screen").content_region
        return {"v": 1, "show": r.width > 10 and r.height > 4, "up": bool(st.get("screen_up")),
                "x": r.x, "y": r.y, "w": r.width, "h": r.height,
                "cols": self.size.width, "rows": self.size.height}

    def sync_ibgw(self) -> None:
        if not WEB or not self.is_running:
            return
        try:
            state = self.ibgw_state()
        except Exception:                                    # noqa: BLE001 (mid-layout)
            return
        if state == getattr(self, "_ibgw_sent", None):
            return
        self._ibgw_sent = state
        self.open_url(IBGW_SCHEME + quote(json.dumps(state, separators=(",", ":"))),
                      new_tab=False)

    # ── the gateway controls ─────────────────────────────────────────────────
    def selected_gateway(self) -> Optional[data.Gateway]:
        gws = (self.data or {}).get("gateways") or []
        i = self.query_one("#t-gw", DataTable).cursor_row
        return gws[i] if 0 <= i < len(gws) else None

    def gateway_buttons(self, g: Optional[data.Gateway]) -> None:
        state = gateway_ctl.state(g) if g is not None else None
        badge = Text()
        if g is not None:
            badge.append(g.name, style=f"bold {GREEN}")
            badge.append(f"  {state}", style=GREEN if state == "running" else
                         AMBER if state in ("starting", "stopping") else DIM)
        self.query_one("#gw-state", Static).update(badge)
        far = g is not None and g.remote is not None
        self.query_one("#gw-start", Button).disabled = far or state != "stopped"
        self.query_one("#gw-stop", Button).disabled = far or state not in ("running", "starting")
        self.query_one("#gw-delete", Button).disabled = g is None or (not far and
                                                                     state != "stopped")
        kp = self.gateway_keypair(g) if g is not None else None
        self.query_one("#gw-keys", Button).display = kp is not None
        copy = self.query_one("#gw-copy", Button)
        copy.display = kp is not None
        copy.disabled = not (kp or {}).get("public")
        self.query_one("#gw-risk-reset", Button).display = bool(
            g is not None and g.running and gateway_ctl.risk_halted(g))
        if self._gw_confirm is not None and (g is None or g.dir != self._gw_confirm):
            self.query_one("#gw-confirm").display = False
            self._gw_confirm = None

    def gateway_keypair(self, g: data.Gateway) -> Optional[dict]:
        """:func:`gateway_ctl.keypair_of`, read again only when the gateway's
        files change (the Detail pane redraws every refresh)."""
        def mtime(p: Path) -> int:
            try:
                return p.stat().st_mtime_ns
            except OSError:
                return 0
        stamp = (mtime(g.dir / gateway_ctl.ENV), mtime(g.dir / gateway_ctl.CONFIG))
        cache = self.__dict__.setdefault("_gw_kp_cache", {})
        hit = cache.get(g.dir)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        try:
            kp = gateway_ctl.keypair_of(g)
        except Exception:                                    # noqa: BLE001 (a bad gateway.json)
            kp = None
        cache[g.dir] = (stamp, kp)
        return kp

    def copy_text(self, text: str) -> None:
        """Onto the user's clipboard: the browser's (web), the terminal's."""
        if WEB:
            self.open_url(COPY_SCHEME + quote(text), new_tab=False)
        else:
            self.copy_to_clipboard(text)

    def generate_keys(self, g: data.Gateway) -> None:
        def go() -> None:
            try:
                msg = gateway_ctl.generate_keypair(g)
            except (gateway_ctl.SetupError, OSError, ValueError) as e:
                self.gateway_message(f"✗ {e}", RED)
                return
            self.gateway_message(msg, GREEN)
            self.action_refresh()
        kp = self.gateway_keypair(g) or {}
        if not kp.get("public") and not kp.get("error"):
            go()
            return

        def done(choice: Optional[str]) -> None:
            if choice == "go":
                go()
        ask(self, ConfirmScreen(
            "Replace the key pair",
            f"Make a new key pair for {g.name}? Its private key replaces the one in "
            f"gateway.env, which is gone for good: the venue's API key made from the current "
            f"public key stops working, and a new API key has to be made from the new one.",
            [("go", "Replace", True), ("cancel", "Cancel", False)]), done)

    def reset_risk(self, g: data.Gateway) -> None:
        halted = gateway_ctl.risk_halted(g)
        if not halted:
            return
        st = ((gateway_ctl.risk_of(g) or {}).get("accounts") or {})

        def done(choice: Optional[str]) -> None:
            if choice != "go":
                return
            try:
                self.gateway_message(gateway_ctl.reset_risk(g), AMBER)
            except (gateway_ctl.SetupError, OSError) as e:
                self.gateway_message(f"✗ {e}", RED)
                return
            self.action_refresh()
        why = "; ".join(f"{a}: {st[a]['halted']}" for a in halted)
        ask(self, ConfirmScreen(
            "Reset the risk halt",
            f"Let {g.name} accept orders again on {', '.join(halted)}? It halted for: "
            f"{why}. The day's figures are kept, so a limit still reached halts it again "
            f"at once. The bots it halted stay stopped until each is restarted.",
            [("go", "Reset", True), ("cancel", "Cancel", False)]), done)

    def gateway_message(self, text: str, style: str = DIM) -> None:
        self.query_one("#gw-msg", Static).update(Text(text, style=style) if text else "")

    def gateway_action(self, bid: str) -> None:
        g = self.selected_gateway()
        if bid == "gw-new":
            self.new_gateway()
            return
        if bid == "gw-remote":
            self.query_one("#gw-remote-row").display = True
            self.query_one("#gw-remote-input", Input).focus()
            return
        if bid == "gw-remote-cancel":
            self.query_one("#gw-remote-input", Input).value = ""
            self.query_one("#gw-remote-row").display = False
            return
        if bid == "gw-remote-add":
            self.add_remote_gateway()
            return
        if g is None:
            return
        try:
            if bid == "gw-start":
                self.gateway_message(gateway_ctl.start(self.ws, g), GREEN)
            elif bid == "gw-stop":
                self.gateway_message(gateway_ctl.stop(g), AMBER)
            elif bid == "gw-delete":
                why = gateway_ctl.delete_blockers(self.ws, g)
                if why:
                    self.gateway_message("Cannot delete: " + "; ".join(why), RED)
                    return
                self._gw_confirm = g.dir
                self.query_one("#gw-confirm-text", Static).update(Text(
                    f"Remove the remote gateway {g.name} from this workspace? It runs on, "
                    f"on its host; its token leaves env/.env (paste its connection string "
                    f"again to add it back)." if g.remote is not None else
                    f"Delete {g.name}? Its folder moves to "
                    f"{Path('gateways', gateway_ctl.REMOVED_DIR, g.kind)} "
                    f"(nothing is erased; moving it back restores it).", style=AMBER))
                self.query_one("#gw-confirm").display = True
                self.query_one("#gw-delete-cancel", Button).focus()
            elif bid == "gw-delete-go":
                self.query_one("#gw-confirm").display = False
                self._gw_confirm = None
                dest = gateway_ctl.delete(self.ws, g)
                self.gateway_message(f"Removed the remote gateway {g.name} (it runs on, on its "
                                     f"host)" if g.remote is not None else
                                     f"Deleted {g.name}: moved to {dest}", AMBER)
            elif bid == "gw-keys":
                self.generate_keys(g)
                return
            elif bid == "gw-risk-reset":
                self.reset_risk(g)
                return
            elif bid == "gw-copy":
                kp = self.gateway_keypair(g) or {}
                if kp.get("public"):
                    self.copy_text(kp["public"])
                    self.gateway_message("✓ public key copied", GREEN)
                return
            elif bid == "gw-delete-cancel":
                self.query_one("#gw-confirm").display = False
                self._gw_confirm = None
                self.query_one("#t-gw", DataTable).focus()
                return
        except (gateway_ctl.SetupError, OSError) as e:
            self.gateway_message(f"✗ {e}", RED)
            return
        self.action_refresh()

    def ask_save_gateway(self, form: GatewayForm) -> None:
        """Another gateway highlighted with this one's settings unsaved."""
        if getattr(self, "_gw_asking", False):
            return
        self._gw_asking = True
        old = form.g
        n = len(form.pending)

        def back() -> None:
            gws = (self.data or {}).get("gateways") or []
            i = next((j for j, x in enumerate(gws) if x.dir == old.dir), None)
            if i is not None:
                self.query_one("#t-gw", DataTable).move_cursor(row=i)

        def done(choice: Optional[str]) -> None:
            self._gw_asking = False
            # Esc: back on it, the edits kept; a refused save: back, the
            # reason under its form
            if choice is None or (choice == "save" and not form.save()):
                back()
                return
            form.pending = {}
            self.render_gateway_detail()
        ask(self, ConfirmScreen(
            "Unsaved gateway settings",
            f"{old.name} has {n} unsaved change{'s' if n != 1 else ''}.",
            [("save", "Save changes", False), ("discard", "Discard", True)]), done)

    def render_pnl(self) -> None:
        daily = self.data.get("daily") or []
        nets = [float(r.get("net") or 0.0) for r in daily]
        self.query_one("#pnl-spark", Sparkline).data = nets or [0]
        self.query_one("#pnl-spark").display = bool(nets)
        self.query_one("#pnl-none").display = not nets
        cap = Text()
        cap.append(f"{len(daily)} days with fills   cumulative ", style=DIM).append_text(
            signed(daily[-1]["cum"] if daily else None))
        if daily:
            cap.append(f"   best {max(nets):+,.2f}   worst {min(nets):+,.2f}".replace("-", "−"),
                       style=DIM)
        self.query_one("#pnl-cap", Static).update(cap)
        self.fill(self.query_one("#t-days", DataTable),
                  [(r["date"], [r["date"], signed(r.get("net")), signed(r.get("cum"))])
                   for r in reversed(daily)])
        strats = self.data["strategies"]
        tot = []
        for key, rows in sorted((self.data.get("by_strategy") or {}).items()):
            if not rows:
                continue
            label = strats[key].label if key in strats else key
            tot.append((key, [label, signed(sum(r["net"] for r in rows)), right(len(rows), DIM)]))
        self.fill(self.query_one("#t-tot", DataTable), tot)

    # ── Main's right pane: Chart | Settings ──────────────────────────────────
    def render_right_tabs(self) -> None:
        t = Text()
        spans = []
        acct = self.right_mode == "account"
        if acct:
            # an account has no strategy tabs: picking a strategy goes back
            t.append(" Account ", style=f"bold {GREEN} on #11463a")
        else:
            for i, name in enumerate(RIGHT_TABS):
                start = t.cell_len
                t.append(f" {name} ", style=f"bold {GREEN} on #11463a"
                         if i == self.right_tab else "#b3b3b3")
                spans.append((start, t.cell_len))
                t.append(" ")
        key = self.highlighted_strategy()
        if key and self.pending.get(key):
            t.append(f"  {len(self.pending[key])} unsaved", style=f"bold {AMBER}")
        self._right_spans = spans
        self.query_one("#ov-tabs", Static).update(t)

    def show_right_tab(self, i: int) -> None:
        self.right_tab = i
        self.right_mode = "strategy"
        self.model.account = None
        self.render_chart_text()                  # the pane's title: the strategy
        self.query_one("#ov-right", ContentSwitcher).current = (
            "ov-settings" if i == TAB_SETTINGS else "ov-docs" if i == TAB_DOCS
            else "ov-chart-body")
        self.model.selected = self.highlighted_strategy() if i == TAB_SETTINGS else None
        self.render_right_tabs()
        self.sync_chart()
        self.render_bot()                         # its controls show on every tab
        if i == TAB_SETTINGS:
            self.action_refresh()
        if i == TAB_DOCS:
            self.render_docs()

    def render_docs(self) -> None:
        """The Docs tab: the highlighted strategy's type explained, and its
        settings with this strategy's values (:func:`data.strategy_docs`)."""
        if self.right_tab != TAB_DOCS or self.right_mode != "strategy" or not self.data:
            return
        key = self.highlighted_strategy()
        s = (self.data.get("strategies") or {}).get(key or "")
        if s is None:
            md = "Highlight a strategy to read how it works."
        else:
            try:
                md = data.strategy_docs(s, self.ws)
            except Exception as e:                           # noqa: BLE001
                md = f"The documentation could not be read: {e}"
        if md == getattr(self, "_docs_shown", None):
            return
        self._docs_shown = md
        self.query_one("#docs-md", Markdown).update(md)
        self.query_one("#ov-docs", VerticalScroll).scroll_home(animate=False)

    def bot_state(self, s: data.Strategy, st: dict) -> str:
        """running | stopping | starting | stopped."""
        if st.get("running"):
            procs.started(s.dir)
            return "stopping" if procs.stopping(s.dir) else "running"
        if procs.starting(s.dir):
            return "starting"
        return "stopped"

    def render_bot(self) -> None:
        """The Settings tab: the highlighted strategy's controls, its input
        settings (with the changes not saved yet) and its terminal output."""
        state = self.render_controls()
        if self.right_tab != TAB_SETTINGS or not self.data:
            return
        key = self.highlighted_strategy()
        strats = self.data.get("strategies") or {}
        det = self.data.get("detail") or {}
        if state is None:
            self.query_one("#bot-form", SettingsForm).clear()
            self.query_one("#st-logtext", Static).update("")
            self._st_log_shown = None
            self.render_unsaved(None)
            return
        s = strats[key]
        self._delete_disabled = state != "stopped"
        for b in self.query("#bot-delete").results(Button):    # the form's last row
            b.disabled = self._delete_disabled
        pend = self.pending.get(key) or {}
        if det.get("key") == key:
            self.query_one("#bot-form", SettingsForm).load(
                s, det["sections"], pend, force=self._form_force, price=det.get("price"))
            self._form_force = False
            log = det.get("log") or ""
            if (key, log) != getattr(self, "_st_log_shown", None):     # redrawn when it changed
                self._st_log_shown = (key, log)
                self.query_one("#st-logtext", Static).update(
                    Text(log) if log else Text("no output yet: the bot has not run", style=DIM))
            box = self.query_one("#bot-log", VerticalScroll)
            if box.scroll_y >= box.max_scroll_y - 1:
                box.call_after_refresh(box.scroll_end, animate=False)
        self.render_unsaved(key)

    def render_controls(self) -> Optional[str]:
        """The row over every tab: the highlighted strategy's state and
        Start / Stop / Restart. Its state (None: no strategy)."""
        self.query_one("#bot-ctl").display = self.right_mode != "account"
        # the Save bar: on every tab, only while the strategy has unsaved edits
        hk = self.highlighted_strategy() if self.data else None
        self.query_one("#bot-save-ctl").display = (bool(hk and self.pending.get(hk))
                                                   and self.right_mode != "account")
        for b in ("#bot-start", "#bot-stop", "#bot-restart"):
            self.query_one(b, Button).disabled = True
        if not self.data:
            return None
        key = self.highlighted_strategy()
        strats = self.data.get("strategies") or {}
        if key is None or key not in strats:
            self.query_one("#bot-state", Static).update(
                Text("Highlight a strategy on the left.", style=DIM))
            return None
        s = strats[key]
        st = (self.data.get("status") or {}).get(key) or {}
        state = self.bot_state(s, st)
        t = Text()
        t.append({"running": "● RUNNING", "stopping": "◐ STOPPING", "starting": "◐ STARTING",
                  "stopped": "○ STOPPED"}[state],
                 style=f"bold {GREEN}" if state == "running" else
                 AMBER if state != "stopped" else DIM)
        t.append("  ")
        t.append("LIVE" if st.get("live") else "DRY RUN",
                 style=f"bold {GREEN}" if st.get("live") else AMBER)
        if state == "running":
            if st.get("pid"):
                t.append(f"  pid {st['pid']}", style=DIM)
            if st.get("position") is not None:
                t.append(f"  pos {st['position']:+,.4f}", style=DIM)
            if st.get("day_pnl") is not None:
                t.append("  day ", style=DIM).append_text(signed(st["day_pnl"]))
            if st.get("quoting") is False:
                t.append("   not quoting" + (": " + st["message"] if st.get("message") else ""),
                         style=f"bold {AMBER}")
            elif st.get("message"):              # quoting, with a note (close-only: exits)
                t.append("   " + st["message"], style=AMBER)
        for w in st.get("warnings") or []:
            t.append(f"   ⚠ {w}", style=f"bold {AMBER}")
        self.query_one("#bot-state", Static).update(t)
        if not s.assigned:
            t.append("   UNASSIGNED: pick its GATEWAY and SYMBOL on Settings", style=f"bold {AMBER}")
            self.query_one("#bot-state", Static).update(t)
        self.query_one("#bot-start", Button).disabled = state != "stopped" or not s.assigned
        self.query_one("#bot-stop", Button).disabled = state not in ("running", "starting")
        self.query_one("#bot-restart", Button).disabled = state != "running"
        return state

    def render_unsaved(self, key: Optional[str]) -> None:
        """The row under the settings: what is not saved, Save changes / Discard."""
        pend = (self.pending.get(key) or {}) if key else {}
        bad = self.query_one("#bot-form", SettingsForm).invalid if key else {}
        t = Text()
        if pend:
            t.append(f"{len(pend)} unsaved change{'s' if len(pend) > 1 else ''}",
                     style=f"bold {AMBER}")
        if bad:
            name, why = next(iter(bad.items()))
            name = name.split(":", 1)[-1]
            more = f" (+{len(bad) - 1} more in red)" if len(bad) > 1 else ""
            t.append(("  ·  " if pend else "") + f"✗ {name}: {why}{more}",
                     style=f"bold {RED}")
        if not pend and not bad and key:
            t.append("no unsaved changes", style=DIM)
        self.query_one("#bot-changes", Static).update(t)
        self.query_one("#bot-save", Button).disabled = not pend or bool(bad)
        self.query_one("#bot-discard", Button).disabled = not pend and not bad
        # the buttons only once a setting is edited
        for bid in ("#bot-save", "#bot-discard"):
            self.query_one(bid, Button).display = bool(pend or bad)
        top = self.query_one("#bot-save-ctl")
        top.display = bool(pend) and self.right_mode != "account"
        if pend:
            note = Text(f"{len(pend)} unsaved change{'s' if len(pend) > 1 else ''}",
                        style=f"bold {AMBER}", justify="right")
            if bad:
                note.append("  ·  fix the values in red first", style=f"bold {RED}")
            note.append("  ")
            self.query_one("#bot-save-note", Static).update(note)
        self.query_one("#bot-save-top", Button).disabled = not pend or bool(bad)
        self.query_one("#bot-discard-top", Button).disabled = not pend
        self.render_right_tabs()

    def on_settings_form_save_asked(self, event: SettingsForm.SaveAsked) -> None:
        """Enter in the NAME box: saved at once when the name is the only
        unsaved change (with others, Save changes saves them together)."""
        key = self.highlighted_strategy()
        pend = self.pending.get(key or "") or {}
        if not key or set(pend) != {event.row_key}:
            if key and len(pend) > 1:
                self.notify("Other settings are unsaved too: Save changes saves them all.",
                            severity="warning")
            return
        self.save_changes(key)

    def on_settings_form_changed(self, event: SettingsForm.Changed) -> None:
        form = self.query_one("#bot-form", SettingsForm)
        s = form.strategy
        if s is None:
            return
        key = s.key
        if event.cleared:
            (self.pending.get(key) or {}).pop(event.row_key, None)
        else:
            if not self.pending.get(key):
                self.pending_digest[key] = edit.digest(s)
            self.pending.setdefault(key, {})[event.row_key] = (event.setting, event.value)
        if not self.pending.get(key):
            self.pending.pop(key, None)
        self.bot_message("")
        self.render_unsaved(key)

    def bot_message(self, text: str, style: str = DIM) -> None:
        self.query_one("#bot-msg", Static).update(Text(text, style=style) if text else "")

    # ── changes to the input settings: kept until saved ──────────────────────
    def save_pending(self, key: str) -> bool:
        """Write the strategy's unsaved changes (LIVE_TRADING last: its check
        reads the others); True when all were saved."""
        s = (self.data.get("strategies") or {}).get(key)
        pend = self.pending.get(key) or {}
        if s is None or not pend:
            return True
        form = self.query_one("#bot-form", SettingsForm)
        if form.strategy is not None and form.strategy.key == key and form.invalid:
            self.bot_message("✗ fix the values in red first (Esc in a box puts the saved "
                             "value back)", RED)
            return False
        if edit.digest(s) != self.pending_digest.get(key):
            self.bot_message("✗ the settings file changed since you began editing: "
                             "Discard and edit again", RED)
            return False
        # the gateway first (the symbol is one of its markets), LIVE_TRADING
        # last (its check reads the others)
        order = {"gateway": 0, "symbol": 1, "live": 3}
        for rk, (st, value) in sorted(pend.items(), key=lambda kv: order.get(kv[1][0].kind, 2)):
            try:
                edit.save(s, st, value, edit.digest(s))
            except ValueError as e:
                self.bot_message(f"✗ {st.name}: {e}", RED)
                self.render_bot()
                return False
            pend.pop(rk)
        self.pending.pop(key, None)
        self._form_force = True
        self._follow = key                    # its gateway may have changed
        running = self.bot_state(s, (self.data.get("status") or {}).get(key) or {}) == "running"
        if running:
            # a running bot read its settings at start: it trades on the old ones
            self.bot_message("Saved. The bot is running on its old settings: Restart it to "
                             "apply the new ones.", AMBER)
        else:
            self.bot_message("Saved.", GREEN)
        self.render_unsaved(key)
        self.action_refresh()
        return True

    def save_changes(self, key: str) -> None:
        """The Save changes button: going LIVE asks first; a running bot is
        offered a restart, which is what applies them."""
        s = (self.data.get("strategies") or {}).get(key)
        pend = self.pending.get(key) or {}
        if s is None or not pend:
            return
        # going LIVE was confirmed next to the input (SettingsForm); a running
        # bot is told to Restart (the message under the buttons)
        self.save_pending(key)

    def discard_pending(self, key: str) -> None:
        self.pending.pop(key, None)
        self._form_force = True
        self.bot_message("Changes discarded.", DIM)
        self.render_bot()

    # ── start / stop / restart ───────────────────────────────────────────────
    def bot_action(self, bid: str) -> None:
        key = self.highlighted_strategy()
        s = (self.data.get("strategies") or {}).get(key or "")
        if bid == "bot-save-top":
            bid = "bot-save"
        elif bid == "bot-discard-top":
            bid = "bot-discard"
        if bid == "bot-save":
            if key:
                self.save_changes(key)
            return
        if bid == "bot-discard":
            if key:
                self.discard_pending(key)
            return
        if s is None:
            return
        if bid == "bot-delete":
            b = self.query_one("#bot-delete", Button).region
            self.strategy_command(key, "remove", (b.x, max(0, b.y - 5)))
            return
        if bid in ("bot-start", "bot-restart") and self.pending.get(key):
            # no pop-up: Save / Discard sit right under the buttons
            n = len(self.pending[key])
            self.bot_message(f"{n} unsaved change{'s' if n > 1 else ''}: Save or Discard "
                             f"{'them' if n > 1 else 'it'} first (above), then "
                             f"{'Start' if bid == 'bot-start' else 'Restart'}.", AMBER)
            return
        st = (self.data.get("status") or {}).get(key) or {}
        if bid == "bot-stop":
            try:
                procs.request_stop(s.dir)
            except OSError as e:
                self.bot_message(f"✗ {e}", RED)
                return
            self.bot_message("Stopping: the bot cancels its orders on the way out.", AMBER)
        elif bid == "bot-start":
            if not s.assigned:
                self.bot_message("✗ pick its GATEWAY and SYMBOL first (Market, below)", RED)
                return
            # LIVE was confirmed when LIVE_TRADING was set (next to the input)
            self.start_bot(s)
        elif bid == "bot-restart":
            if self.bot_state(s, st) != "running":
                return
            procs.request_stop(s.dir)
            self.bot_message("Restarting: waiting for the bot to stop…", AMBER)
            self.run_worker(lambda: self._restart(s), thread=True, group="restart")
        self.render_bot()
        self.action_refresh()

    def start_bot(self, s: data.Strategy) -> None:
        try:
            pid = procs.spawn([procs.python(), "-m", "atjte", "bot", str(s.dir)], s.dir,
                              f"{s.project}_{s.dir.name}", self.ws.root)
        except OSError as e:
            self.bot_message(f"✗ could not start it: {e}", RED)
            return
        self.bot_message(f"Started (pid {pid}) in {'LIVE' if s.live_setting else 'DRY RUN'}"
                         f": its output follows below.", GREEN)
        self.render_bot()
        self.action_refresh()

    def _restart(self, s: data.Strategy) -> None:
        gone = procs.wait_until(lambda: not data.status(s)["running"])
        if not gone:
            self.call_from_thread(self.bot_message,
                                  "✗ the bot did not stop within a minute: not restarted", RED)
            return
        self.call_from_thread(self.start_bot, s)

    # ── the Settings screen: the browser version's font size ─────────────────
    def choose_font_size(self, size: int) -> None:
        try:
            prefs.set_font_size(self.ws, size)
        except (OSError, ValueError) as e:
            self.query_one("#set-note", Static).update(
                Text(f"could not save the font size: {e}", style=RED))
            return
        url = os.environ.get(URL_ENV)
        if WEB and url:
            self.open_url(url, new_tab=False)
        self.render_settings()

    # ── System ──────────────────────────────────────────────────────────────
    def render_system(self) -> None:
        """The System tab: re-read while it is open (every SYSTEM_EVERY_S)."""
        if not self.main_shown or self.screen_i != SYSTEM:
            return
        sampler = self.__dict__.get("_sys_sampler")
        if sampler is None:
            sampler = self._sys_sampler = system.Sampler((self.ws.root, "/"))
        try:
            snap = sampler.sample()
        except Exception as e:                              # noqa: BLE001
            self.query_one("#sys-body", Static).update(Text(f"cannot read the machine: {e}", style=RED))
            return
        self.query_one("#sys-body", Static).update(system_text(snap))

    def render_settings(self) -> None:
        current = prefs.font_size(self.ws)
        self.query_one("#set-head", Static).update(Text.assemble(
            ("DISPLAY\n\n", f"bold {GREEN}"),
            ("Font size", "bold"), ("  (pixels, the browser version)", DIM)))
        row = Text()
        for size in prefs.FONT_SIZES:
            row.append(f" {size} ", style=f"bold {GREEN} on #11463a" if size == current
                       else "#b3b3b3 on #262626")
            row.append(" ")
        self.query_one("#font-sizes", Static).update(row)
        note = ("Click a size: it is saved for every browser tab and this page reloads at it."
                if WEB else
                f"Saved for the browser version ({current} px now). In a terminal the font "
                "is the terminal's own: change it in the terminal's settings.")
        self.query_one("#set-note", Static).update(note)
        self.query_one("#tz-head", Static).update(Text("TIME", style=f"bold {GREEN}"))
        name = _clock.zone_name(self.ws)
        sel = self.query_one("#tz-select", FilterSelect)
        if sel.value != name and not sel.has_class("-open"):
            sel.value = name
        self.query_one("#tz-note", Static).update(
            f"Now {_clock.describe(self.ws)}. The workspace's ONE timezone: the clock above, "
            "\"today\" and PnL by day here and in ACP, and the bots' risk day (the daily loss "
            "and volume limits roll at its midnight; a bot reads it when it starts). Type a "
            "city's name to find it in the list.")
        self.render_workspace()
        self.render_notify()

    # ── the workspace ────────────────────────────────────────────────────────
    ADD_WORKSPACE = "__add__"

    def workspace_options(self) -> list[tuple[str, str]]:
        roots = workspaces.known()
        if self.ws.root not in roots:
            roots.insert(0, self.ws.root)
        home = workspaces.root_dir()
        out = []
        pad = max(len(r.name) for r in roots)
        for r in roots:
            # one in the root is its name; one elsewhere also says where
            where = "" if r.parent == home else f"   {r.parent}"
            missing = "" if workspaces.is_workspace(r) else "   (not a workspace any more)"
            out.append((f"{r.name:<{pad}}{where}{missing}", str(r)))
        return out + [("+ New workspace…", self.ADD_WORKSPACE)]

    def render_workspace(self, note: Optional[Text] = None) -> None:
        sel = self.query_one("#ws-select", FilterSelect)
        if not sel.has_class("-open"):
            sel.set_options(self.workspace_options(), str(self.ws.root))
        if note is None:
            note = Text(f"Everything here is this workspace's: its strategies/, data/, "
                        f"gateways/, strategy_types/ and env/. A strategy imported, a "
                        f"setting edited or a chart cached goes into it. Bots and gateways "
                        f"that run elsewhere are not stopped by a switch. \"+ New "
                        f"workspace…\" makes one by name in {workspaces.root_dir()}.\n\n"
                        f"This one: {self.ws.root}", style=DIM)
        self.query_one("#ws-note", Static).update(note)

    def choose_workspace(self, value: Optional[str]) -> None:
        value = str(value or "")
        if not value:
            return
        if value == self.ADD_WORKSPACE:
            self.action_screen(SCREENS.index("Settings"))
            self.query_one("#ws-add-row").display = True
            self.query_one("#ws-path", Input).focus()
            return
        if Path(value) == self.ws.root:
            return
        if not workspaces.is_workspace(Path(value)):
            msg = f"✗ {value} is not a workspace any more (no {_workspace.MARKER})"
            self.render_workspace(Text(msg, style=RED))
            self.notify(msg[2:], severity="error")
            return
        self.switch_workspace(_workspace.from_root(Path(value), source="panel"))

    def on_picker_changed(self, event: Picker.Changed) -> None:
        if event.picker.id == "ws-select":
            event.stop()
            value = str(event.value or "")
            if value == self.ADD_WORKSPACE or (value and not workspaces.is_workspace(
                    Path(value))):
                event.picker.value = str(self.ws.root)
            self.choose_workspace(value)
            return
        self.on_timezone_changed(event)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "ws-path":
            event.stop()
            self.add_workspace()
        elif event.input.id == "gw-remote-input":
            event.stop()
            self.add_remote_gateway()
        elif (event.input.id or "").startswith("nt-in-"):
            event.stop()
            self.save_notify_secrets()

    def add_remote_gateway(self) -> None:
        """Register the gateway a pasted connection string names
        (:mod:`atjte.gateways.remote`)."""
        from ..gateways import remote
        box = self.query_one("#gw-remote-input", Input)
        try:
            r = remote.add(self.ws, box.value)
        except (remote.RemoteError, OSError) as e:
            self.gateway_message(f"✗ {e}", RED)
            return
        box.value = ""
        self.query_one("#gw-remote-row").display = False
        self._gw_select = f"remote/{r.name}"
        self.gateway_message(f"Added the remote gateway {r.name} ({r.kind}, {r.host}:{r.port}); "
                             f"its token is in env/.env as {r.token_name}", GREEN)
        self.action_refresh()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "ov-add":
            event.stop()
            self.toggle_add_menu()
            return
        if bid == "ws-use":
            event.stop()
            self.add_workspace()
        elif bid.startswith("nt-"):
            event.stop()
            self.notify_action(bid)
        elif bid.startswith("gw-"):
            event.stop()
            self.gateway_action(bid)
        elif bid.startswith("ib-"):
            event.stop()
            self.ibgw_action(bid)
        elif bid.startswith("bot-"):
            event.stop()
            self.bot_action(bid)

    def add_workspace(self) -> None:
        raw = self.query_one("#ws-path", Input).value
        try:
            ws, created = workspaces.create(raw)
        except ValueError as e:
            self.render_workspace(Text(f"✗ {e}", style=RED))
            return
        self.query_one("#ws-path", Input).value = ""
        self.query_one("#ws-add-row").display = False
        self.notify(("Created the workspace " if created else "Opened the workspace ")
                    + ws.root.name, title="Workspace", timeout=8)
        self.switch_workspace(ws)

    def switch_workspace(self, ws) -> None:
        """Work in *ws* from now on (and at the next start). The browser
        version reloads its page: its new session opens the chosen one."""
        try:
            workspaces.remember(self.ws, make_current=False)    # the one left stays listed
            workspaces.remember(ws)
        except OSError as e:
            self.render_workspace(Text(f"✗ could not save the choice: {e}", style=RED))
            return
        url = os.environ.get(URL_ENV)
        if WEB and url:
            self.open_url(url, new_tab=False)
            return
        workspaces.activate(ws)
        self.ws = ws
        self.model = Model(ws)
        self.tz = _clock.zone(ws)
        self.data = {}
        self._strategy_keys = []
        for table in self.query(DataTable):
            table._panel_stamp = None
        self.notify(f"Now in {ws.root.name}", title="Workspace", timeout=6)
        self.render_nav()
        self.render_settings()
        if self._busy.locked():
            self._load_again = True                          # after the old one's load
        self.action_refresh()

    # ── the Settings screen: notifications (atjte.notify) ────────────────────
    def render_notify(self, note: Optional[Text] = None) -> None:
        try:
            st = notify.channel_state(self.ws)
        except Exception as e:                               # noqa: BLE001
            self.query_one("#nt-note", Static).update(Text(f"✗ {e}", style=RED))
            return
        for c, ch in st.items():
            on = self.query_one(f"#nt-on-{c}", Button)
            on.label = "On" if ch["on"] else "Off"
            on.set_class(ch["on"], "-on")
            self.query_one(f"#nt-lv-{c}", Button).label = ch["level"]
            for n in notify.SECRETS[c]:
                box = self.query_one(f"#nt-in-{n}", Input)
                box.placeholder = (f"{n}: set — type to replace" if n in ch["set"]
                                   else f"{n}" + (" (optional)" if n in notify.OPTIONAL else ""))
            ok = self.query_one(f"#nt-ok-{c}", Static)
            if ch["on"] and ch["missing"]:
                ok.update(Text("needs " + ", ".join(ch["missing"]), style=AMBER))
            elif ch["on"]:
                ok.update(Text("● on", style=GREEN))
            else:
                ok.update(Text("○ off", style=DIM))
        if note is None:
            last = notify.recent(self.ws, 5)
            note = Text("Alerts from the bots and gateways of this workspace: a bot that "
                        "stops trading or reaches a daily limit, a gateway's risk halt. "
                        "Each channel gets the alerts at its level or above (critical > "
                        "warning > info); click a level to change it. The keys are saved "
                        "to env/.env and never shown again. Save, then Test.", style=DIM)
            if last:
                note.append("\n\nLast sent\n", style=f"bold {DIM}")
                for a in last:
                    res = a.get("result") or {}
                    ok = all(v == "ok" for v in res.values())
                    note.append(f"{datetime.fromtimestamp(a['t'], self.tz):%m-%d %H:%M}  ",
                                style=DIM)
                    note.append(f"{a.get('level', ''):<9}",
                                style=RED if a.get("level") == "critical" else
                                AMBER if a.get("level") == "warning" else DIM)
                    note.append(f"{str(a.get('title', ''))[:70]}  ", style="#d4d4d4")
                    note.append(", ".join(f"{c} {v if v != 'ok' else '✓'}"[:60]
                                          for c, v in res.items()) + "\n",
                                style=GREEN if ok else RED)
        self.query_one("#nt-note", Static).update(note)

    def notify_action(self, bid: str) -> None:
        cfg = notify.load_config(self.ws)
        if bid == "nt-save":
            self.save_notify_secrets()
            return
        kind, _, c = bid[3:].partition("-")
        if c not in notify.CHANNELS:
            return
        if kind == "on":
            cfg["channels"][c]["on"] = not cfg["channels"][c]["on"]
        elif kind == "lv":
            lv = cfg["channels"][c]["level"]
            cfg["channels"][c]["level"] = notify.LEVELS[
                (notify.LEVELS.index(lv) + 1) % len(notify.LEVELS) if lv in notify.LEVELS else 2]
        elif kind == "test":
            self.test_notify(c)
            return
        try:
            notify.save_config(self.ws, cfg)
        except OSError as e:
            self.render_notify(Text(f"✗ not saved: {e}", style=RED))
            return
        self.render_notify()

    def save_notify_secrets(self) -> None:
        values = {}
        for names in notify.SECRETS.values():
            for n in names:
                box = self.query_one(f"#nt-in-{n}", Input)
                if box.value.strip():
                    values[n] = box.value.strip()
        if not values:
            self.render_notify(Text("Nothing typed to save: type a key into its field "
                                    "first.", style=AMBER))
            return
        try:
            gateway_ctl.set_env(self.ws.env_file, values)
        except OSError as e:
            self.render_notify(Text(f"✗ not saved: {e}", style=RED))
            return
        for n in values:
            self.query_one(f"#nt-in-{n}", Input).value = ""
        self.render_notify(Text(f"✓ saved to env/.env: {', '.join(sorted(values))}. Bots "
                                f"and gateways read them at their next alert.", style=GREEN))

    def test_notify(self, channel: str) -> None:
        self.query_one(f"#nt-ok-{channel}", Static).update(Text("sending…", style=AMBER))
        ws = self.ws

        def run() -> None:
            try:
                out = notify.deliver(ws, "warning", "atjte test alert",
                                     f"A test from the Strategy Panel's Settings page "
                                     f"({notify.LABELS[channel]}).", source="atjte panel",
                                     only=channel)
            except Exception as e:                           # noqa: BLE001
                out = {channel: f"{type(e).__name__}: {e}"}
            r = out.get(channel, "not sent")

            def show() -> None:
                ok = r == "ok"
                self.render_notify(Text(f"{notify.LABELS[channel]} test: "
                                        f"{'✓ sent — check the phone' if ok else r}",
                                        style=GREEN if ok else RED))
            self.call_from_thread(show)
        threading.Thread(target=run, name="notify-test", daemon=True).start()

    def timezone_options(self) -> list[tuple[str, str]]:
        """Machine local first, then every IANA name (the workspace's own kept
        even if the tz database lacks it)."""
        local = f"Machine local ({_clock.label(None)})"
        names = settings_io.available_timezones()
        cur = _clock.zone_name(self.ws)
        if cur and cur not in names:
            names = sorted([*names, cur])
        return [(local, "")] + [(n, n) for n in names]

    def on_timezone_changed(self, event: Picker.Changed) -> None:
        if event.picker.id != "tz-select":
            return
        name = str(event.value or "")
        if name == _clock.zone_name(self.ws):
            return
        try:
            _clock.set_zone(name, self.ws)
        except (OSError, ValueError) as e:
            self.notify(str(e), title="Timezone", severity="error")
            return
        self.tz = _clock.zone(self.ws)
        self.model.pnl_now = True
        self.notify(f"Timezone {_clock.describe(self.ws)}. A running bot keeps its risk day "
                    "until it is restarted.", title="Timezone saved", timeout=10)
        self.render_nav()
        self.render_settings()
        self.action_refresh()

    # ── actions ──────────────────────────────────────────────────────────────
    def action_screen(self, i: int) -> None:
        if not self.main_shown:
            return
        self.screen_i = i
        name = SCREENS[i]
        sw = self.query_one("#main", ContentSwitcher)
        self.model.selected = (self.highlighted_strategy()
                               if i == 0 and self.right_tab == TAB_SETTINGS else None)
        if i == STRATEGIES:
            sw.current = "new-strategy"
            self.query_one("#new-strategy", import_screen.ImportPane).open()
        elif i == ABOUT:
            sw.current = "about-screen"
            self.query_one("#about-screen").focus()
        elif i == SYSTEM:
            sw.current = "system-screen"
            self.render_system()
            self.query_one("#system-screen").focus()
        elif i == SETTINGS:
            sw.current = "settings-screen"
            self.render_settings()
            self.query_one("#settings-screen").focus()
        else:
            sw.current, focus = BUILT[name]
            self.query_one(focus, DataTable).focus()
        self.render_nav()

    def action_open(self) -> None:
        if not self.main_shown:
            return
        if self.query_one("#main", ContentSwitcher).current != "overview":
            return
        table = self.query_one("#t-strat", DataTable)
        if not self._strategy_keys or table.cursor_row < 0:
            return
        key = self._strategy_keys[table.cursor_row]
        if key == NEW_ROW:
            self.show_new_strategy()
        else:
            self.open_strategy(key)

    def open_strategy(self, key: str) -> None:
        """*key* highlighted on Main, its Settings tab open."""
        self.action_screen(0)
        if key in self._strategy_keys:
            self.query_one("#t-strat", DataTable).move_cursor(row=self._strategy_keys.index(key))
        self.show_right_tab(TAB_SETTINGS)
        self.call_after_refresh(self.query_one("#bot-form", SettingsForm).focus_first)

    def show_new_strategy(self) -> None:
        """The Templates tab (New Strategy's menu leads there)."""
        self.action_screen(STRATEGIES)

    def import_strategy(self, src: Path, digest: str, name: str) -> None:
        self.run_worker(lambda: self._import(src, digest, name), thread=True, group="import")

    def _import(self, src: Path, digest: str, name: str) -> None:
        pane_ = self.query_one("#new-strategy", import_screen.ImportPane)
        try:
            dest = importer.run(self.ws, src, digest, name)
        except Exception as e:                               # noqa: BLE001
            self.call_from_thread(pane_.import_failed, str(e))
            return
        key = f"{dest.parent.parent.name}/{dest.name}"
        self.model.pnl_now = True
        self.call_from_thread(self._imported, key, dest)

    def _imported(self, key: str, dest: Path) -> None:
        self.notify(f"Imported as {key}, in DRY RUN, under Unassigned. Pick its GATEWAY and "
                    f"SYMBOL on its Settings tab.", title="Strategy imported", timeout=12)
        self._follow = key
        self.open_strategy(key)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "t-acct":
            self.show_account(self.highlighted_account())
            return
        if event.data_table.id == "t-strat":
            # a click on the highlighted row (a double click) changes nothing;
            # Enter opens the Settings tab, or the Templates tab on "+ Add"
            if time.monotonic() - getattr(event.data_table, "clicked_t", 0.0) < 0.6:
                key = self._strategy_keys[event.cursor_row] \
                    if 0 <= event.cursor_row < len(self._strategy_keys) else None
                if key == NEW_ROW:
                    self.show_new_strategy()
                return
            self.action_open()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "t-acct":
            # only while the reader is in the table (a refresh moves nothing)
            if self.focused is event.data_table:
                self.show_account(self.highlighted_account())
        elif event.data_table.id == "t-gw" and self.data:
            try:
                self.render_gateway_detail()
            except NoMatches:
                pass                 # a highlight queued while the app shuts down
        elif event.data_table.id == "t-strat":
            prev = getattr(self, "_strat_row", 0)
            self._strat_row = event.cursor_row
            if 0 <= event.cursor_row < len(self._strategy_keys) and                     self._strategy_keys[event.cursor_row].startswith(GW_ROW):
                self._skip_header(event.data_table, -1 if event.cursor_row < prev else 1)
                return
            key = self.highlighted_strategy()
            left = self._shown_key
            self._shown_key = key
            # another strategy: the one left keeps its unsaved changes (its row
            # says so; its Save bar is back when it is shown again)
            self.render_chart_text()
            if self.right_tab == TAB_SETTINGS:
                self.model.selected = key
                self.render_bot()
                self.action_refresh()
            else:
                self.render_controls()              # the row over every tab
                self.render_docs()
            self.render_right_tabs()
            self.sync_chart()

    # ── an account, on the right: clicked in the Accounts table ──────────────
    def highlighted_account(self) -> Optional[str]:
        table = self.query_one("#t-acct", DataTable)
        if table.row_count == 0 or table.cursor_row < 0:
            return None
        key = str(table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value)
        return key[5:] if key.startswith("acct:") else None

    def show_account(self, key: Optional[str]) -> None:
        if key is None:
            return
        changed = key != self.model.account or self.right_mode != "account"
        self.right_mode = "account"
        self.model.account = key
        self.model.selected = None
        self.query_one("#ov-right", ContentSwitcher).current = "ov-account"
        self.render_controls()                    # hidden: an account has no bot
        self.render_right_tabs()
        self.render_account()
        self.sync_chart()
        if changed:
            self.query_one("#ov-account").scroll_home(animate=False)
            self.action_refresh()                 # its daily NAV

    def render_account(self) -> None:
        if self.right_mode != "account" or not self.data:
            return
        key = self.model.account
        row = next((r for r in self.data.get("accounts") or []
                    if not r.get("total") and r.get("key") == key), None)
        self.query_one("#ov-chart").border_title = (row or {}).get("name") or key or "Account"
        out = self.query_one("#acct-text", Static)
        if row is None:
            out.update(Text(f"{key}: its gateway publishes it no more (stopped?).", style=DIM))
            return
        hist = self.data.get("account_nav")
        hist = hist[1] if hist and hist[0] == key else []
        out.update(account_view(row, hist, self.tz))

    # ── the chart of the highlighted strategy ────────────────────────────────
    def highlighted_strategy(self) -> Optional[str]:
        """The Overview's highlighted strategy key (None when there is none)."""
        table = self.query_one("#t-strat", DataTable)
        i = table.cursor_row
        if not self._strategy_keys or i < 0 or i >= len(self._strategy_keys):
            return None
        key = self._strategy_keys[i]
        return None if key == NEW_ROW or key.startswith(GW_ROW) else key

    def chart_state(self) -> dict:
        """Where the browser page draws the chart: the chart pane's content,
        in terminal cells, while the Overview is on screen with a strategy
        highlighted and no dialog open."""
        key = self.highlighted_strategy() if self.main_shown else None
        s = ((self.data or {}).get("strategies") or {}).get(key or "")
        show = (bool(key) and s is not None and s.assigned
                and self.right_tab in (TAB_CHART, TAB_PNL) and self.right_mode == "strategy"
                and self.query_one("#main", ContentSwitcher).current == "overview")
        if not show:
            return {"v": 1, "show": False}
        r = self.query_one("#ov-chart-body").content_region
        return {"v": 1, "show": r.width > 4 and r.height > 3, "key": key,
                "view": "pnl" if self.right_tab == TAB_PNL else "chart",
                "ws": str(self.ws.root), "x": r.x, "y": r.y,
                "w": r.width, "h": r.height, "cols": self.size.width, "rows": self.size.height}

    def sync_chart(self) -> None:
        """Tell the browser page (only there) when the chart's place or
        strategy changed."""
        if not WEB or not self.is_running:
            return
        try:
            state = self.chart_state()
        except Exception:                                    # noqa: BLE001 (mid-layout)
            return
        if state == getattr(self, "_chart_sent", None):
            return
        self._chart_sent = state
        self.open_url(CHART_SCHEME + quote(json.dumps(state, separators=(",", ":"))),
                      new_tab=False)

    def render_chart_text(self) -> None:
        """The pane under the chart: in a terminal, the strategy's PnL by day
        as bars (the price chart is the browser version's)."""
        if not self.main_shown or not self.data:
            return
        key = self.highlighted_strategy()
        out = self.query_one("#ov-chart-text", Static)
        box = self.query_one("#ov-chart")
        if self.right_mode == "account":
            return                                 # the pane shows an account
        if key is None or key not in self.data.get("strategies", {}):
            box.border_title = "Overview"
            out.update(Text("Highlight a strategy to chart it.", style=DIM))
            return
        s = self.data["strategies"][key]
        box.border_title = s.label
        if not s.assigned:
            out.update(Text("Unassigned: pick its GATEWAY and SYMBOL on the Settings tab to "
                            "chart it.", style=DIM))
            return
        if WEB:
            out.update(Text("loading the chart…", style=DIM))
            return
        rows = (self.data.get("by_strategy") or {}).get(key) or []
        t = Text()
        t.append(f"{s.market}\n", style="bold")
        t.append("The price chart with the fills is in the browser version "
                 "(atjte panel --web).\n\n", style=DIM)
        if not rows:
            t.append(f"No realized PnL in the last {PNL_DAYS} days.", style=DIM)
            out.update(t)
            return
        cum = 0.0
        for r in rows:
            cum += float(r.get("net") or 0.0)
        t.append(f"cumulative ({PNL_DAYS} days) ", style=DIM).append_text(signed(cum))
        t.append("\n\nPnL BY DAY\n", style=f"bold {DIM}")
        last = rows[-CHART_TEXT_DAYS:]
        peak = max(abs(float(r.get("net") or 0.0)) for r in last) or 1.0
        for r in reversed(last):
            net = float(r.get("net") or 0.0)
            n = max(1, round(abs(net) / peak * 20)) if net else 0
            t.append(f"{r['date'][5:]}  ", style=DIM)
            t.append(f"{net:+10,.2f}  ".replace("-", "−"), style=GREEN if net >= 0 else RED)
            t.append("█" * n + "\n", style=GREEN if net >= 0 else RED)
        out.update(t)

    def action_back(self) -> None:
        from .edit_screen import _Prompt
        for q in self.screen.query(_Prompt):            # Esc closes a question first
            q.dismiss(None)
            return
        if not self.main_shown:
            return
        if self.query_one("#ov-add-menu").has_class("-open"):
            if getattr(self, "_add_level", None) is not None:
                self.fill_add_menu(None)                 # a template's level: back up
            else:
                self.close_add_menu()
            return
        if self.query_one("#main", ContentSwitcher).current in (
                "new-strategy", "about-screen", "settings-screen", "system-screen"):
            self.action_screen(0)


def main(ws=None) -> None:
    # the workspace chosen on the Settings tab (a browser tab's process is
    # started with none: it opens the current one of the list)
    ws = ws if ws is not None else workspaces.resolve()
    workspaces.activate(ws)
    if not WEB:
        apps.run("panel", ws)        # the terminal: the dropdown swaps the app in place
        return
    from atjte.panel.webfix import patch_lone_escape
    patch_lone_escape()       # Esc in a browser tab (webfix)
    StrategyPanelApp(ws).run()
    if WEB:
        # served in a browser tab: on Windows, Textual's input thread stays
        # blocked reading stdin (textual-serve never closes it), so the
        # process would outlive its tab. The app has exited: end it.
        sys.stdout.flush()
        os._exit(0)


#: the TODAY column's currency width (USDC, USDT; USD padded)
CCY_W = 4


def quote_ccy(symbol) -> str:
    """A market's quote currency: ``XYZ-SP500/USDC:USDC`` -> USDC,
    ``XAU/USD:USD-310502`` -> USD; "" when the symbol says none."""
    sym = str(symbol or "")
    if "/" not in sym:
        return ""
    return sym.split("/", 1)[1].split(":", 1)[0].split("-", 1)[0]


if __name__ == "__main__":
    main()

