"""The workspace as the Strategy Panel shows it — pure reads of what atjte
writes, nothing else: no venue, no gateway socket, no database.

- the SINGLE-EXCHANGE strategies (:func:`strategies`): every project under
  ``<workspace>/strategies/`` whose engine is ``single``, one entry per
  strategy folder (``<project>/strategies/<name>/``);
- each one's heartbeat (``bot_state.json``, :func:`status`), report
  (``report/``, :class:`atjte.reporting.Report`), log and settings
  (:func:`settings_sections`, grouped by the imported type's manifest);
- the gateways (:func:`gateways`): ``gateway.json``, the heartbeat
  ``gateway_state.json`` and the accounts' ``account_state.json``.

Every reader is safe on a missing or half-written file.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .. import custom_types as ct
from .. import literals, reporting, runtime, venues

#: a bot rewrites bot_state.json every few seconds
HEARTBEAT_FRESH_S = 15.0
#: a gateway rewrites gateway_state.json every second
GATEWAY_FRESH_S = 8.0
STATE_NAME = "bot_state.json"
GATEWAY_CONFIG = "gateway.json"
GATEWAY_STATE = "gateway_state.json"
ACCOUNTS_NAME = "account_state.json"
MARKETS_NAME = "markets.json"
#: the gateway kinds a Single-Exchange strategy's venue leg can go through
#: (the single engine has one order path: the venue's own gateway)
VENUE_KINDS = ("hyperliquid", "lighter", "ibkr", "exante", "ccxt", "mt5")
#: an MT5 gateway's symbol list (its own file, names only)
MT5_SYMBOLS_NAME = "symbols.json"
#: gateway folders under <workspace>/gateways/ (every kind atjte runs)
GATEWAY_KINDS = ("hyperliquid", "lighter", "ibkr", "exante", "ccxt", "fix", "mt5",
                 "ctrader", "databento", "sim")
#: gateway kinds whose network is a setting the bot's connector passes on
NETWORK_KINDS = {"hyperliquid": "mainnet", "lighter": "mainnet", "ibkr": "live",
                 "exante": "live"}
#: settings whose VALUE is never shown
SECRET = re.compile(r"SECRET|PASSWORD|PASSPHRASE|PRIVATE|API_KEY|TOKEN(?!_NAME)", re.I)
#: stable coins counted as USD in the accounts' total
USD_LIKE = {"USD", "USDC", "USDT", "USDE", "USDH"}


def _read_json(path: Path) -> Optional[dict]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# ── strategies ───────────────────────────────────────────────────────────────
@dataclass
class Strategy:
    key: str                          # "<project>/<strategy folder>"
    project: str
    dir: Path                         # the strategy folder
    project_dir: Path
    type_ref: str                     # its STRATEGY_TYPE ("custom:<name>")
    manifest: Optional[ct.Manifest]
    exchange: str
    symbol: str
    account: str
    unit_label: str
    live_setting: bool                # LIVE_TRADING as the file says
    #: the loopback port of the gateway its project leases (None: no gateway)
    gateway_port: Optional[int] = None

    @property
    def assigned(self) -> bool:
        """Its gateway AND its symbol are set: a new strategy is added
        without either (Main lists it under Unassigned until both are)."""
        return bool(self.symbol and self.exchange and self.gateway_port is not None)

    @property
    def label(self) -> str:
        return self.manifest.label if self.manifest else self.dir.name

    @property
    def settings_file(self) -> Path:
        """The live settings file, else its template (a strategy that never
        ran has only the template; this view never creates the file)."""
        live = self.dir / "strategy_settings.py"
        return live if live.is_file() else self.dir / "strategy_settings_template.py"

    @property
    def market(self) -> str:
        if not self.symbol:
            return "—"
        return f"{self.symbol} · {venue_label(self.exchange)}"


def venue_label(exchange_id: str) -> str:
    try:
        return venues.label(exchange_id)
    except ValueError:
        return exchange_id


def _project_literals(project_dir: Path) -> dict:
    return literals.read_literals(project_dir / "project_settings.py")


def _gateway_port(lit: dict) -> Optional[int]:
    """The gateway port a project's settings route it through (None:
    no gateway — an unassigned project)."""
    opts = lit.get("VENUE_CLIENT_OPTIONS")
    port = opts.get("gateway_port") if isinstance(opts, dict) else None
    if not lit.get("VENUE_CLIENT") or not isinstance(port, int) or isinstance(port, bool):
        return None
    return port


def strategies(ws) -> dict[str, Strategy]:
    """Every Single-Exchange strategy in the workspace, by key, sorted."""
    out: dict[str, Strategy] = {}
    installed = None
    root = ws.strategies_dir
    try:
        projects = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return out
    for proj in projects:
        if not (proj / "project_settings.py").is_file():
            continue
        try:
            if runtime.project_engine(proj) != "single":
                continue
        except Exception:                                    # noqa: BLE001
            continue
        lit = _project_literals(proj)
        sdir = proj / "strategies"
        try:
            folders = sorted(d for d in sdir.iterdir()
                             if d.is_dir() and not d.name.startswith(("_", ".")))
        except OSError:
            continue
        for d in folders:
            sf = d / "strategy_settings.py"
            if not sf.is_file():
                sf = d / "strategy_settings_template.py"
            if not sf.is_file():
                continue
            vals = literals.read_literals(sf, names={"STRATEGY_TYPE", "LIVE_TRADING"})
            ref = str(vals.get("STRATEGY_TYPE") or "")
            manifest = None
            if ct.is_custom(ref):
                if installed is None:
                    installed = ct.installed(ws)
                inst = installed.get(ct.name_of(ref))
                manifest = inst.manifest if inst else None
            key = f"{proj.name}/{d.name}"
            out[key] = Strategy(
                key=key, project=proj.name, dir=d, project_dir=proj, type_ref=ref,
                manifest=manifest,
                exchange=venues.normalise(str(lit.get("EXCHANGE_ID") or "")),
                symbol=str(lit.get("SYMBOL_VENUE") or ""),
                account=str(lit.get("ACCOUNT") or ""),
                unit_label=str(lit.get("UNIT_LABEL") or "units"),
                live_setting=bool(vals.get("LIVE_TRADING")),
                gateway_port=_gateway_port(lit))
    return out


def heartbeat(s: Strategy) -> tuple[Optional[float], dict]:
    """``(age_s, state)`` of the strategy's ``bot_state.json``."""
    f = s.dir / STATE_NAME
    try:
        age = time.time() - f.stat().st_mtime
    except OSError:
        return None, {}
    return age, _read_json(f) or {}


def status(s: Strategy) -> dict:
    """What the Overview shows of one strategy, from its heartbeat: a
    stopped bot's figures are its last heartbeat's (``running`` False)."""
    age, hb = heartbeat(s)
    running = age is not None and age < HEARTBEAT_FRESH_S and bool(hb.get("alive", True))
    risk = hb.get("risk") or {}
    return {"running": running, "hb_age_s": age, "hb": hb,
            "pid": hb.get("pid") if running else None,
            "live": bool(hb.get("live_trading")) if running else s.live_setting,
            "position": _num(hb.get("pos_units")),
            "day_pnl": _num(risk.get("pnl")), "day": risk.get("day"),
            "quoting": hb.get("quoting"), "message": hb.get("message") or "",
            "halted": risk.get("halted")}


def log_tail(s: Strategy, lines: int = 14) -> str:
    """The last lines of the strategy's newest log (``logs/*.log``)."""
    try:
        logs = sorted((s.dir / "logs").glob("*.log"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return ""
    if not logs:
        return ""
    try:
        with open(logs[-1], "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 64 * 1024))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def daily_pnl(s: Strategy, days: int = 30) -> list[dict]:
    """``[{date, net, cum}]`` from the strategy's report, oldest first."""
    try:
        rows = reporting.Report(s.dir).daily_pnl(days).get("days") or []
    except Exception:                                        # noqa: BLE001
        return []
    return [{"date": r["date"], "net": _num(r.get("net")) or 0.0, "cum": _num(r.get("cum"))}
            for r in rows if r.get("date")]


def daily_total(by_strategy: dict[str, list[dict]]) -> list[dict]:
    """The strategies' daily rows summed by date, with a running ``cum``."""
    by_date: dict[str, float] = {}
    for rows in by_strategy.values():
        for r in rows:
            by_date[r["date"]] = by_date.get(r["date"], 0.0) + float(r.get("net") or 0.0)
    out, cum = [], 0.0
    for day in sorted(by_date):
        cum += by_date[day]
        out.append({"date": day, "net": by_date[day], "cum": cum})
    return out


# ── settings ─────────────────────────────────────────────────────────────────
IDENTITY = ("EXCHANGE_ID", "SYMBOL_VENUE", "MARKET_KIND", "ACCOUNT", "UNIT_LABEL")


@dataclass
class Setting:
    name: str
    value: Any
    inherited: bool                   # not in the strategy's file: its default
    label: str = ""
    required: bool = False            # a required input of the type
    #: what it is, which decides how it is edited (:mod:`atjte.panel.edit`):
    #: ``identity`` (the project's market — not here), ``type`` (STRATEGY_TYPE
    #: — not here), ``live`` (LIVE_TRADING), ``input`` (the type's manifest),
    #: ``engine`` (the engine's own, :data:`ENGINE_SPECS`), ``other`` (any
    #: other literal the file sets), ``secret`` (never shown, never edited)
    kind: str = "other"
    #: the rule a new value is checked by (an input's or the engine's)
    spec: Optional[ct.Input] = None
    #: where the value comes from: ``file`` (the strategy's), ``project``,
    #: ``default``
    source: str = "file"
    #: SYMBOL's markets per gateway (:func:`atjte.panel.importer.symbol_choices`)
    options: Optional[dict] = None

    @property
    def editable(self) -> bool:
        return self.kind in ("live", "input", "engine", "other", "gateway", "symbol")

    @property
    def missing(self) -> bool:
        """A required input still unset: the bot refuses to start."""
        return self.required and self.value is None

    @property
    def shown(self) -> str:
        """The value as the panel shows it: a string without its quotes."""
        text = self.value if isinstance(self.value, str) else repr(self.value)
        if SECRET.search(self.name) and self.value not in (None, ""):
            return "•••"
        return text


#: the single engine's own settings the panel edits, as input specs (the
#: same check as a type's inputs). ``optional``: None is a value (unset).
#: Its reporting cadences and the panel lease are left to the file.
ENGINE_SPECS: tuple[ct.Input, ...] = (
    ct.Input("CLOSE_ONLY", "boolean", "Close only (only orders that reduce the position)",
             default=False, has_default=True),
    ct.Input("MAX_POSITION_UNITS", "number", "Max long (base units)", optional=True,
             has_default=True, minimum=0, help="A LIVE start needs it."),
    ct.Input("MAX_SHORT_UNITS", "number", "Max short (base units, positive)", optional=True,
             has_default=True, minimum=0, help="None = the same as the max long."),
    ct.Input("MAX_DAILY_LOSS_USD", "number", "Daily loss limit (quote currency)",
             optional=True, has_default=True, minimum=0,
             help="The risk day's mark-to-market loss that stops entries. A LIVE start needs it."),
    ct.Input("MAX_DAILY_VOLUME_USD", "number", "Daily volume limit (quote currency)",
             optional=True, has_default=True, minimum=0,
             help="The risk day's traded notional that stops entries. None = no limit."),
    ct.Input("BASE_INVENTORY_UNITS", "number", "Base inventory (spot, base units)",
             default=0.0, has_default=True, minimum=0,
             help="Base coin held on a spot account that is not this bot's position."),
    ct.Input("REQUOTE_MIN_MOVE", "number", "Re-quote threshold (price points)", default=0.0,
             has_default=True, minimum=0),
    ct.Input("ORDER_OPS_PER_S", "number", "Order operations per second", default=2.0,
             has_default=True, minimum=0.1, maximum=50),
    ct.Input("QUOTE_INTERVAL_S", "number", "Loop interval (s)", default=1.0, has_default=True,
             minimum=0.05, maximum=60),
    ct.Input("VENUE_TICKER_STALE_S", "number", "Ticker stale after (s)", default=30.0,
             has_default=True, minimum=1, maximum=3600),
    ct.Input("POSITION_READ_S", "number", "Position read-back every (s)", default=30.0,
             has_default=True, minimum=1, maximum=3600),
)
ENGINE_SECTION = "Engine settings"
_BASE_SETTINGS = Path(ct.__file__).resolve().parent / "engines" / "single" / "base_settings.py"


def engine_defaults() -> dict:
    """The single engine's defaults (its ``base_settings.py``, read as literals)."""
    return literals.read_literals(_BASE_SETTINGS)


def resolved(s: Strategy) -> dict:
    """The values the bot would run: the engine's defaults, the project's
    file, the strategy's file (the later winning), and the type's input
    defaults where nothing sets one."""
    out = dict(engine_defaults())
    out.update(_project_literals(s.project_dir))
    own = literals.read_literals(s.settings_file)
    if s.manifest is not None:
        for inp in s.manifest.inputs:
            if inp.name not in own and inp.has_default and inp.name not in out:
                out[inp.name] = inp.default
    out.update(own)
    return out


def settings_sections(s: Strategy, ws=None) -> list[tuple[str, list[Setting]]]:
    """The strategy's settings in sections: its market (the project's
    identity and gateway), then the imported type's inputs grouped by their
    manifest ``category`` in manifest order, then whatever else the file
    sets. A value the file does not set is the input's default
    (``inherited``)."""
    proj = _project_literals(s.project_dir)
    own = literals.read_literals(s.settings_file)
    out: list[tuple[str, list[Setting]]] = []
    shown_identity = IDENTITY
    market: list[Setting] = []
    if ws is not None:
        # the gateway and the symbol are chosen here (New Strategy adds a
        # strategy with neither): any gateway it can trade through, then one
        # of that gateway's markets; the venue, account and market kind follow
        from .importer import gateway_choices, symbol_choices
        cur, names = gateway_choices(ws, s.project_dir)
        market.append(Setting("GATEWAY", cur, False, "Gateway", kind="gateway",
                              spec=ct.Input("GATEWAY", "choice", label="Gateway",
                                            choices=tuple(names), optional=True,
                                            help="the gateway the bot trades through"),
                              source="project"))
        sym = str(proj.get("SYMBOL_VENUE") or "") or None
        market.append(Setting("SYMBOL", sym, False, "Symbol", kind="symbol",
                              spec=ct.Input("SYMBOL", "text", label="Symbol", optional=True,
                                            help="the market the bot trades"),
                              source="project", options=symbol_choices(ws, s.project_dir)))
        shown_identity = tuple(n for n in IDENTITY if n != "SYMBOL_VENUE")
    market += [Setting(n, proj[n], False, kind="identity", source="project")
               for n in shown_identity if n in proj]
    if proj.get("SAVED_STRATEGY"):
        market.append(Setting("SAVED_STRATEGY", proj["SAVED_STRATEGY"], False,
                              "Made from saved strategy",
                              kind="identity", source="project"))
    opts = proj.get("VENUE_CLIENT_OPTIONS")
    if isinstance(opts, dict):
        market.append(Setting("gateway port", opts.get("gateway_port"), False,
                              kind="identity", source="project"))
        if opts.get("network"):
            market.append(Setting("network", opts.get("network"), False,
                                  kind="identity", source="project"))
    out.append(("Market", market))
    seen = set(IDENTITY) | {"STRATEGY_TYPE"}
    head = []
    if "STRATEGY_TYPE" in own:
        head.append(Setting("STRATEGY_TYPE", own["STRATEGY_TYPE"], False, kind="type"))
    live_src = "file" if "LIVE_TRADING" in own else "project" if "LIVE_TRADING" in proj \
        else "default"
    head.append(Setting("LIVE_TRADING", bool(own.get("LIVE_TRADING", proj.get("LIVE_TRADING",
                                                                             False))),
                        live_src != "file", "Live trading (False = DRY RUN)", kind="live",
                        spec=ct.Input("LIVE_TRADING", "boolean", default=False,
                                      has_default=True), source=live_src))
    seen.add("LIVE_TRADING")
    if head:
        out.append(("Strategy", head))
    if s.manifest is not None:
        groups: dict[str, list[Setting]] = {}
        for inp in s.manifest.inputs:
            cat = inp.category or "Inputs"
            if inp.name in own:
                st = Setting(inp.name, own[inp.name], False, inp.label, inp.required,
                             kind="input", spec=inp)
            else:
                st = Setting(inp.name, inp.default if inp.has_default else None, True,
                             inp.label, inp.required, kind="input", spec=inp,
                             source="default")
            groups.setdefault(cat, []).append(st)
            seen.add(inp.name)
        out.extend(groups.items())
    # the engine's own limits the type does not already declare as inputs
    base = engine_defaults()
    engine = []
    for spec in ENGINE_SPECS:
        if spec.name in seen:
            continue
        if spec.name in own:
            v, src = own[spec.name], "file"
        elif spec.name in proj:
            v, src = proj[spec.name], "project"
        else:
            v, src = base.get(spec.name, spec.default), "default"
        engine.append(Setting(spec.name, v, src != "file", spec.label, kind="engine",
                              spec=spec, source=src))
        seen.add(spec.name)
    if engine:
        out.append((ENGINE_SECTION, engine))
    rest = [Setting(n, v, False, kind="secret" if SECRET.search(n) else "other")
            for n, v in own.items() if n not in seen]
    if rest:
        out.append(("Other settings in the file", rest))
    return out


# ── gateways ─────────────────────────────────────────────────────────────────
@dataclass
class Gateway:
    kind: str                         # its folder under gateways/
    name: str
    dir: Path
    config: dict
    state_age_s: Optional[float]
    state: dict
    accounts_doc: Optional[dict] = None
    error: str = ""

    @property
    def running(self) -> bool:
        return self.state_age_s is not None and self.state_age_s < GATEWAY_FRESH_S

    @property
    def exchange(self) -> str:
        """The venue it serves: a CCXT gateway's ``exchange``, else its kind's."""
        if self.kind == "ccxt":
            return venues.normalise(str(self.config.get("exchange") or ""))
        if self.kind == "fix":
            return venues.normalise(str(self.config.get("venue") or "kraken"))
        return self.kind

    @property
    def port(self) -> Optional[int]:
        p = self.config.get("listen_port")
        return int(p) if isinstance(p, (int, float)) else None

    @property
    def network(self) -> str:
        n = self.config.get("network")
        if n:
            return str(n)
        if self.config.get("testnet") or self.config.get("sandbox"):
            return "testnet"
        return NETWORK_KINDS.get(self.kind, "")

    @property
    def accounts(self) -> list[str]:
        out = []
        for a in self.config.get("accounts") or []:
            if isinstance(a, str):
                out.append(a)
            elif isinstance(a, dict) and a.get("name"):
                out.append(str(a["name"]))
        return out

    @property
    def clients(self) -> Optional[int]:
        c = self.state.get("clients") if self.running else None
        return len(c) if isinstance(c, (list, dict)) else None

    def markets(self) -> Optional[list[dict]]:
        """The markets it listed at its last start (``markets.json``), or
        None when it writes no such list (a CCXT gateway) or has not yet."""
        if self.kind == "mt5":
            # the terminal's symbols (names only): every one a CFD, traded as
            # a contract market
            doc = _read_json(self.dir / MT5_SYMBOLS_NAME) or {}
            names = doc.get("symbols")
            if not isinstance(names, list):
                return None
            return [{"symbol": str(n), "kind": "swap"} for n in names if n]
        doc = _read_json(self.dir / MARKETS_NAME)
        if doc is None:
            return None
        rows = doc.get("markets")
        if isinstance(rows, dict):
            rows = [dict(v, symbol=k) if isinstance(v, dict) else {"symbol": k}
                    for k, v in rows.items()]
        return [r for r in rows or [] if isinstance(r, dict) and r.get("symbol")]

    def log_tail(self, lines: int = 12) -> str:
        try:
            logs = sorted((self.dir / "logs").glob("gateway_*.log"),
                          key=lambda p: p.stat().st_mtime)
            if not logs:
                return ""
            text = logs[-1].read_text(encoding="utf-8", errors="replace")[-32 * 1024:]
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])


def gateways(ws) -> list[Gateway]:
    """Every gateway folder in the workspace (``<kind>/<name>/gateway.json``)."""
    out = []
    root = ws.gateways_dir
    for kind in GATEWAY_KINDS:
        try:
            folders = sorted(d for d in (root / kind).iterdir() if d.is_dir())
        except OSError:
            continue
        for d in folders:
            cfg_path = d / GATEWAY_CONFIG
            if not cfg_path.is_file():
                continue
            cfg = _read_json(cfg_path)
            st = _read_json(d / GATEWAY_STATE) or {}
            t = st.get("t")
            age = (time.time() - float(t)) if isinstance(t, (int, float)) else None
            g = Gateway(kind, str((cfg or {}).get("name") or d.name), d, cfg or {}, age, st,
                        _read_json(d / ACCOUNTS_NAME),
                        "" if cfg is not None else "gateway.json does not parse")
            out.append(g)
    return out


def strategy_gateways(strats: dict, gws: list[Gateway]) -> dict[str, str]:
    """Per strategy key: the gateway it trades through (its project's
    venue gateway, by port), or nothing when none matches."""
    out = {}
    for key, s in strats.items():
        port = s.gateway_port
        if port is None or not s.exchange:
            continue
        g = next((g for g in for_venue(gws, s.exchange) if g.port == port), None)
        if g is not None:
            out[key] = g.name
    return out


def for_venue(gws: list[Gateway], exchange_id: str) -> list[Gateway]:
    """The gateways a Single-Exchange strategy on *exchange_id* can trade
    through: the venue's own gateway kind (a CCXT gateway on its exchange)."""
    ex = venues.normalise(exchange_id)
    kinds = [k for k in venues.gateway_kinds(ex) if k in VENUE_KINDS]
    return [g for g in gws if not g.error and g.kind in kinds
            and (g.kind != "ccxt" or g.exchange == ex)]


def account_rows(gws: list[Gateway]) -> list[dict]:
    """One row per (gateway, account) a gateway publishes, then a TOTAL per
    currency (the USD stable coins counted as USD). A stopped gateway removes
    its file, so a row is always a running gateway's."""
    rows = []
    for g in gws:
        doc = g.accounts_doc or {}
        for a in doc.get("accounts") or []:
            bal = a.get("balances") or []
            ccy = str((bal[0] or {}).get("currency") or "") if bal else ""
            margin = a.get("margin") or {}
            summ = a.get("summary") or {}
            rows.append({"name": f"{g.name} · {a.get('account') or '—'}", "ccy": ccy,
                         "key": f"{g.name}/{a.get('account') or ''}", "gateway": g.name,
                         "kind": g.kind, "t": _num(doc.get("t")), "raw": a,
                         "equity": _num(a.get("equity")),
                         "used": _num(margin.get("used")), "free": _num(margin.get("free")),
                         "upnl": _num(summ.get("upnl")),
                         "positions": summ.get("positions"), "orders": summ.get("orders"),
                         "foreign": summ.get("foreign_orders"),
                         "errors": sorted((a.get("errors") or {}).keys())})
    by_ccy: dict[str, list[dict]] = {}
    for r in rows:
        ccy = r["ccy"].upper()
        by_ccy.setdefault("USD" if ccy in USD_LIKE else ccy or "?", []).append(r)
    totals = []
    for ccy, rs in sorted(by_ccy.items()):
        eq = [r["equity"] for r in rs if r["equity"] is not None]
        up = [r["upnl"] for r in rs if r["upnl"] is not None]
        totals.append({"name": f"TOTAL {ccy}", "total": True, "ccy": ccy,
                       "equity": sum(eq) if eq else None, "upnl": sum(up) if up else None})
    return rows + totals


# ── daily NAV snapshots ──────────────────────────────────────────────────────
#: the panel's own record of each account's NAV by day: the last equity a
#: running gateway published that day (in the workspace's timezone)
NAV_NAME = "nav_daily.json"
NAV_KEEP_DAYS = 400
NAV_WRITE_S = 60.0
_nav_written: dict[str, float] = {}


def nav_path(ws) -> Path:
    return ws.data_dir / "strategy_panel" / NAV_NAME


def _nav_read(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def record_nav(ws, rows: list[dict], day: str, now: Optional[float] = None) -> bool:
    """Today's snapshot of each account row (*day* = ``YYYY-MM-DD``): kept in
    :func:`nav_path`, written at most every :data:`NAV_WRITE_S` seconds
    unless a day is new. Read-merge-write (every browser tab is a process of
    its own). Returns whether it wrote."""
    now = time.time() if now is None else now
    snap = {r["key"]: {"nav": r["equity"], "ccy": r.get("ccy") or "", "t": now}
            for r in rows if not r.get("total") and r.get("key") and r.get("equity") is not None}
    if not snap:
        return False
    path = nav_path(ws)
    doc = _nav_read(path)
    new_day = any(day not in (doc.get(k) or {}) for k in snap)
    if not new_day and now - _nav_written.get(str(path), 0.0) < NAV_WRITE_S:
        return False
    for k, v in snap.items():
        days = doc.setdefault(k, {})
        days[day] = v
        for old in sorted(days)[:-NAV_KEEP_DAYS]:
            days.pop(old, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    _nav_written[str(path)] = now
    return True


def nav_history(ws, key: str) -> list[dict]:
    """``[{date, nav, ccy}]`` of one account, oldest first."""
    days = _nav_read(nav_path(ws)).get(key) or {}
    return [{"date": d, "nav": _num(v.get("nav")), "ccy": v.get("ccy") or ""}
            for d, v in sorted(days.items()) if isinstance(v, dict)]
