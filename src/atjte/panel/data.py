"""The workspace as the Strategy Panel shows it — pure reads of what atjte
writes, nothing else: no venue, no gateway socket, no database.

- the strategies (:func:`strategies`): every project under
  ``<workspace>/strategies/`` on the ``single`` engine, and (2026-12-18)
  every ``arb`` project running an imported CROSS-EXCHANGE type, one entry
  per strategy folder (``<project>/strategies/<name>/``);
- each one's heartbeat (``bot_state.json``, :func:`status`), report
  (``report/``, :class:`atjte.reporting.Report`), log and settings
  (:func:`settings_sections`, grouped by the imported type's manifest);
- the gateways (:func:`gateways`): ``gateway.json``, the heartbeat
  ``gateway_state.json`` and the accounts' ``account_state.json``.

Every reader is safe on a missing or half-written file.
"""
from __future__ import annotations

import json
import os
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
                 "ctrader", "databento", "sim", "atjfeed")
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
    #: ... and its address: 127.0.0.1, or a remote gateway's Tailscale address
    gateway_host: str = "127.0.0.1"
    #: the other markets it trades (its type's "market_inputs" values, the
    #: perp of a carry, say): shown beside its symbol
    extra_symbols: tuple = ()
    #: the name the user gave it on Main (:func:`set_display_name`); "" = its
    #: template's label
    display_name: str = ""
    #: its project's engine: "single", or "arb" (a Cross-Exchange type)
    engine: str = "single"
    #: a Cross-Exchange strategy's hedge: its symbol and the hedge client's port
    hedge_symbol: str = ""
    hedge_port: Optional[int] = None

    @property
    def cross(self) -> bool:
        return self.engine == "arb"

    @property
    def assigned(self) -> bool:
        """Its gateway AND its symbol are set (a Cross-Exchange one: its
        hedge gateway and hedge symbol too): a new strategy is added
        without either (Main lists it under Unassigned until all are)."""
        venue = bool(self.symbol and self.exchange and self.gateway_port is not None)
        if not self.cross:
            return venue
        return venue and bool(self.hedge_symbol) and self.hedge_port is not None

    @property
    def label(self) -> str:
        if self.display_name:
            return self.display_name
        return self.manifest.label if self.manifest else self.dir.name

    @property
    def type_label(self) -> str:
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
        syms = " + ".join((self.symbol,) + tuple(self.extra_symbols))
        hedge = f" vs {self.hedge_symbol}" if self.cross and self.hedge_symbol else ""
        return f"{syms} · {venue_label(self.exchange)}{hedge}"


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


def _gateway_host(lit: dict) -> str:
    opts = lit.get("VENUE_CLIENT_OPTIONS")
    h = opts.get("gateway_host") if isinstance(opts, dict) else None
    return str(h).strip() if isinstance(h, str) and h.strip() else "127.0.0.1"


def same_host(a: str, b: str) -> bool:
    """One gateway address: equal, or both loopback."""
    from ..gateways.remote import is_loopback
    a, b = str(a or "").strip(), str(b or "").strip()
    return a == b or (is_loopback(a) and is_loopback(b))


def strategies(ws) -> dict[str, Strategy]:
    """Every Single-Exchange strategy in the workspace, and every
    Cross-Exchange one (an arb project running an imported
    ``cross_exchange`` type), by key, sorted."""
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
            engine = runtime.project_engine(proj)
        except Exception:                                    # noqa: BLE001
            continue
        if engine not in ("single", "arb"):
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
            # an arb project: only one running an imported Cross-Exchange
            # type (the library's own arb types have no manifest to edit by)
            if engine == "arb" and (manifest is None or manifest.base != "cross_exchange"):
                continue
            key = f"{proj.name}/{d.name}"
            extra: list[str] = []
            for name in market_inputs(manifest):
                inp = manifest.input(name)
                v = literals.read_literals(sf, names={name}).get(name)
                if v is None and inp is not None and inp.has_default:
                    v = inp.default
                if v:
                    extra.append(str(v))
            out[key] = Strategy(
                key=key, project=proj.name, dir=d, project_dir=proj, type_ref=ref,
                manifest=manifest,
                exchange=venues.normalise(str(lit.get("EXCHANGE_ID") or "")),
                symbol=str(lit.get("SYMBOL_VENUE") or ""),
                account=str(lit.get("ACCOUNT") or ""),
                unit_label=str(lit.get("UNIT_LABEL") or "units"),
                live_setting=bool(vals.get("LIVE_TRADING")),
                gateway_port=_gateway_port(lit), gateway_host=_gateway_host(lit),
                extra_symbols=tuple(extra),
                display_name=display_name(proj),
                engine=engine,
                hedge_symbol=str(lit.get("SYMBOL_MT5") or "") if engine == "arb" else "",
                hedge_port=_hedge_port(lit) if engine == "arb" else None)
    return out


def _hedge_port(lit: dict) -> Optional[int]:
    """A Cross-Exchange project's hedge client port (None: no hedge gateway)."""
    opts = lit.get("MT5_CLIENT_OPTIONS")
    p = opts.get("gateway_port") if isinstance(opts, dict) else None
    if not lit.get("MT5_CLIENT") or not isinstance(p, int) or isinstance(p, bool):
        return None
    return p


#: the panel's own notes on a project (its display name): in the project
#: folder, so a rename, duplicate or archive carries them
PANEL_FILE = "panel.json"
MAX_NAME = 60


def display_name(project_dir: Path) -> str:
    doc = _read_json(Path(project_dir) / PANEL_FILE) or {}
    v = doc.get("name") if isinstance(doc, dict) else None
    return v.strip()[:MAX_NAME] if isinstance(v, str) else ""


def set_display_name(project_dir: Path, name: str) -> None:
    """The name Main shows for the project's strategy ("" = its template's
    label again)."""
    name = " ".join(str(name or "").split())[:MAX_NAME]
    f = Path(project_dir) / PANEL_FILE
    doc = _read_json(f) or {}
    doc = doc if isinstance(doc, dict) else {}
    if name:
        doc["name"] = name
    else:
        doc.pop("name", None)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, f)


_REPORTS: dict = {}


def period_pnl(s: Strategy, now: Optional[float] = None) -> dict:
    """Realized PnL month to date and year to date (the workspace's days),
    over the strategy's market and every extra leg it trades."""
    from .. import clock
    today = clock.day_key(now)
    month, year = today[:7], today[:4]
    folders = [s.dir]
    legs = s.dir / "legs"
    if legs.is_dir():
        folders += [d for d in sorted(legs.iterdir()) if d.is_dir()]
    mtd = ytd = 0.0
    seen = False
    for folder in folders:
        rep = _REPORTS.get(folder)
        if rep is None:
            rep = _REPORTS[folder] = reporting.Report(folder)
        try:
            rows = rep.daily_pnl().get("days") or []
        except Exception:                                    # noqa: BLE001
            continue
        for r in rows:
            d = str(r.get("date") or "")
            net = _num(r.get("net"))
            if not d.startswith(year) or net is None:
                continue
            seen = True
            ytd += net
            if d.startswith(month):
                mtd += net
    return {"mtd": mtd if seen else 0.0, "ytd": ytd if seen else 0.0}


def heartbeat(s: Strategy) -> tuple[Optional[float], dict]:
    """``(age_s, state)`` of the strategy's ``bot_state.json`` (the arb
    engine's in the single engine's terms, :func:`arb_heartbeat`)."""
    f = s.dir / STATE_NAME
    try:
        age = time.time() - f.stat().st_mtime
    except OSError:
        return None, {}
    hb = _read_json(f) or {}
    if isinstance(hb, dict) and "quoting" not in hb and isinstance(hb.get("mt5"), dict):
        hb = arb_heartbeat(hb)
    return age, hb


def arb_heartbeat(hb: dict) -> dict:
    """The arb engine's heartbeat with the single engine's keys the panel
    reads added: ``quoting`` / ``message`` (its gates: the session, the
    hedge's quote and health, a halt, a position fault), ``orders`` (its
    resting ``quotes``) and ``intended`` (what it wants to rest: the
    quotes, or a dry run's ``intents_dry_run``). Nothing it has is changed."""
    out = dict(hb)
    why = []
    if hb.get("session_open") is False:
        why.append("session closed")
    if hb.get("mt5_quote_stale"):
        why.append("hedge quote stale")
    if hb.get("hedge_halt"):
        why.append(f"hedge halted: {hb['hedge_halt']}")
    elif hb.get("hedge_ok") is False and hb.get("hedge_enabled", True):
        why.append("hedge not OK")
    un = hb.get("unhedged")
    if isinstance(un, dict) and un.get("alarm"):
        why.append(f"unhedged {un.get('drift_units')} for {un.get('seconds')} s")
    if hb.get("position_fault"):
        why.append("position fault: the venue read contradicts the fills")
    out["quoting"] = not why
    out["message"] = "; ".join(why)
    rows = [{"key": k, "side": q.get("side"), "price": q.get("price"),
             "size": q.get("amount"), "id": q.get("order_id"), "purpose": q.get("purpose")}
            for k, q in (hb.get("quotes") or {}).items() if isinstance(q, dict)]
    out["orders"] = rows
    dry = hb.get("intents_dry_run")
    out["intended"] = ([{"key": k, "side": q.get("side"), "price": q.get("price"),
                         "size": q.get("amount"), "purpose": q.get("purpose")}
                        for k, q in dry.items() if isinstance(q, dict)]
                       if isinstance(dry, dict) else rows)
    return out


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
            # no month / year to date here: period_pnl replays every fill of
            # the strategy, and status() runs for every bot every refresh
            # (2026-12-16: 77% of a 3.5 s refresh, which runs every 2 s)
            # the strategy's own warnings (its state()'s "warnings": a perp
            # near expiry, say): shown over every tab while it runs
            "warnings": [str(w) for w in ((hb.get("custom") or {}).get("warnings") or [])
                         if w][:3] if running else [],
            **dict(zip(("quoting", "message"), quoting_state(hb))),
            "halted": risk.get("halted")}


def quoting_state(hb: dict) -> tuple[Optional[bool], str]:
    """``(quoting, message)`` from a heartbeat. The engine's ``quoting`` is
    its gate only (feed, venue, ...): a bot CLOSE-ONLY (``CLOSE_ONLY``, a
    daily loss or volume limit reached) still says True. Close-only with no
    order wanted is not quoting; with one (an exit) it quotes, the reason
    said."""
    quoting, message = hb.get("quoting"), str(hb.get("message") or "")
    reasons = [str(r) for r in (hb.get("close_only_reasons") or []) if r]
    if quoting and reasons:
        why = "; ".join(reasons)
        if not hb.get("intended"):
            return False, f"close-only, nothing to close ({why})"
        return True, f"close-only, exits only ({why})"
    return quoting, message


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
        return self.kind in ("live", "input", "engine", "other", "gateway", "symbol", "name",
                             "hedge_gateway", "hedge_symbol")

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
    ct.Input("DAILY_VOLUME_ACTION", "choice", "Past the daily volume limit",
             choices=("close_only", "stop"), default="close_only", has_default=True,
             help="close_only: exits only until the next risk day; stop: every order "
                  "pulled, no trading until the bot restarts."),
    ct.Input("BASE_INVENTORY_UNITS", "number", "Base inventory (spot, base units)",
             default=0.0, has_default=True, minimum=0,
             help="Base coin held on a spot account that is not this bot's position."),
    ct.Input("REQUOTE_MIN_MOVE", "number", "Re-quote threshold (price points)", default=0.0,
             has_default=True, minimum=0),
    ct.Input("MAX_ORDER_ERRORS_IN_A_ROW", "number", "Stop after order errors in a row",
             default=10, has_default=True, minimum=0, maximum=1000,
             help="Failed order operations in a row (place, amend, IOC, market) that stop "
                  "the bot, pulling its orders. An order the venue takes resets the count. "
                  "0 = never."),
    ct.Input("AMEND_NONBLOCKING", "boolean", "Amend without waiting for the reply",
             default=False, has_default=True,
             help="Send an amend and go on: both sides re-price at once, and a price "
                  "that moves meanwhile goes out once the reply is in (one amend per "
                  "order in flight)."),
    ct.Input("RATE_LIMIT_PAUSE_S", "number", "Pause after a venue rate limit (s)",
             default=15.0, has_default=True, minimum=0, maximum=3600,
             help="When the venue refuses an order for its rate limit: every order is "
                  "pulled and nothing is quoted for this long. Not counted as an order "
                  "error. 0 = off (the refusal counts as an error)."),
    ct.Input("RATE_COUNTER_MAX", "number", "Venue rate counter limit (points)",
             default=0.0, has_default=True, minimum=0, maximum=10000,
             help="The venue's order-rate counter for this pair, tracked by the bot: an "
                  "order or amend adds 1, a cancel of a young order more. Amends and new "
                  "orders wait while it is full; cancels always go. Kraken: Starter 60, "
                  "Intermediate 125, Pro 180. 0 = not tracked."),
    ct.Input("RATE_COUNTER_DECAY_PER_S", "number", "Venue rate counter drain (points/s)",
             default=2.34, has_default=True, minimum=0.01, maximum=1000,
             help="Kraken: Starter 1, Intermediate 2.34, Pro 3.75."),
    ct.Input("RATE_COUNTER_RESERVE", "number", "Venue rate counter reserve (points)",
             default=10.0, has_default=True, minimum=0, maximum=1000,
             help="Points kept free below the limit, for the cancels that pull orders."),
    ct.Input("ORDER_OPS_PER_S", "number", "Order operations per second", default=2.0,
             has_default=True, minimum=0.1, maximum=50),
    ct.Input("POLL_INTERVAL_S", "number", "Poll interval (s): cancels only", default=1.0,
             has_default=True,
             minimum=0.05, maximum=60),
    ct.Input("VENUE_TICKER_STALE_S", "number", "Ticker stale after (s)", default=30.0,
             has_default=True, minimum=1, maximum=3600),
    ct.Input("POSITION_READ_S", "number", "Position read-back every (s)", default=15.0,
             has_default=True, minimum=1, maximum=3600),
)
ENGINE_SECTION = "Engine settings"
#: section names shown under another (older types' manifest categories)
SECTION_ALIASES = {"Maximum Loss Settings": "Risk Limits"}
#: engine settings shown in the Strategy section (beside LIVE_TRADING)
STRATEGY_SECTION_ENGINE = ("CLOSE_ONLY",)
_BASE_SETTINGS = Path(ct.__file__).resolve().parent / "engines" / "single" / "base_settings.py"
_ARB_BASE_SETTINGS = Path(ct.__file__).resolve().parent / "engines" / "arb" / "base_settings.py"


def hidden_engine_settings(m) -> frozenset:
    """The engine settings a strategy type leaves off its form: its
    manifest's ``hide_engine_settings`` (names of :data:`ENGINE_SPECS`)."""
    raw = getattr(m, "raw", None) or {}
    names = raw.get("hide_engine_settings") if isinstance(raw, dict) else None
    if not isinstance(names, list):
        return frozenset()
    return frozenset(str(n) for n in names) & {sp.name for sp in ENGINE_SPECS}


def engine_setting_sections(m) -> dict:
    """Engine settings a strategy type shows in one of its own sections
    rather than under Engine settings: its manifest's
    ``engine_settings_sections`` (``{name of ENGINE_SPECS: section}``)."""
    raw = getattr(m, "raw", None) or {}
    where = raw.get("engine_settings_sections") if isinstance(raw, dict) else None
    if not isinstance(where, dict):
        return {}
    names = {sp.name for sp in ENGINE_SPECS}
    return {str(k): SECTION_ALIASES.get(str(v), str(v)) for k, v in where.items()
            if str(k) in names and isinstance(v, str) and v.strip()}


def engine_defaults(engine: str = "single") -> dict:
    """An engine's defaults (its ``base_settings.py``, read as literals)."""
    return literals.read_literals(_ARB_BASE_SETTINGS if engine == "arb" else _BASE_SETTINGS)


def engine_specs(engine: str = "single") -> tuple:
    """The engine settings the form offers: :data:`ENGINE_SPECS`, for the
    arb engine only those it has (its daily limits, close-only …: not the
    single engine's caps or order pacing, which it does not read)."""
    if engine != "arb":
        return ENGINE_SPECS
    have = engine_defaults("arb")
    return tuple(sp for sp in ENGINE_SPECS if sp.name in have)


def resolved(s: Strategy) -> dict:
    """The values the bot would run: the engine's defaults, the project's
    file, the strategy's file (the later winning), and the type's input
    defaults where nothing sets one."""
    out = dict(engine_defaults(s.engine))
    out.update(_project_literals(s.project_dir))
    own = literals.read_literals(s.settings_file)
    if s.manifest is not None:
        for inp in s.manifest.inputs:
            if inp.name not in own and inp.has_default and inp.name not in out:
                out[inp.name] = inp.default
    out.update(own)
    return out


def market_inputs(m) -> tuple[str, ...]:
    """The type's inputs that name another market it trades (manifest
    ``market_inputs``): shown in the Market section under its symbol, and
    beside the symbol in the strategies list."""
    if m is None:
        return ()
    raw = (getattr(m, "raw", None) or {}).get("market_inputs") or []
    return tuple(n for n in raw if isinstance(n, str) and m.input(n) is not None)


def market_input_choices(ws, s: Strategy, name: str) -> Optional[list[str]]:
    """The markets the project's gateway lists for the market input *name*:
    of the kinds its manifest entry gives (``"market_kind": "swap"`` or a
    list, e.g. ``["swap", "future"]``; any kind without one). None when the
    gateway lists none (its symbol is then typed)."""
    from .importer import _kind_of, project_gateway
    g = project_gateway(ws, s.project_dir)
    rows = g.markets() if g is not None else None
    if rows is None:
        return None
    spec = next((i for i in (s.manifest.raw.get("inputs") or [])
                 if isinstance(i, dict) and i.get("name") == name), {})
    kinds = spec.get("market_kind")
    kinds = {kinds} if isinstance(kinds, str) else set(kinds or [])
    kinds.discard("auto")
    return sorted({str(r["symbol"]) for r in rows
                   if not kinds or _kind_of(r) in kinds or not _kind_of(r)})


#: a Cross-Exchange strategy's two legs on Settings: the QUOTE leg (the
#: venue it quotes on) and the HEDGE leg (where every fill is hedged), each
#: in its own section (its gateway, its symbol, the market's identity)
QUOTE_GATEWAY, QUOTE_SYMBOL = "QUOTE_GATEWAY", "QUOTE_SYMBOL"
QUOTE_SECTION, HEDGE_SECTION = "Quote Asset", "Hedge Asset"


def picks(cross: bool) -> str:
    """The Settings picks a strategy needs before it can start, for the
    user: its gateway and symbol, and a Cross-Exchange one's hedge."""
    return (f"{QUOTE_GATEWAY}, {QUOTE_SYMBOL}, HEDGE_GATEWAY and HEDGE_SYMBOL" if cross
            else "GATEWAY and SYMBOL")


def gateway_name(cross: bool) -> str:
    """What Settings calls the venue's gateway."""
    return QUOTE_GATEWAY if cross else "GATEWAY"


def symbol_name(m) -> str:
    """What the Market section calls the strategy's symbol (manifest
    ``symbol_name``, e.g. SPOT_SYMBOL beside a PERP_SYMBOL): SYMBOL."""
    v = (getattr(m, "raw", None) or {}).get("symbol_name") if m is not None else None
    return v if isinstance(v, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", v) else "SYMBOL"


#: a strategy type's own documentation, in its folder (Markdown): the Docs tab
DOCS_FILE = "DOCS.md"


def _md_cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def strategy_docs(s: Strategy, ws=None) -> str:
    """The Docs tab (Markdown): the type's DOCS.md (else its description),
    then every input setting — its name, label, THIS strategy's value and
    what it does (the manifest's help)."""
    m = s.manifest
    out = []
    text = ""
    if m is not None:
        try:
            f = ct.type_dir(m.name, ws) / DOCS_FILE
            text = f.read_text(encoding="utf-8") if f.is_file() else ""
        except (OSError, ValueError):
            text = ""
    if text.strip():
        out.append(text.rstrip())
    else:
        out.append(f"# {m.label if m else s.label}")
        out.append((m.description if m and m.description else
                    "No documentation ships with this strategy type."))
    if m is None or not m.inputs:
        return "\n\n".join(out) + "\n"
    own = literals.read_literals(s.settings_file)
    out.append("## Settings: this strategy's values")
    out.append("The value is the one in this strategy's settings file; *default* marks an "
               "input it does not set. Change them on the Settings tab.")
    by_cat: dict[str, list] = {}
    for inp in m.inputs:
        by_cat.setdefault(inp.category or "Settings", []).append(inp)
    for cat, inps in by_cat.items():
        rows = ["| Setting | Value | What it does |", "|---|---|---|"]
        for inp in inps:
            if inp.name in own:
                val = repr(own[inp.name])
            elif inp.has_default:
                val = f"{inp.default!r} *(default)*"
            else:
                val = "*not set*"
            name = f"**{inp.name}**" + ("" if inp.exposed else " *(not on the form)*")
            what = (inp.text_label + (": " + inp.help if inp.help else "")
                    + (" Required." if inp.required else ""))
            rows.append(f"| {_md_cell(name)} | {_md_cell(val)} | {_md_cell(what)} |")
        out.append(f"### {cat}\n\n" + "\n".join(rows))
    return "\n\n".join(out) + "\n"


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
        # a Cross-Exchange strategy's venue is its QUOTE leg (beside its hedge leg)
        gname = gateway_name(s.cross)
        glabel = "Quote gateway" if s.cross else "Gateway"
        market.append(Setting(gname, cur, False, glabel, kind="gateway",
                              spec=ct.Input(gname, "choice", label=glabel,
                                            choices=tuple(names), optional=True,
                                            help=("the gateway of the venue the bot quotes on"
                                                  if s.cross else
                                                  "the gateway the bot trades through")),
                              source="project"))
        sym = str(proj.get("SYMBOL_VENUE") or "") or None
        sname = QUOTE_SYMBOL if s.cross else symbol_name(s.manifest)
        slabel = "Quote symbol" if s.cross else "Symbol"
        market.append(Setting(sname, sym, False, slabel, kind="symbol",
                              spec=ct.Input(sname, "text", label=slabel, optional=True,
                                            help=("the market the bot quotes" if s.cross
                                                  else "the market the bot trades")),
                              source="project", options=symbol_choices(ws, s.project_dir)))
        shown_identity = tuple(n for n in IDENTITY if n != "SYMBOL_VENUE")
        if s.cross:
            # the hedge: a gateway of the type's platform (MT5, cTrader or an
            # IBKR gateway's hedge side), then one of its hedge symbols
            from .importer import hedge_choices, hedge_symbol_choices
            hcur, hnames = hedge_choices(ws, s.project_dir)
            market.append(Setting("HEDGE_GATEWAY", hcur, False, "Hedge gateway",
                                  kind="hedge_gateway",
                                  spec=ct.Input("HEDGE_GATEWAY", "choice", label="Hedge gateway",
                                                choices=tuple(hnames), optional=True,
                                                help="the gateway every fill is hedged on"),
                                  source="project"))
            # (the project's SYMBOL_MT5: the engine's name for its hedge symbol)
            market.append(Setting("HEDGE_SYMBOL", str(proj.get("SYMBOL_MT5") or "") or None,
                                  False, "Hedge symbol", kind="hedge_symbol",
                                  spec=ct.Input("HEDGE_SYMBOL", "text", label="Hedge symbol",
                                                optional=True,
                                                help="what the hedge trades (MES202703)"),
                                  source="project",
                                  options=hedge_symbol_choices(ws, s.project_dir)))
    moved = market_inputs(s.manifest)
    for name in moved:                    # the type's other markets, under the symbol
        st = _input_setting(s.manifest.input(name), own)
        if ws is not None:
            st.options = {"markets": market_input_choices(ws, s, name)}
        market.append(st)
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
    if s.cross and ws is not None:
        hopts = proj.get("MT5_CLIENT_OPTIONS")
        if isinstance(hopts, dict) and hopts.get("gateway_port"):
            market.append(Setting("hedge port", hopts.get("gateway_port"), False,
                                  kind="identity", source="project"))
    seen = set(IDENTITY) | {"STRATEGY_TYPE", "SYMBOL_MT5"}
    head = []
    # the name Main shows (the panel's, not the bot's: panel.json)
    head.append(Setting("NAME", s.label, not s.display_name, "Name", kind="name",
                        spec=ct.Input("NAME", "text", label="Name", optional=True,
                                      help="the name shown on Main; empty: the "
                                           "template's label"),
                        source="project" if s.display_name else "default"))
    seen.add("NAME")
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
    # ONE section on top: the strategy (name, type, live, close-only), then
    # its market — appended last, below what the engine adds to it. A
    # Cross-Exchange strategy's two legs get their own sections instead,
    # right below: the QUOTE asset (the venue it quotes on) and the HEDGE asset
    out.append(("Strategy", head))
    if s.cross:
        hedge_rows = [x for x in market if x.kind in ("hedge_gateway", "hedge_symbol")
                      or x.name == "hedge port"]
        out.append((QUOTE_SECTION, [x for x in market if x not in hedge_rows]))
        out.append((HEDGE_SECTION, hedge_rows))
        market = []
    groups: dict[str, list[Setting]] = {}
    if s.manifest is not None:
        for inp in s.manifest.inputs:
            if not inp.exposed:              # the type fixes it: not on the form
                seen.add(inp.name)
                continue
            if inp.name in moved:            # shown in the Market section
                seen.add(inp.name)
                continue
            cat = SECTION_ALIASES.get(inp.category, inp.category) or "Inputs"
            groups.setdefault(cat, []).append(_input_setting(inp, own))
            seen.add(inp.name)
        out.extend(groups.items())
    # the engine's own limits the type does not already declare as inputs,
    # less those it hides (manifest "hide_engine_settings": they keep the
    # engine's default; one the file sets shows under the file's other settings)
    base = engine_defaults(s.engine)
    hidden = hidden_engine_settings(s.manifest)
    placed = engine_setting_sections(s.manifest)
    engine = []
    for spec in engine_specs(s.engine):
        if spec.name in seen or spec.name in hidden:
            continue
        if spec.name in own:
            v, src = own[spec.name], "file"
        elif spec.name in proj:
            v, src = proj[spec.name], "project"
        else:
            v, src = base.get(spec.name, spec.default), "default"
        st = Setting(spec.name, v, src != "file", spec.label, kind="engine", spec=spec,
                     source=src)
        if spec.name in STRATEGY_SECTION_ENGINE and head:
            head.append(st)               # the "Strategy" section (the list is in out)
        elif placed.get(spec.name) in groups:
            groups[placed[spec.name]].append(st)   # one of the type's sections (in out)
        else:
            engine.append(st)
        seen.add(spec.name)
    head.extend(market)
    if engine:
        out.append((ENGINE_SECTION, engine))
    rest = [Setting(n, v, False, kind="secret" if SECRET.search(n) else "other")
            for n, v in own.items() if n not in seen]
    if rest:
        out.append(("Other settings in the file", rest))
    return out


def _input_setting(inp, own: dict) -> Setting:
    if inp.name in own:
        return Setting(inp.name, own[inp.name], False, inp.label, inp.required,
                       kind="input", spec=inp)
    return Setting(inp.name, inp.default if inp.has_default else None, True,
                   inp.label, inp.required, kind="input", spec=inp, source="default")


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
    def remote(self) -> Optional[dict]:
        """A REMOTE gateway's ``{host, status_port, source, error}`` (it runs
        on a gateway host: :mod:`atjte.panel.remote_mirror`), else None."""
        r = self.config.get("_remote")
        return r if isinstance(r, dict) else None

    @property
    def host(self) -> str:
        """The address its clients connect to: a remote gateway's Tailscale
        address, a local one's own (127.0.0.1 unless it listens on the
        tailnet)."""
        if self.remote is not None:
            return str(self.remote["host"])
        h = self.state.get("listen_host") if self.running else None
        if h:
            return str(h)
        v = str(self.config.get("listen_host") or "127.0.0.1")
        if v == "tailscale":
            from ..gateways.remote import tailscale_ipv4
            return tailscale_ipv4() or "127.0.0.1"
        return v

    def serves(self, host: str, port: Optional[int]) -> bool:
        """Is it the gateway at *host*:*port*?"""
        return port is not None and self.port == port and same_host(self.host, host)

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
    out += remote_gateways(ws)
    return out


def remote_gateways(ws) -> list[Gateway]:
    """The workspace's REMOTE gateways, from their mirrored folders
    (:mod:`atjte.panel.remote_mirror`, whose poller this starts)."""
    from ..gateways import remote
    from . import remote_mirror
    entries = remote.entries(ws)
    if not entries:
        return []
    remote_mirror.ensure(ws)
    out = []
    for r in entries:
        cfg = {**(_read_json(r.dir / remote_mirror.CONFIG) or {}),
               "name": r.name, "listen_port": r.port, "listen_host": r.host,
               "_remote": {"host": r.host, "status_port": r.status_port, "source": r.source,
                           "error": remote_mirror.error_of(r.dir)}}
        st = _read_json(r.dir / GATEWAY_STATE) or {}
        t = st.get("t")
        age = (time.time() - float(t)) if isinstance(t, (int, float)) else None
        out.append(Gateway(r.kind, r.name, r.dir, cfg, age, st,
                           _read_json(r.dir / ACCOUNTS_NAME)))
    return out


def strategy_gateways(strats: dict, gws: list[Gateway]) -> dict[str, str]:
    """Per strategy key: the gateway it trades through (its project's
    venue gateway, by port), or nothing when none matches."""
    out = {}
    for key, s in strats.items():
        port = s.gateway_port
        if port is None or not s.exchange:
            continue
        g = next((g for g in for_venue(gws, s.exchange) if g.serves(s.gateway_host, port)),
                 None)
        if g is not None:
            out[key] = g.name
    return out


def nav_today(s: Strategy, g: Optional[Gateway], now: Optional[float] = None) -> Optional[dict]:
    """The strategy's ACCOUNT's NAV change today, net of transfers, as its
    gateway publishes it (``nav_day``, :mod:`atjte.gateways.nav_day`):
    ``{"pnl", "currency", "since", "midnight"}``, or None where the gateway
    keeps none, or it is another day's (in the timezone the gateway keeps
    its day in, UTC when it names none)."""
    doc = (g.accounts_doc if g is not None else None) or {}
    name = s.account or "main"
    acc = next((a for a in doc.get("accounts") or [] if (a.get("account") or "main") == name),
               None)
    d = (acc or {}).get("nav_day")
    if not isinstance(d, dict) or _num(d.get("pnl")) is None:
        return None
    now = time.time() if now is None else now
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    if d.get("tz"):
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            today = datetime.fromtimestamp(now, ZoneInfo(str(d["tz"]))).strftime("%Y-%m-%d")
        except Exception:                                    # noqa: BLE001
            pass
    if d.get("day") != today:
        return None
    return {"pnl": _num(d["pnl"]), "currency": str(d.get("currency") or "USD"),
            "since": _num(d.get("since")), "midnight": bool(d.get("midnight"))}


def attach_nav_today(strats: dict, status: dict, gws: list[Gateway], sgw: dict,
                     now: Optional[float] = None) -> None:
    """Set each strategy's ``status[key]["nav_today"]``: its account's NAV
    change today (:func:`nav_today`), only for the account's ONE live bot.
    A dry-run bot, or one of several live bots on the account, keeps its own
    day PnL, because the account's NAV also moves with the other bots' trades."""
    by_name = {g.name: g for g in gws}
    live_on: dict = {}
    for k, s in strats.items():
        if status[k].get("live"):
            acct = (sgw.get(k, ""), s.account or "main")
            live_on[acct] = live_on.get(acct, 0) + 1
    for k, s in strats.items():
        acct = (sgw.get(k, ""), s.account or "main")
        status[k]["nav_today"] = (nav_today(s, by_name.get(acct[0]), now)
                                  if status[k].get("live") and live_on.get(acct) == 1
                                  else None)


def for_venue(gws: list[Gateway], exchange_id: str) -> list[Gateway]:
    """The gateways a Single-Exchange strategy on *exchange_id* can trade
    through: the venue's own gateway kind (a CCXT gateway on its exchange)."""
    ex = venues.normalise(exchange_id)
    kinds = [k for k in venues.gateway_kinds(ex) if k in VENUE_KINDS]
    return [g for g in gws if not g.error and g.kind in kinds
            and (g.kind != "ccxt" or g.exchange == ex)]


def spot_marks(strats: dict, status: dict, strategy_gateway: dict) -> dict:
    """Per gateway name: ``{coin: (mid, quote)}`` from its running bots'
    heartbeats (a spot account's coins valued at the market its bot trades)."""
    out: dict = {}
    for key, s in strats.items():
        gname = strategy_gateway.get(key)
        hb = ((status.get(key) or {}).get("hb") or {}) if (status.get(key) or {}).get("running") else {}
        v = hb.get("venue") or {}
        bid, ask = _num(v.get("bid")), _num(v.get("ask"))
        sym = str(s.symbol or "")
        if not gname or not bid or not ask or "/" not in sym:
            continue
        base, quote = sym.split(":")[0].split("/", 1)
        out.setdefault(gname, {})[base.upper()] = ((bid + ask) / 2.0, quote.upper())
    return out


def _same_money(a: str, b: str) -> bool:
    a, b = a.upper(), b.upper()
    return a == b or (a in USD_LIKE and b in USD_LIKE)


def spot_value(balances: list, ccy: str, marks: dict) -> dict:
    """A spot account's balances in *ccy*: ``{"equity", "in_orders",
    "unpriced": [coins held with no price]}`` (USD stable coins 1:1, other
    coins at a mark of a bot on this account)."""
    eq = held = 0.0
    unpriced = []
    for b in balances or []:
        cur = str(b.get("currency") or "").upper()
        total, used = _num(b.get("total")) or 0.0, _num(b.get("used")) or 0.0
        if not cur or total <= 0:
            continue
        if _same_money(cur, ccy):
            px = 1.0
        elif cur in marks and _same_money(marks[cur][1], ccy):
            px = marks[cur][0]
        else:
            unpriced.append(cur)
            continue
        eq += total * px
        held += used * px
    return {"equity": eq, "in_orders": held, "unpriced": unpriced}


def account_rows(gws: list[Gateway], marks: Optional[dict] = None) -> list[dict]:
    """One row per (gateway, account) a gateway publishes, then a TOTAL per
    currency (the USD stable coins counted as USD). A stopped gateway removes
    its file, so a row is always a running gateway's. A SPOT account (no
    equity from the venue, no positions) is valued from its balances
    (:func:`spot_value`, *marks* from :func:`spot_marks`)."""
    rows = []
    for g in gws:
        doc = g.accounts_doc or {}
        for a in doc.get("accounts") or []:
            bal = a.get("balances") or []
            margin = a.get("margin") or {}
            # the currency the figures are in: the venue's equity's, else the
            # margin row's, else the first balance's
            ccy = str(a.get("equity_ccy") or margin.get("currency")
                      or ((bal[0] or {}).get("currency") if bal else "") or "")
            summ = a.get("summary") or {}
            equity = _num(a.get("equity"))
            spot = (equity is None and bool(bal) and not (a.get("positions") or [])
                    and not summ.get("positions"))
            sv = spot_value(bal, ccy, (marks or {}).get(g.name) or {}) if spot else None
            # no equity from the venue: the margin account's value (Hyperliquid
            # publishes its accountValue there, uPnL included)
            if equity is None and not spot:
                equity = _num(margin.get("total"))
            rows.append({"name": f"{g.name} · {a.get('account') or '—'}", "ccy": ccy,
                         "key": f"{g.name}/{a.get('account') or ''}", "gateway": g.name,
                         "kind": g.kind, "t": _num(doc.get("t")), "raw": a,
                         "equity": sv["equity"] if sv else equity,
                         "spot": spot, "in_orders": sv["in_orders"] if sv else None,
                         "unpriced": sv["unpriced"] if sv else [],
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
                       "equity": sum(eq) if eq else None, "upnl": sum(up) if up else None,
                       "unpriced": sorted({c for r in rs for c in (r.get("unpriced") or [])})})
    return rows + totals


def usd_rates(gws: list[Gateway], marks: Optional[dict] = None) -> dict:
    """USD per unit of each currency the panel can price: the USD stable
    coins 1:1, the rates a gateway keeps with its day's NAV (``usd_per``,
    OKX's own), then a running bot's mid on a market between a USD coin and
    that currency (live, so it wins), e.g. USDC/EUR."""
    rates = {c: 1.0 for c in USD_LIKE}
    for g in gws:
        for a in (g.accounts_doc or {}).get("accounts") or []:
            for c, v in ((a.get("nav_day") or {}).get("usd_per") or {}).items():
                v = _num(v)
                if v and v > 0 and str(c).upper() not in USD_LIKE:
                    rates[str(c).upper()] = v
    for m in (marks or {}).values():
        for base, (mid, quote) in m.items():
            if not mid or mid <= 0:
                continue
            if base in USD_LIKE and quote not in USD_LIKE:
                rates[quote] = 1.0 / mid
            elif quote in USD_LIKE and base not in USD_LIKE:
                rates[base] = mid
    return rates


def to_base(value: Optional[float], ccy: str, base: str, rates: dict) -> Optional[float]:
    """*value* in *ccy* as *base* (through USD); None when either has no rate."""
    if value is None:
        return None
    if _same_money(ccy or "", base):
        return value
    frm, to = rates.get((ccy or "").upper()), rates.get(base.upper())
    if not frm or not to:
        return None
    return value * frm / to


def in_base(rows: list[dict], base: str, rates: dict) -> dict:
    """The accounts of :func:`account_rows` in ONE currency: each account's
    NAV and uPnL as *base* (``nav_base`` / ``upnl_base`` set on the row),
    and their sums. ``missing``: the currencies with no rate (their accounts
    are left out of the sums)."""
    nav = upnl = 0.0
    any_nav = any_upnl = False
    missing = set()
    for r in rows:
        if r.get("total"):
            continue
        r["nav_base"] = to_base(r.get("equity"), r.get("ccy") or "", base, rates)
        r["upnl_base"] = to_base(r.get("upnl"), r.get("ccy") or "", base, rates)
        if r.get("equity") is not None and r["nav_base"] is None:
            missing.add((r.get("ccy") or "?").upper())
        if r["nav_base"] is not None:
            nav, any_nav = nav + r["nav_base"], True
        if r["upnl_base"] is not None:
            upnl, any_upnl = upnl + r["upnl_base"], True
    return {"ccy": base, "nav": nav if any_nav else None, "upnl": upnl if any_upnl else None,
            "missing": sorted(missing),
            "unpriced": sorted({c for r in rows if not r.get("total")
                                for c in (r.get("unpriced") or [])})}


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
