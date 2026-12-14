"""Binding and running a strategy PROJECT folder.

The engines resolve their settings at IMPORT time, by name, from
``sys.path[0]``: the strategy folder holding ``strategy_settings.py`` must be
first on the path when ``atjte.engines.arb.arb_bot`` is imported,
and the project's ``project_settings.py`` (two levels up) is loaded by path
from there. That contract is what :func:`bind_strategy` establishes and
:func:`run_strategy` drives::

    python -m atjte bot <workspace>/strategies/<project>/strategies/<type>

ONE strategy per process: the binding is process-global.
"""
from __future__ import annotations

import importlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import custom_types, templates, workspace as _ws
from .literals import read_literals

IDENTITY_SETTING_NAMES = ("SYMBOL_KRAKEN", "SYMBOL_MT5", "MT5_MAGIC")


class ProjectError(RuntimeError):
    """The folder is not a runnable strategy of a project."""


# ── locating ─────────────────────────────────────────────────────────────────

def project_dir_of(strategy_dir: Path) -> Path:
    """``<project>`` for ``<project>/strategies/<type>``."""
    return Path(strategy_dir).resolve().parents[1]


def project_settings_file(strategy_dir: Path) -> Path:
    return project_dir_of(strategy_dir) / "project_settings.py"


def infer_engine(symbol: Optional[str]) -> Optional[str]:
    """The LEGACY engine literal a Kraken project's symbol implies: a CCXT
    symbol with a settle suffix (``XAUT/USD:USD``) is a Kraken Futures
    perpetual (``perp``), a bare pair (``PAXG/USD``) Kraken spot (``spot``).
    Both run the one engine (:func:`atjte.templates.canonical_engine`); the
    literal still says which Kraken venue a project that names none trades."""
    if not isinstance(symbol, str) or not symbol:
        return None
    return "perp" if ":" in symbol else "spot"


def project_engine(project_dir: Path) -> str:
    """The engine a project runs: its ``ENGINE`` literal (a legacy one —
    ``perp``, ``spot``, ``ccxt`` — read as the engine it now means), else,
    for a project old enough to have none, the one its crypto symbol
    (``SYMBOL_KRAKEN`` / ``SYMBOL_VENUE``) implies."""
    path = Path(project_dir) / "project_settings.py"
    lit = read_literals(path, names={"ENGINE", "SYMBOL_KRAKEN", "SYMBOL_VENUE"})
    engine = templates.canonical_engine(lit.get("ENGINE"))
    if engine:
        return engine
    guess = templates.canonical_engine(
        infer_engine(lit.get("SYMBOL_KRAKEN") or lit.get("SYMBOL_VENUE")))
    if guess:
        return guess
    raise ProjectError(f"{path} defines no ENGINE ({' / '.join(templates.ENGINES)}) and no symbol to infer it from")


def strategy_type_of(strategy_dir: Path) -> str:
    """The library type a strategy folder runs: a ``STRATEGY_TYPE`` literal in
    its live or template settings file, else the folder's name."""
    d = Path(strategy_dir)
    for name in ("strategy_settings.py", "strategy_settings_template.py"):
        v = read_literals(d / name, names={"STRATEGY_TYPE"}).get("STRATEGY_TYPE")
        if isinstance(v, str) and v:
            return v
    return d.resolve().name


# ── binding ──────────────────────────────────────────────────────────────────

def ensure_settings_file(strategy_dir: Path) -> bool:
    """Create ``strategy_settings.py`` from ``strategy_settings_template.py``
    when it is missing (first start on a fresh checkout — the live file is
    private: it carries LIVE_TRADING and this machine's caps). Returns True
    when it was created."""
    d = Path(strategy_dir)
    live, tmpl = d / "strategy_settings.py", d / "strategy_settings_template.py"
    if live.is_file():
        return False
    if not tmpl.is_file():
        raise ProjectError(f"{d} has neither strategy_settings.py nor strategy_settings_template.py")
    live.write_text(tmpl.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"first start: {live.name} created from the template (dry-run defaults); "
          f"edit it and restart to go live")
    return True


def bind_strategy(strategy_dir: Path) -> Path:
    """Make *strategy_dir* THE strategy of this process: its live settings
    file exists, it is first on ``sys.path`` and no other
    ``strategy_settings`` module is cached. Returns the resolved folder."""
    d = Path(strategy_dir).resolve()
    if not d.is_dir():
        raise ProjectError(f"{d} is not a folder")
    ensure_settings_file(d)
    s = str(d)
    while s in sys.path:
        sys.path.remove(s)
    sys.path.insert(0, s)
    sys.modules.pop("strategy_settings", None)
    if _ws.is_frozen():
        sys.dont_write_bytecode = True   # never litter a user's project with __pycache__
    return d


# ── running ──────────────────────────────────────────────────────────────────

def _refuse(msg: str) -> int:
    print(f"atjte: {msg}", file=sys.stderr)
    return 2


def check_report(engine: str, type_name: str) -> dict:
    """What a bound engine resolved — identity, mode, the gateway connectors
    it leases (never a token), paths — read from the imported engine module."""
    if templates.canonical_engine(engine) == "gamma":
        return _gamma_check_report(type_name)
    mod = sys.modules[templates.engine_module_name(engine)]
    g = lambda n: getattr(mod, n, None)   # noqa: E731
    from . import __version__
    ws: Optional[dict]
    try:
        ws = _ws.current(g("STRATEGY_DIR")).as_dict()
    except _ws.WorkspaceNotFound:
        ws = None
    # the Kraken engines spelled the crypto leg SYMBOL_KRAKEN; the engine
    # names the exchange and spells it SYMBOL_VENUE — one report shape
    venues = templates.ENGINE_VENUES.get(templates.canonical_engine(engine))
    # every platform connection goes through a gateway: which connector the
    # crypto leg and the MT5 hedge lease, and on which port / account (the
    # options, minus anything that could be a secret)
    def _safe(opts):
        return {k: v for k, v in dict(opts or {}).items()
                if "token" not in str(k).lower() and k != "log"}
    gateway = {"venue_client": g("VENUE_CLIENT"),
               "venue_client_options": _safe(g("VENUE_CLIENT_OPTIONS")),
               "mt5_client": g("MT5_CLIENT"),
               "mt5_client_options": _safe(g("MT5_CLIENT_OPTIONS"))}
    return {
        "atjte": __version__, "engine": engine, "type": type_name,
        "EXCHANGE_ID": g("EXCHANGE_ID") or (venues[0] if venues else None),
        "SYMBOL_KRAKEN": g("SYMBOL_KRAKEN") or g("SYMBOL_VENUE"),
        "SYMBOL_VENUE": g("SYMBOL_VENUE") or g("SYMBOL_KRAKEN"),
        "MARKET_KIND": g("MARKET_KIND"), "UNIT_LABEL": g("UNIT_LABEL"),
        "SYMBOL_MT5": g("SYMBOL_MT5"),
        # k in spread = venue − k × MT5 and the MT5 units per venue unit hedged
        "HEDGE_RATIO": g("HEDGE_RATIO"),
        "HEDGE_RATIO_TOLERANCE": g("HEDGE_RATIO_TOLERANCE"),
        "HEDGE_RATIO_OVERRIDE": g("HEDGE_RATIO_OVERRIDE"),
        "MT5_MAGIC": g("MT5_MAGIC"), "LIVE_TRADING": g("LIVE_TRADING"),
        # no venue key and no terminal login in a bot: the gateways hold them
        "gateway": gateway,
        # legs in different quote currencies: the pair that sizes the hedge
        "fx_conversion_symbol": g("FX_CONVERSION_SYMBOL"),
        "order_transport": g("ORDER_TRANSPORT") or "gateway",
        "project_overrides": g("PROJECT_OVERRIDES"), "engine_overrides": g("ENGINE_OVERRIDES"),
        "strategy_dir": str(g("STRATEGY_DIR")), "project_dir": str(g("PROJECT_DIR")),
        "stop_file": str(g("STOP_FILE")), "workspace": ws,
    }


def _gamma_check_report(type_name: str) -> dict:
    """The gamma engine's settings, resolved (no token, no connection)."""
    from . import __version__
    from .engines.gamma import config as _gc
    cfg = _gc.load(Path(sys.path[0]))
    names = ("EXCHANGE_ID", "SIGNAL_SYMBOL", "OPTION_PREFIX", "SYMBOL_MT5", "MT5_MAGIC",
             "LIVE_TRADING", "CLOSE_ONLY", "HEDGE_RATIO", "MAX_LONG_CONTRACTS",
             "MAX_SHORT_CONTRACTS", "CLIP_CONTRACTS", "DELTA_BAND_OZ", "BB_PERIOD_MIN",
             "BB_ENTRY_LADDER", "BB_EXIT_LADDER", "CARRY_ANNUAL_PCT", "SIGNAL_SEED_DIR")
    def _safe(opts):
        return {k: v for k, v in dict(opts or {}).items() if "token" not in str(k).lower()}
    return {"atjte": __version__, "engine": "gamma", "type": type_name,
            **{n: cfg.get(n) for n in names},
            "gateway": {"options": _safe(cfg.OPTION_CLIENT_OPTIONS),
                        "mt5_hedge": _safe(cfg.MT5_CLIENT_OPTIONS),
                        "mt5_signal": _safe(cfg.SIGNAL_MT5_CLIENT_OPTIONS)},
            "overrides": cfg.overrides, "strategy_dir": str(cfg.strategy_dir)}


def run_strategy(strategy_dir: Path, type_name: Optional[str] = None,
                 check: bool = False) -> int:
    """Run (or, with *check*, only bind and report) the strategy in
    *strategy_dir*. The engine comes from the project's ``ENGINE``, the type
    from the folder (:func:`strategy_type_of`) unless *type_name* says.
    Returns the process exit code."""
    d = Path(strategy_dir).resolve()
    if not d.is_dir():
        return _refuse(f"{d} is not a folder")
    psf = project_settings_file(d)
    if not psf.is_file():
        return _refuse(
            f"{d} is not inside a project: no {psf.name} at {psf.parent}. A strategy runs "
            f"from <project>/strategies/<type>/; a legacy project is converted with "
            f"`python -m atjte migrate <project>`")
    try:
        engine = project_engine(psf.parent)
    except ProjectError as e:
        return _refuse(str(e))
    type_name = type_name or strategy_type_of(d)
    if custom_types.is_custom(type_name):
        return _run_custom(d, engine, type_name, check)
    try:
        templates.type_dir(engine, type_name)
    except LookupError as e:
        return _refuse(str(e))
    bind_strategy(d)
    mod = importlib.import_module(f"atjte.strategy_types.{engine}.{type_name}.{type_name}")
    if check:
        print(json.dumps(check_report(engine, type_name), indent=2, default=str))
        return 0
    main = getattr(mod, "main", None)
    if main is None:
        return _refuse(f"strategy type {type_name!r} has no main()")
    tee_terminal_log(d)
    rc = main()
    return int(rc or 0)


def custom_values(strategy_dir: Path) -> dict:
    """The literal settings an imported type's inputs resolve to: the
    project's file overlaid by the strategy's (the strategy file wins)."""
    d = Path(strategy_dir)
    vals = dict(read_literals(project_settings_file(d)))
    vals.update(read_literals(d / "strategy_settings.py"))
    return vals


def _gateway_on_port(port) -> tuple[str, str]:
    """``(name, kind)`` of the workspace's gateway listening on *port*."""
    if not isinstance(port, int):
        return "", ""
    try:
        from . import workspace
        root = Path(workspace.current().gateways_dir)
        for cfg in sorted(root.glob("*/*/gateway.json")):
            try:
                doc = json.loads(cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("listen_port") == port:
                return cfg.parent.name, cfg.parent.parent.name
    except Exception:                                        # noqa: BLE001
        pass
    return "", ""


def _custom_market_errors(m, d: Path) -> list[str]:
    """A type that says where it runs (``legs.venue.supported``) runs
    nowhere else: the project's symbol and gateway checked against it."""
    leg = m.legs.get("venue") or {}
    sup = custom_types.supported_of(leg)
    if not (sup["gateways"] or sup["symbols"]):
        return []
    lit = read_literals(project_settings_file(d))
    opts = lit.get("VENUE_CLIENT_OPTIONS")
    port = opts.get("gateway_port") if isinstance(opts, dict) else None
    gw = _gateway_on_port(port) if sup["gateways"] else ("", "")
    return custom_types.market_errors(
        m, str(lit.get("EXCHANGE_ID") or ""),
        str(lit.get("SYMBOL_VENUE") or lit.get("SYMBOL_KRAKEN") or ""), gw)


def _run_custom(d: Path, engine: str, type_value: str, check: bool) -> int:
    """Run (or check) a strategy folder set to an IMPORTED type
    (:mod:`atjte.custom_types`): its manifest picks the engine, which must
    be the project's; every input is checked before any code is imported."""
    name = custom_types.name_of(type_value)
    try:
        folder = custom_types.type_dir(name)
        m = custom_types.load_manifest(folder)
    except (LookupError, custom_types.ManifestError) as e:
        return _refuse(str(e))
    if m.engine != templates.canonical_engine(engine):
        return _refuse(f"the imported type {name!r} is a {custom_types.BASE_LABELS[m.base]} "
                       f"strategy (engine {m.engine!r}); this project runs {engine!r}")
    bind_strategy(d)
    errors = custom_types.check_values(m, custom_values(d))
    if errors:
        return _refuse(f"{d.name}: the strategy's inputs are not ready — "
                       + "; ".join(errors) + " (edit them on the panel's settings form)")
    errors = _custom_market_errors(m, d)
    if errors:
        return _refuse(f"{d.name}: " + "; ".join(errors)
                       + " (pick its GATEWAY and SYMBOL on the panel's settings form)")
    try:
        m, mod = custom_types.load_entry(name)
        main = custom_types.main_of(m, mod)
    except custom_types.ManifestError as e:
        return _refuse(str(e))
    if check:
        rep = (check_report(engine, type_value) if m.engine in templates.ENGINE_MODULES
               else {"engine": m.engine, "type": type_value})
        rep["custom"] = {"name": m.name, "base": m.base, "label": m.label,
                         "code_hash": custom_types.code_hash(folder), "path": str(folder)}
        print(json.dumps(rep, indent=2, default=str))
        return 0
    tee_terminal_log(d)
    rc = main()
    return int(rc or 0)


class _Tee:
    """A console stream that also writes every line to a log file."""

    def __init__(self, stream, logf) -> None:
        self._stream, self._logf = stream, logf

    def write(self, text):
        # the console first: a character it cannot encode raises here, and
        # the caller's retry (arb_bot._log) then writes both once
        n = self._stream.write(text)
        try:
            self._logf.write(text)
        except (OSError, ValueError):
            pass                        # the log file must never stop the bot
        return n

    def flush(self) -> None:
        try:
            self._logf.flush()
        except (OSError, ValueError):
            pass
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def tee_terminal_log(strategy_dir: Path) -> Optional[Path]:
    """A bot launched by hand in a terminal logs into the strategy's
    ``logs/`` folder too, as one the panel starts does (the panel shows the
    newest file there for a bot it did not start). Only when the output IS
    a console: the panel already sends it to a file. Returns the path."""
    try:
        if not sys.stdout.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    log_dir = Path(strategy_dir) / "logs"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = log_dir / f"{Path(strategy_dir).parent.parent.name}_{Path(strategy_dir).name}_"                      f"{stamp}_terminal.log"
    try:
        log_dir.mkdir(exist_ok=True)
        logf = open(path, "a", encoding="utf-8", buffering=1)
    except OSError as e:
        print(f"note: no log file ({e}) -- this terminal is the only log", flush=True)
        return None
    sys.stdout = _Tee(sys.stdout, logf)
    sys.stderr = _Tee(sys.stderr, logf)
    print(f"logging to {path} as well as this terminal", flush=True)
    return path
