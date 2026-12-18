"""Strategy packages: list, check, import — the Strategy Panel's New
strategy screen, on atjte alone.

A strategy PACKAGE is one folder per strategy (or a ``.zip`` of it): its
``strategy.json`` manifest and its code (:mod:`atjte.custom_types`). The
panel imports SINGLE-EXCHANGE packages (``"base": "single_exchange"``,
:class:`atjte.sdk.single_exchange.SingleExchangeBot`) and, since
2026-12-18, CROSS-EXCHANGE ones (``"cross_exchange"``,
:class:`atjte.sdk.cross_exchange.CrossExchangeBot`: the arb engine, every
venue fill hedged on a HEDGE gateway — MT5, cTrader or an IBKR gateway's
hedge side). A Cross-Exchange project picks its hedge gateway and hedge
symbol on its Settings tab beside its gateway and symbol
(:func:`switch_hedge`, :func:`set_hedge_symbol`):

1. :func:`find_packages` lists a folder's packages;
2. :func:`check` reads one (nothing written): its manifest and code hash,
   whether that type is installed already, and per gateway that can carry
   the venue leg whether it lists the symbol (its ``markets.json``; a CCXT
   gateway publishes none, so there the bot checks the symbol at start);
3. :func:`run` installs the code into the workspace's type library
   (:func:`atjte.custom_types.install`, shared by every project running it)
   and writes the PROJECT — ``<workspace>/strategies/<name>/``, the single
   engine's project template with the market and the gateway's connector,
   and the strategy folder in DRY RUN with every input at its default.

Rules kept from the control panel's import: nothing is written until the
check passes; one project per market + account (a second would read the
first one's fills as its own); the package is checked again at import and
refused if its code changed since.
"""
from __future__ import annotations

import re
import time
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .. import custom_types as ct
from .. import literals, presets, settings_io, templates, venues
from . import data

SINGLE = "single_exchange"
CROSS = "cross_exchange"
#: the gateway kinds that serve a hedge leg (the MT5 wire), by the manifest's
#: hedge ``platform``
HEDGE_KINDS = ("mt5", "ctrader", "ibkr")
#: the first magic the panel gives an MT5 project (one per project)
MT5_MAGIC_BASE = 78001
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")


@dataclass
class Package:
    path: Path
    name: str
    label: str
    base: str
    venue: str
    where: str


def find_packages(folder: Path, where: str) -> list[Package]:
    """The packages directly in *folder* (each a subfolder holding a
    ``strategy.json``); one whose manifest does not parse is left out here
    — picked by its path, the check says why."""
    out = []
    try:
        subs = sorted(p for p in Path(folder).iterdir() if p.is_dir())
    except OSError:
        return out
    for sub in subs:
        if not (sub / ct.MANIFEST).is_file():
            continue
        try:
            m = ct.load_manifest(sub)
        except Exception:                                    # noqa: BLE001
            continue
        v = m.legs.get("venue") or {}
        market = (f"{v.get('symbol', '?')} on {v.get('exchange', '?')}"
                  if m.base != "single_exchange" else ct.supported_text(v)[0])
        out.append(Package(sub, m.name, m.label, m.base, market, where))
    return out


def workspace_state(ws, pkgs: list[Package]) -> dict[Path, str]:
    """Per package of the repository: is it in this workspace already —
    ``new``, ``installed`` (the same code) or ``installed · other code``
    (importing it replaces the code), and how many projects run it."""
    have = ct.installed(ws)
    users = type_users(ws)
    out = {}
    for p in pkgs:
        inst = have.get(p.name)
        if inst is None:
            out[p.path] = "new"
            continue
        try:
            same = ct.code_hash(p.path) == inst.code_hash
        except OSError:
            same = False
        n = users.get(p.name, 0)
        out[p.path] = ("installed" if same else "installed · other code") + (
            f" · {n} strateg{'y' if n == 1 else 'ies'}" if n else "")
    return out


def type_users(ws) -> dict[str, int]:
    """Per imported type: how many strategies on Main run it."""
    users: dict[str, int] = {}
    for s in data.strategies(ws).values():
        if ct.is_custom(s.type_ref):
            users[ct.name_of(s.type_ref)] = users.get(ct.name_of(s.type_ref), 0) + 1
    return users


def active_strategies(ws, type_name: str) -> list:
    """The strategies on Main (the workspace's projects) running the
    imported type *type_name*."""
    return [s for s in data.strategies(ws).values()
            if ct.is_custom(s.type_ref) and ct.name_of(s.type_ref) == type_name]


def holds_packages(folder: Path) -> bool:
    """A folder OF packages (not a package itself)."""
    folder = Path(folder)
    try:
        return folder.is_dir() and not (folder / ct.MANIFEST).is_file() and any(
            (p / ct.MANIFEST).is_file() for p in folder.iterdir() if p.is_dir())
    except OSError:
        return False


def source_of(raw: str) -> Path:
    """A typed path: its ``strategy.json`` means its folder."""
    p = Path(str(raw or "").strip().strip('"'))
    return p.parent if p.name == ct.MANIFEST else p


# ── the check ────────────────────────────────────────────────────────────────
@dataclass
class Candidate:
    """One gateway that could carry the venue leg."""
    gateway: data.Gateway
    listed: Optional[bool]            # the symbol in its market list (None: no list)
    detail: str
    kind: Optional[str] = None        # the market's kind as the gateway lists it

    @property
    def usable(self) -> bool:
        return self.listed is not False

    @property
    def name(self) -> str:
        return self.gateway.name


@dataclass
class Check:
    manifest: ct.Manifest
    code_hash: str
    src: Path
    candidates: list[Candidate] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    installed_hash: Optional[str] = None

    @property
    def single(self) -> bool:
        return self.manifest.base == SINGLE

    @property
    def cross(self) -> bool:
        return self.manifest.base == CROSS

    @property
    def importable(self) -> bool:
        """A base this panel imports: Single- or Cross-Exchange."""
        return self.single or self.cross

    @property
    def ok(self) -> bool:
        return self.importable and not self.problems and any(c.usable for c in self.candidates)

    @property
    def is_update(self) -> bool:
        return self.installed_hash is not None and self.installed_hash != self.code_hash

    @property
    def want(self) -> str:
        """The market the type was written on (a hint), or ``""``."""
        v = self.manifest.legs.get("venue") or {}
        if not (v.get("symbol") and v.get("exchange")):
            return ""
        return f"{v.get('symbol')} on {data.venue_label(venues.normalise(v.get('exchange')))}"


def inspect(src: Path) -> tuple[ct.Manifest, str]:
    """The package's manifest and code hash; raises ``ManifestError``."""
    m, digest, _root, tmp = ct.inspect_package(Path(src))
    if tmp is not None:
        tmp.cleanup()
    return m, digest


def check(ws, src: Path) -> Check:
    """Read the package at *src* and say where its venue leg can go."""
    src = Path(src)
    m, digest = inspect(src)
    have = ct.installed(ws).get(m.name)
    out = Check(m, digest, src, installed_hash=have.code_hash if have else None)
    if not out.importable:
        return out
    leg = m.legs["venue"]
    if leg.get("exchange") and leg.get("symbol"):
        out.problems, out.candidates = candidates(
            ws, leg["exchange"], leg["symbol"], leg["market_kind"])
        out.candidates = [c for c in out.candidates
                          if ct.gateway_supported(leg, c.gateway.name, c.gateway.kind,
                                                  c.gateway.exchange)
                          and ct.symbol_supported(leg, leg["symbol"])]
    return out


def candidates(ws, exchange_id: str, sym: str, want_kind: str = "auto",
               project: Optional[str] = None) -> tuple[list[str], list[Candidate]]:
    """``(problems, candidates)``: every gateway that could carry *sym* on
    *exchange_id*, usable or not and why. *project* (a project's folder
    name) does not count as the market's owner: its own gateway choice."""
    ex = venues.normalise(exchange_id)
    problems: list[str] = []
    out: list[Candidate] = []
    gws = data.for_venue(data.gateways(ws), ex)
    if not gws:
        problems.append(f"no {data.venue_label(ex)} gateway is set up in this workspace "
                        f"(atjte-gateway --new NAME --venue {venues.gateway_kinds(ex)[0]})")
    for g in gws:
        markets = g.markets()
        if markets is None:
            if g.kind == "ccxt":
                out.append(Candidate(g, None, "this gateway publishes no market "
                                              "list: the bot checks the symbol at start"))
            else:
                out.append(Candidate(g, False, "it has not listed its markets yet: "
                                               "start it once"))
            continue
        hit = next((r for r in markets if r.get("symbol") == sym), None)
        if hit is None:
            out.append(Candidate(g, False, f"{sym} is not in its market list"))
            continue
        kind = str(hit.get("kind") or hit.get("type") or "")
        if want_kind not in ("auto", kind) and kind:
            out.append(Candidate(g, False, f"{sym} is a {kind} market, the "
                                           f"strategy needs {want_kind}", kind))
            continue
        out.append(Candidate(g, True, f"{sym} listed" + (f" ({kind})" if kind else ""),
                             kind or None))
    # one project per market + account: a gateway whose account already
    # trades it is not a choice
    for c in out:
        if c.listed is False:
            continue
        account = gateway_account(c.gateway)
        owner = market_owner(ws, ex, sym, account, skip=project, port=c.gateway.port)
        if owner:
            c.listed = False
            c.detail = f"{c.gateway.name} already trades {sym}: {owner.text()}"
    return problems, out


def suggest_name(m: ct.Manifest) -> str:
    v = m.legs.get("venue") or {}
    base = str(v.get("symbol") or "").split("/")[0]
    return slugify(f"{base}_{v.get('exchange', '')}_{m.name}")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    s = re.sub(r"_{2,}", "_", s)
    return f"p_{s}" if s and s[0].isdigit() else s


def name_error(ws, name: str) -> Optional[str]:
    if not _NAME_RE.match(name or ""):
        return ("a project name of 3-40 characters: a lower-case letter first, then "
                "lower-case letters, digits or underscores")
    if (ws.strategies_dir / name).exists():
        return f"strategies/{name} already exists"
    return None


def gateway_account(g: data.Gateway) -> str:
    """The account a project on *g* trades: its first, else ``main``. An
    MT5 gateway IS one terminal's account: its name."""
    if g.kind == "mt5":
        return g.name
    return (g.accounts or ["main"])[0]


def _magics_in(value) -> set[int]:
    """Every ``magic`` / ``MT5_MAGIC`` integer in a settings literal."""
    out: set[int] = set()
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ("magic", "MT5_MAGIC") and isinstance(v, int) and not isinstance(v, bool):
                out.add(v)
            else:
                out |= _magics_in(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            out |= _magics_in(v)
    return out


def used_magics(ws, g: Optional[data.Gateway] = None) -> set[int]:
    """The MT5 magics already taken: every project's and strategy's settings
    in the workspace, and the tickets on gateway *g*'s terminal."""
    used: set[int] = set()
    try:
        files = list(ws.strategies_dir.glob("*/project_settings.py")) +             list(ws.strategies_dir.glob("*/strategies/*/strategy_settings.py"))
    except OSError:
        files = []
    for f in files:
        used |= _magics_in(literals.read_literals(f))
    for a in ((g.accounts_doc or {}).get("accounts") or []) if g is not None else []:
        for p in a.get("positions") or []:
            m = p.get("magic") if isinstance(p, dict) else None
            if isinstance(m, int) and m > 0:
                used.add(m)
    return used


def next_magic(ws, g: Optional[data.Gateway] = None) -> int:
    """One MT5 magic per project: the next one above every magic in use."""
    used = {m for m in used_magics(ws, g) if m >= MT5_MAGIC_BASE}
    return max(used) + 1 if used else MT5_MAGIC_BASE


#: the stock MT5 hedge client's port when MT5_CLIENT_OPTIONS names none
#: (``atjte.gateways.mt5.gateway.DEFAULT_PORT``, not imported: it is heavy)
MT5_DEFAULT_PORT = 5620


def _port(opts) -> Optional[int]:
    p = opts.get("gateway_port") if isinstance(opts, dict) else None
    return p if isinstance(p, int) and not isinstance(p, bool) and p > 0 else None


@dataclass(frozen=True)
class Owner:
    """A project holding a market: through its venue (quote) leg, or as
    the symbol its hedge leg trades."""
    project: str
    role: str = "venue"                      # venue | hedge

    def __str__(self) -> str:
        return self.project

    def text(self) -> str:
        return (f"the project '{self.project}' (its hedge leg)" if self.role == "hedge"
                else f"the project '{self.project}'")


def leg_keys(exchange_id: str, symbol: str, account: str,
             port: Optional[int]) -> set[tuple]:
    """Who a market is, for one project per market: (venue, symbol,
    account) and, through a gateway, (gateway port, symbol) — the second
    catches a hedge leg on the same terminal, whatever its account says."""
    keys = {("acct", venues.normalise(exchange_id or ""), symbol, account or "main")}
    if port:
        keys.add(("port", int(port), symbol))
    return keys


def project_legs(lit: dict) -> list[tuple[str, set[tuple]]]:
    """``[(role, keys)]`` of one project's settings: its venue leg and, for
    a cross-exchange project, its hedge (SYMBOL_MT5 on its MT5_CLIENT's
    port)."""
    out = []
    sym = lit.get("SYMBOL_VENUE") or lit.get("SYMBOL_KRAKEN")
    if str(lit.get("ENGINE") or "") == "single" and not lit.get("VENUE_CLIENT"):
        # an unassigned project trades nothing: a symbol it carries is a
        # hint (a preset's market), owned by nobody until a gateway is picked
        sym = None
    if sym:
        out.append(("venue", leg_keys(str(lit.get("EXCHANGE_ID") or ""), str(sym),
                                      str(lit.get("ACCOUNT") or "main"),
                                      _port(lit.get("VENUE_CLIENT_OPTIONS")))))
    hedge = lit.get("SYMBOL_MT5")
    if hedge and str(lit.get("ENGINE") or "") != "single":
        port = _port(lit.get("MT5_CLIENT_OPTIONS"))
        client = str(lit.get("MT5_CLIENT") or "")
        if port is None and (not client or client.endswith(".MT5GatewayClient")):
            port = MT5_DEFAULT_PORT
        if port:
            out.append(("hedge", {("port", port, str(hedge))}))
    return out


def _owned(ws, skip: Optional[str]) -> dict[tuple, Owner]:
    """``{key: Owner}`` of every leg of every OTHER project (``leg_keys``)."""
    out: dict[tuple, Owner] = {}
    try:
        projects = sorted(p for p in ws.strategies_dir.iterdir() if p.is_dir())
    except OSError:
        return out
    for p in projects:
        if skip and p.name == skip:
            continue
        for role, keys in project_legs(literals.read_literals(p / "project_settings.py")):
            for k in keys:
                out.setdefault(k, Owner(p.name, role))
    return out


def _owner_of(owned: dict[tuple, Owner], keys: set[tuple]) -> Optional[Owner]:
    return next((owned[k] for k in sorted(keys, key=repr) if k in owned), None)


def market_owner(ws, exchange_id: str, symbol: str, account: str,
                 skip: Optional[str] = None, port: Optional[int] = None) -> Optional[Owner]:
    """The project already trading *symbol* on *exchange_id* with *account*,
    or — through the gateway on *port* — on that gateway as either leg,
    quote or hedge (any engine; not the project *skip*), or None. An unset
    account is the default one, ``main``."""
    return _owner_of(_owned(ws, skip), leg_keys(exchange_id, symbol, account, port))


# ── the import ───────────────────────────────────────────────────────────────
def gateway_settings(g: data.Gateway, exchange_id: str, account: str,
                     magic: Optional[int] = None) -> dict[str, str]:
    """``{NAME: source}`` routing the project through gateway *g*: the
    venue's gateway connector and its loopback port, account and network
    (an MT5 gateway: its port and the project's *magic*)."""
    if g.kind == "mt5":
        return {"VENUE_CLIENT": repr(venues.gateway_connector(exchange_id)),
                "VENUE_CLIENT_OPTIONS": f"{{'gateway_host': {g.host!r}, 'gateway_port': "
                                        f"{int(g.port or 0)}, 'magic': {int(magic or 0)}, "
                                        f"'comment': 'atjte', 'dms_s': 60.0}}"}
    opts = f"{{'gateway_host': {g.host!r}, 'gateway_port': {int(g.port or 0)}, " \
           f"'account': {account!r}, "
    if g.kind in data.NETWORK_KINDS:
        opts += f"'network': {g.network!r}, "
    return {"VENUE_CLIENT": repr(venues.gateway_connector(exchange_id)),
            "VENUE_CLIENT_OPTIONS": opts + "'dms_s': 60.0}"}


def run(ws, src: Path, code_hash: str, name: str, gateway: Optional[str] = None) -> Path:
    """Install the package's code and write its project; returns the new
    strategy folder. Without *gateway* the strategy is UNASSIGNED (no
    gateway, no symbol: its Settings tab picks both); with one, it is routed
    through that gateway on the manifest's own market. Raises ``ValueError``
    written for the user, before anything is written."""
    chk = check(ws, src)
    if chk.code_hash != code_hash:
        raise ValueError("the package changed since it was checked — check it again")
    if not chk.importable:
        raise ValueError(f"a {chk.manifest.base} strategy: this panel imports Single- and "
                         f"Cross-Exchange ones")
    m = chk.manifest
    leg = m.legs["venue"]
    cand = None
    if gateway:
        if not chk.ok:
            raise ValueError("; ".join(chk.problems) or "no gateway can carry its venue leg: "
                             + "; ".join(f"{c.name}: {c.detail}" for c in chk.candidates))
        cand = next((c for c in chk.candidates if c.name == gateway and c.usable), None)
        if cand is None:
            raise ValueError("pick a gateway that can carry the strategy's market")
        ex = venues.normalise(leg["exchange"])
        account = gateway_account(cand.gateway)
        owner = market_owner(ws, ex, leg["symbol"], account, port=cand.gateway.port)
        if owner:
            raise ValueError(f"{leg['symbol']} on {cand.gateway.name} (account {account}) "
                             f"is already traded by {owner.text()}: a second project on "
                             f"the same market and account would read its fills as its own")
    name = slugify(name or (suggest_name(m) if cand else m.name))
    err = name_error(ws, name)
    if err:
        raise ValueError(err)
    # the code first (replacing an older copy of the type), checked again
    inst = ct.install(Path(src), ws, replace=chk.installed_hash is not None)
    if inst.code_hash != code_hash:
        raise ValueError("the package changed since it was checked — check it again")
    path = ws.strategies_dir / name
    path.mkdir(parents=True)
    try:
        proj = path / "project_settings.py"
        shutil.copyfile(templates.project_settings_template("arb" if chk.cross else "single"),
                        proj)
        # unassigned: no venue, no symbol, no gateway — only what the type
        # says of its market
        settings_io.write_settings(proj, {
            "EXCHANGE_ID": repr(""), "SYMBOL_VENUE": repr(""),
            "MARKET_KIND": repr(leg["market_kind"]),
            "UNIT_LABEL": repr(leg.get("unit_label") or "units"),
            "ACCOUNT": repr(""), "VENUE_CLIENT": repr(""), "VENUE_CLIENT_OPTIONS": "{}"})
        if chk.cross:
            # the hedge leg unassigned too (its Settings tab picks the hedge
            # gateway and symbol); sizes in base units; a magic of its own
            hedge = m.legs.get("hedge") or {}
            settings_io.write_settings(proj, {
                "SYMBOL_MT5": repr(""), "MT5_CLIENT_OPTIONS": "{}",
                "SIZE_UNIT": repr("units"),
                "HEDGE_RATIO": repr(float(hedge.get("hedge_ratio") or 1.0)),
                "MT5_MAGIC": repr(next_magic(ws))})
            settings_io.append_settings(proj, {"MT5_CLIENT": (repr(""), "the hedge gateway's "
                                                                       "client (Settings)")})
        sdir = path / "strategies"
        sdir.mkdir()
        (sdir / "__init__.py").write_text("", encoding="utf-8")
        dest = ct.write_strategy_folder(inst.manifest, sdir / m.name)
        # the live file at once (what the bot's first start would copy), so
        # the file to fill in is the one the bot reads
        (dest / "strategy_settings.py").write_text(
            (dest / "strategy_settings_template.py").read_text(encoding="utf-8"),
            encoding="utf-8")
        if cand is not None:
            switch_gateway(ws, path, cand.name)
            set_symbol(ws, path, leg["symbol"])
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return dest


# ── New Strategy's menu: added UNASSIGNED, gateway + symbol set afterwards ──
def unique_name(ws, base: str) -> str:
    """*base*, or *base*_2, _3 … : the first free project name."""
    base = slugify(base)[:36] or "strategy"
    name, n = base, 1
    while name_error(ws, name):
        n += 1
        name = f"{base}_{n}"
    return name


def add(ws, src: Path) -> Path:
    """Add the package at *src* as a new strategy at once, UNASSIGNED: no
    gateway and no symbol yet (its Settings tab picks both), a free name
    (the type's), DRY RUN with every input at its default. Raises
    ValueError, written for the user, writing nothing."""
    chk = check(ws, src)
    if not chk.importable:
        raise ValueError(f"a {chk.manifest.base} strategy: this panel adds Single- and "
                         f"Cross-Exchange ones")
    return run(ws, src, chk.code_hash, unique_name(ws, chk.manifest.name))


# ── a project's gateway and symbol (its Settings tab) ───────────────────────
def type_leg(ws, project_dir: Path) -> dict:
    """The venue leg the project's imported type declares (its manifest:
    exchange, symbol, market_kind, unit_label), or ``{}``."""
    sdir = Path(project_dir) / "strategies"
    try:
        folders = sorted(d for d in sdir.iterdir() if d.is_dir())
    except OSError:
        return {}
    have = None
    for d in folders:
        for f in (d / "strategy_settings.py", d / "strategy_settings_template.py"):
            if not f.is_file():
                continue
            ref = str(literals.read_literals(f, names={"STRATEGY_TYPE"}).get("STRATEGY_TYPE")
                      or "")
            if ct.is_custom(ref):
                have = ct.installed(ws) if have is None else have
                inst = have.get(ct.name_of(ref))
                if inst is not None:
                    return dict(inst.manifest.legs.get("venue") or {})
            break
    return {}


def _kind_of(row: dict) -> str:
    return str(row.get("kind") or row.get("type") or "")


def symbol_list(g: data.Gateway, want_kind: str = "auto") -> Optional[list[str]]:
    """The symbols *g* lists of the kind a strategy needs, or None when it
    publishes no list (a CCXT gateway; one never started): any symbol may
    be typed then, and the bot checks it at start."""
    markets = g.markets()
    if markets is None:
        return None
    return [str(r["symbol"]) for r in markets
            if want_kind in ("auto", "", None) or _kind_of(r) in ("", want_kind)]


def venue_gateways(ws, want_kind: str = "auto",
                   leg: Optional[dict] = None) -> list[data.Gateway]:
    """Every gateway a Single-Exchange strategy can trade through, on any
    venue — a gateway whose market list has no market of *want_kind* left
    out (a spot strategy is never offered an MT5 terminal's CFDs), and, when
    the type says where it runs (*leg*'s ``supported``), only those."""
    out = []
    for g in data.gateways(ws):
        if g.error or g.kind not in data.VENUE_KINDS or not venues.is_supported(g.exchange):
            continue
        if leg and not ct.gateway_supported(leg, g.name, g.kind, g.exchange):
            continue
        lst = leg_symbols(g, leg or {"market_kind": want_kind})
        if lst is not None and not lst:
            continue
        out.append(g)
    return out


def leg_symbols(g: data.Gateway, leg: dict) -> Optional[list[str]]:
    """The symbols *g* offers a type's venue *leg*: of its kind, and only
    its ``supported`` ones when it lists some (a gateway listing no
    markets then offers those)."""
    lst = symbol_list(g, str(leg.get("market_kind") or "auto"))
    only = ct.supported_of(leg)["symbols"]
    if not only:
        return lst
    return list(only) if lst is None else [x for x in lst if x in only]


def _project_leg(ws, project_dir: Path) -> dict:
    leg = type_leg(ws, project_dir)
    leg.setdefault("market_kind", "auto")
    return leg


def project_gateway(ws, project_dir: Path) -> Optional[data.Gateway]:
    """The gateway a project trades through (its venue and port), or None:
    an unassigned project has none."""
    lit = literals.read_literals(Path(project_dir) / "project_settings.py")
    opts = lit.get("VENUE_CLIENT_OPTIONS")
    port = opts.get("gateway_port") if isinstance(opts, dict) else None
    host = str(opts.get("gateway_host") or "127.0.0.1") if isinstance(opts, dict) else ""
    ex = venues.normalise(str(lit.get("EXCHANGE_ID") or ""))
    if port is None or not lit.get("VENUE_CLIENT"):
        return None
    return next((g for g in data.gateways(ws) if not g.error and g.kind in data.VENUE_KINDS
                 and g.serves(host, port) and (not ex or g.exchange == ex)), None)


def gateway_choices(ws, project_dir: Path) -> tuple[Optional[str], list[str]]:
    """``(current, choices)``: the project's gateway (None: unassigned) and
    every gateway it can trade through (the current one always listed)."""
    cur = project_gateway(ws, project_dir)
    leg = _project_leg(ws, project_dir)
    names = [g.name for g in venue_gateways(ws, leg["market_kind"], leg)]
    if cur is not None and cur.name not in names:
        names.insert(0, cur.name)
    return (cur.name if cur else None), names


@dataclass
class GatewayMarkets:
    """What the Settings tab's SYMBOL offers on one gateway."""
    exchange: str
    #: the symbols to pick from (None: the gateway lists none — typed)
    symbols: Optional[list[str]]
    #: symbols another project already trades through this gateway / on
    #: this account, as its quote or its hedge leg: not offered
    taken: dict[str, Owner] = field(default_factory=dict)


def symbol_choices(ws, project_dir: Path) -> dict[str, GatewayMarkets]:
    """Per gateway the project can trade through: its venue and the symbols
    it may pick there (one project per market + account: a symbol another
    project trades on that account, or through that gateway as its quote or
    its hedge leg, is not offered)."""
    project_dir = Path(project_dir)
    leg = _project_leg(ws, project_dir)
    owned = _owned(ws, project_dir.name)
    gws = venue_gateways(ws, leg["market_kind"], leg)
    cur = project_gateway(ws, project_dir)
    if cur is not None and all(g.name != cur.name for g in gws):
        gws.insert(0, cur)
    out = {}
    for g in gws:
        lst = leg_symbols(g, leg)
        acct = gateway_account(g)
        taken = {}
        if lst is not None:
            for sym in lst:
                who = _owner_of(owned, leg_keys(g.exchange, sym, acct, g.port))
                if who:
                    taken[sym] = who
            lst = [x for x in lst if x not in taken]
        out[g.name] = GatewayMarkets(g.exchange, lst, taken)
    return out


def _running(project_dir: Path) -> Optional[str]:
    """A strategy of the project whose bot runs (its heartbeat fresh)."""
    try:
        folders = [d for d in (Path(project_dir) / "strategies").iterdir() if d.is_dir()]
    except OSError:
        return None
    for d in folders:
        try:
            age = time.time() - (d / data.STATE_NAME).stat().st_mtime
        except OSError:
            continue
        if age < data.HEARTBEAT_FRESH_S:
            return d.name
    return None


def _refuse_running(project_dir: Path, what: str) -> None:
    from . import procs
    who = _running(project_dir)
    try:
        starting = any(procs.starting(d) for d in (Path(project_dir) / "strategies").iterdir())
    except OSError:
        starting = False
    if who or starting:
        raise ValueError(f"its bot is running: stop it before you {what}")


def rename_project(ws, project_dir: Path, new: str) -> Path:
    """The project's folder renamed to *new* (a free project name); returns
    the new folder. Refused while its bot runs. Its report and state move
    with it; the reporting database files it under the new key."""
    project_dir = Path(project_dir)
    new = str(new or "").strip()
    if new == project_dir.name:
        return project_dir
    _refuse_running(project_dir, "rename it")
    err = name_error(ws, new)
    if err:
        raise ValueError(err)
    dest = ws.strategies_dir / new
    try:
        project_dir.rename(dest)
    except OSError as e:
        raise ValueError(f"could not rename it: {e}") from None
    return dest


def remove_project(ws, project_dir: Path) -> Path:
    """The project MOVED to the workspace's archive (nothing erased: moving
    it back restores it); returns where it went. Refused while its bot runs."""
    project_dir = Path(project_dir)
    _refuse_running(project_dir, "remove it")
    archive = Path(ws.archive_dir)
    dest = archive / project_dir.name
    if dest.exists():
        dest = archive / f"{project_dir.name}_{time.strftime('%Y%m%d_%H%M%S')}"
    try:
        archive.mkdir(parents=True, exist_ok=True)
        shutil.move(str(project_dir), str(dest))
    except OSError as e:
        raise ValueError(f"could not move it to the archive: {e}") from None
    return dest


def switch_gateway(ws, project_dir: Path, gateway: Optional[str]) -> Path:
    """Route the project through *gateway* (its venue, connector, port,
    account, network; an MT5 project keeps its magic); None makes it
    unassigned again. The symbol is kept only where the new gateway carries
    it (same venue, listed, not another project's on that account), else
    cleared for the Settings tab to pick. Returns ``project_settings.py``;
    raises ValueError, writing nothing, when that gateway cannot carry it."""
    project_dir = Path(project_dir)
    proj = project_dir / "project_settings.py"
    # a running bot keeps what it started with until restarted (the panel says so)
    lit = literals.read_literals(proj)
    if not gateway:
        settings_io.write_settings(proj, {
            "EXCHANGE_ID": repr(""), "SYMBOL_VENUE": repr(""), "ACCOUNT": repr(""),
            "VENUE_CLIENT": repr(""), "VENUE_CLIENT_OPTIONS": "{}"})
        return proj
    leg = _project_leg(ws, project_dir)
    kind = leg["market_kind"]
    g = next((g for g in venue_gateways(ws, kind, leg) if g.name == gateway), None)
    if g is None:
        only = ct.supported_of(leg)["gateways"]
        raise ValueError(f"the strategy runs only through {', '.join(only)}" if only else
                         f"no gateway named {gateway!r} can carry a "
                         f"{kind if kind != 'auto' else ''} strategy here".replace("  ", " "))
    ex = g.exchange
    account = gateway_account(g)
    sym = str(lit.get("SYMBOL_VENUE") or "")
    # an unassigned project's symbol (a preset's hint) may name no venue
    old_ex = venues.normalise(str(lit.get("EXCHANGE_ID") or ""))
    keep = bool(sym) and old_ex in ("", ex)
    if keep:
        lst = leg_symbols(g, leg)
        keep = (lst is None or sym in lst) and not market_owner(
            ws, ex, sym, account, skip=project_dir.name, port=g.port)
    magic = None
    if g.kind == "mt5":
        old = lit.get("VENUE_CLIENT_OPTIONS")
        magic = (old.get("magic") if isinstance(old, dict) else None) or next_magic(ws, g)
    settings_io.write_settings(proj, {
        "EXCHANGE_ID": repr(ex), "ACCOUNT": repr(account),
        **({} if keep else {"SYMBOL_VENUE": repr("")}),
        **gateway_settings(g, ex, account, magic)})
    if keep and not lit.get("VENUE_CLIENT"):
        # the hint becomes the market: its kind and unit label written too
        try:
            set_symbol(ws, project_dir, sym)
        except ValueError:
            settings_io.write_settings(proj, {"SYMBOL_VENUE": repr("")})
    return proj


def unit_label_for(ws, project_dir: Path, g: data.Gateway, symbol: str) -> str:
    """What one base unit of *symbol* is called: the type's own label on its
    own symbol, else the market's base (``BTC/USD`` → BTC), else the symbol."""
    leg = type_leg(ws, project_dir)
    if leg.get("symbol") == symbol and leg.get("unit_label"):
        return str(leg["unit_label"])
    row = next((r for r in g.markets() or [] if r.get("symbol") == symbol), {})
    if row.get("base"):
        return str(row["base"])
    return symbol.split("/")[0] if "/" in symbol else symbol


def set_symbol(ws, project_dir: Path, symbol: Optional[str]) -> Path:
    """The project's market: *symbol* on its gateway (empty / None: none,
    the strategy unassigned). Checked against the gateway's market list
    (when it has one) and one project per market + account. Writes
    SYMBOL_VENUE, MARKET_KIND and UNIT_LABEL; returns ``project_settings.py``;
    raises ValueError, writing nothing."""
    project_dir = Path(project_dir)
    proj = project_dir / "project_settings.py"
    # a running bot keeps what it started with until restarted (the panel says so)
    symbol = str(symbol or "").strip()
    if not symbol:
        settings_io.write_settings(proj, {"SYMBOL_VENUE": repr("")})
        return proj
    g = project_gateway(ws, project_dir)
    if g is None:
        raise ValueError(f"pick its {data.gateway_name(bool(type_hedge(ws, project_dir)))} "
                         f"first: the symbol is one of that gateway's markets")
    leg = _project_leg(ws, project_dir)
    if not ct.symbol_supported(leg, symbol):
        raise ValueError("the strategy runs only on "
                         + ", ".join(ct.supported_of(leg)["symbols"]))
    kind = leg["market_kind"]
    markets = g.markets()
    row = None
    if markets is not None:
        row = next((r for r in markets if r.get("symbol") == symbol), None)
        if row is None:
            raise ValueError(f"{symbol} is not in {g.name}'s market list")
        if kind != "auto" and _kind_of(row) not in ("", kind):
            raise ValueError(f"{symbol} is a {_kind_of(row)} market: the strategy needs {kind}")
    account = gateway_account(g)
    owner = market_owner(ws, g.exchange, symbol, account, skip=project_dir.name, port=g.port)
    if owner:
        raise ValueError(f"{symbol} on {g.name} (account {account}) is already traded by "
                         f"{owner.text()}: one project per market, quote or hedge")
    market_kind = kind if kind != "auto" else ((_kind_of(row) if row else "") or "auto")
    settings_io.write_settings(proj, {
        "SYMBOL_VENUE": repr(symbol), "MARKET_KIND": repr(market_kind),
        "UNIT_LABEL": repr(unit_label_for(ws, project_dir, g, symbol))})
    return proj


# ── a Cross-Exchange project's hedge gateway and symbol ─────────────────────
def type_hedge(ws, project_dir: Path) -> dict:
    """The hedge leg the project's imported type declares (``platform``,
    ``symbol``, ``hedge_ratio``), or ``{}`` (a Single-Exchange type)."""
    sdir = Path(project_dir) / "strategies"
    try:
        folders = sorted(d for d in sdir.iterdir() if d.is_dir())
    except OSError:
        return {}
    for d in folders:
        for f in (d / "strategy_settings.py", d / "strategy_settings_template.py"):
            if not f.is_file():
                continue
            ref = str(literals.read_literals(f, names={"STRATEGY_TYPE"}).get("STRATEGY_TYPE")
                      or "")
            inst = ct.installed(ws).get(ct.name_of(ref)) if ct.is_custom(ref) else None
            if inst is not None and inst.manifest.base == CROSS:
                return dict(inst.manifest.legs.get("hedge") or {})
            return {}
    return {}


@dataclass
class HedgeEnd:
    """A gateway's hedge side: where a bot's hedge client connects, and the
    symbols it hedges (None: it publishes no list — typed)."""
    gateway: data.Gateway
    port: int
    symbols: Optional[list[str]]

    @property
    def kind(self) -> str:
        return self.gateway.kind


def hedge_end(g: data.Gateway) -> Optional[HedgeEnd]:
    """*g*'s hedge side, or None when it has none: an MT5 or cTrader
    gateway (its own port and symbols), or an IBKR gateway with a ``hedge``
    block (its listener and the hedge symbols' names, ``MES202703``)."""
    if g.error or g.kind not in HEDGE_KINDS:
        return None
    if g.kind == "ibkr":
        from ..gateways.ibkr import config as ibcfg
        h = g.config.get("hedge")
        if not isinstance(h, dict):
            return None
        names = []
        for raw in h.get("symbols") or ():
            try:
                names.append(ibcfg.parse_hedge_symbol(raw).name)
            except Exception:                                # noqa: BLE001
                continue
        if not names:
            return None
        try:
            port = int(h.get("listen_port") or ibcfg.HEDGE_LISTEN_PORTS[g.network or "live"])
        except (KeyError, TypeError, ValueError):
            return None
        return HedgeEnd(g, port, names)
    markets = g.markets()
    if g.port is None:
        return None
    return HedgeEnd(g, int(g.port),
                    None if markets is None else [str(r["symbol"]) for r in markets])


def hedge_ends(ws, hedge: dict) -> list[HedgeEnd]:
    """Every gateway that can carry the type's hedge leg: of its platform."""
    plat = str(hedge.get("platform") or "mt5").lower()
    return [e for e in (hedge_end(g) for g in data.gateways(ws)
                        if g.kind == plat) if e is not None]


def project_hedge(ws, project_dir: Path) -> Optional[HedgeEnd]:
    """The hedge gateway a project hedges on (its client and port), or None."""
    lit = literals.read_literals(Path(project_dir) / "project_settings.py")
    client = str(lit.get("MT5_CLIENT") or "")
    opts = lit.get("MT5_CLIENT_OPTIONS")
    port = _port(opts)
    host = str(opts.get("gateway_host") or "127.0.0.1") if isinstance(opts, dict) else ""
    if not client or port is None:
        return None
    kind = next((k for k, c in venues.HEDGE_CONNECTORS.items() if c == client), None)
    for g in data.gateways(ws):
        if g.kind != kind:
            continue
        e = hedge_end(g)
        if e is not None and e.port == port and data.same_host(g.host, host):
            return e
    return None


def hedge_choices(ws, project_dir: Path) -> tuple[Optional[str], list[str]]:
    """``(current, choices)``: the project's hedge gateway (None: none yet)
    and every gateway that can carry its type's hedge leg."""
    cur = project_hedge(ws, project_dir)
    names = [e.gateway.name for e in hedge_ends(ws, type_hedge(ws, project_dir))]
    if cur is not None and cur.gateway.name not in names:
        names.insert(0, cur.gateway.name)
    return (cur.gateway.name if cur else None), names


def hedge_symbol_choices(ws, project_dir: Path) -> dict[str, GatewayMarkets]:
    """Per hedge gateway: the symbols the project may hedge there (one
    project per hedge symbol and gateway: another's is not offered)."""
    project_dir = Path(project_dir)
    owned = _owned(ws, project_dir.name)
    ends = hedge_ends(ws, type_hedge(ws, project_dir))
    cur = project_hedge(ws, project_dir)
    if cur is not None and all(e.gateway.name != cur.gateway.name for e in ends):
        ends.insert(0, cur)
    out = {}
    for e in ends:
        lst, taken = e.symbols, {}
        if lst is not None:
            for sym in lst:
                who = _owner_of(owned, {("port", e.port, sym)})
                if who:
                    taken[sym] = who
            lst = [x for x in lst if x not in taken]
        out[e.gateway.name] = GatewayMarkets(e.kind, lst, taken)
    return out


def switch_hedge(ws, project_dir: Path, gateway: Optional[str]) -> Path:
    """Hedge the project on *gateway* (its client, host and port); None
    leaves it with no hedge gateway. The hedge symbol is kept where the new
    gateway carries it, else cleared. Returns ``project_settings.py``;
    raises ValueError, writing nothing."""
    project_dir = Path(project_dir)
    proj = project_dir / "project_settings.py"
    lit = literals.read_literals(proj)
    if not gateway:
        settings_io.write_settings(proj, {"MT5_CLIENT": repr(""), "MT5_CLIENT_OPTIONS": "{}",
                                          "SYMBOL_MT5": repr("")})
        return proj
    hedge = type_hedge(ws, project_dir)
    e = next((e for e in hedge_ends(ws, hedge) if e.gateway.name == gateway), None)
    if e is None:
        raise ValueError(f"no {hedge.get('platform') or 'mt5'} gateway named {gateway!r} "
                         f"can carry the hedge here")
    sym = str(lit.get("SYMBOL_MT5") or "")
    keep = bool(sym) and (e.symbols is None or sym in e.symbols)
    settings_io.write_settings(proj, {
        "MT5_CLIENT": repr(venues.HEDGE_CONNECTORS[e.kind]),
        "MT5_CLIENT_OPTIONS": f"{{'gateway_host': {e.gateway.host!r}, "
                              f"'gateway_port': {int(e.port)}}}",
        **({} if keep else {"SYMBOL_MT5": repr("")})})
    return proj


def set_hedge_symbol(ws, project_dir: Path, symbol: Optional[str]) -> Path:
    """The project's hedge symbol on its hedge gateway (empty: none).
    Checked against that gateway's list and one project per hedge symbol."""
    project_dir = Path(project_dir)
    proj = project_dir / "project_settings.py"
    symbol = str(symbol or "").strip()
    if not symbol:
        settings_io.write_settings(proj, {"SYMBOL_MT5": repr("")})
        return proj
    e = project_hedge(ws, project_dir)
    if e is None:
        raise ValueError("pick its HEDGE_GATEWAY first: the hedge symbol is one of its symbols")
    if e.symbols is not None and symbol not in e.symbols:
        raise ValueError(f"{symbol} is not a hedge symbol of {e.gateway.name}"
                         + (f" ({', '.join(e.symbols)})" if e.symbols else ""))
    who = _owner_of(_owned(ws, project_dir.name), {("port", e.port, symbol)})
    if who:
        raise ValueError(f"{symbol} on {e.gateway.name} is already hedged by {who.text()}: "
                         f"one project per hedge book")
    settings_io.write_settings(proj, {"SYMBOL_MT5": repr(symbol)})
    return proj


# ── presets: a strategy from one, one from a strategy ───────────────────────
def _strategy_at(ws, project_dir: Path) -> data.Strategy:
    project_dir = Path(project_dir)
    s = next((s for s in data.strategies(ws).values()
              if Path(s.project_dir) == project_dir), None)
    if s is None:
        raise ValueError(f"{project_dir.name} is not a strategy of this panel here")
    return s


def preset_values(s: data.Strategy) -> dict:
    """What a preset of *s* keeps: every input of its template at the value
    it runs, and the engine's settings (its risk limits) that the strategy
    or its project sets."""
    if s.manifest is None:
        raise ValueError(f"{s.project}: its template is not installed")
    run_with = data.resolved(s)
    own = literals.read_literals(s.settings_file)
    proj = literals.read_literals(Path(s.project_dir) / "project_settings.py")
    out = {i.name: run_with[i.name] for i in s.manifest.inputs if i.name in run_with}
    engine_specs = data.engine_specs(s.engine)
    for spec in engine_specs:
        if spec.name not in out and (spec.name in own or spec.name in proj):
            out[spec.name] = own.get(spec.name, proj.get(spec.name))
    # a value still unset (None where None is not a value) is left out:
    # the strategy made from the preset asks for it as this one does
    specs = presets.specs_of(s.manifest, engine_specs)
    return {k: v for k, v in out.items()
            if v is not None or (k in specs and specs[k].optional)}


def save_preset(ws, project_dir: Path, name: str, *, notes: str = "",
                replace: bool = False) -> presets.Preset:
    """Save the strategy of *project_dir* as the preset *name* of its
    template: its settings and its market (symbol, venue, kind), never its
    gateway, account or run mode. Raises ValueError, writing nothing."""
    s = _strategy_at(ws, project_dir)
    values = preset_values(s)
    inst = ct.installed(ws).get(s.manifest.name)
    market = {}
    if s.symbol:
        kind = literals.read_literals(Path(s.project_dir) / "project_settings.py",
                                      names={"MARKET_KIND"}).get("MARKET_KIND")
        market = {"exchange": s.exchange, "symbol": s.symbol,
                  "market_kind": str(kind or "")}
    p = presets.build(name, s.manifest, inst.code_hash if inst else "", values,
                      market=market, notes=notes, source=s.project,
                      extra=data.engine_specs(s.engine))
    presets.save(ws, p, replace=replace)
    return p


def _write_values(path: Path, values: dict) -> None:
    have = literals.read_literals(path)
    change = {k: repr(v) for k, v in values.items() if k in have}
    add_ = {k: (repr(v), "from the saved strategy") for k, v in values.items() if k not in have}
    settings_io.write_settings(path, change)
    settings_io.append_settings(path, add_)


def preset_market(ws, project_dir: Path, p: presets.Preset) -> str:
    """Put the preset's market on the new project: through the ONE gateway
    that lists its symbol, carries the template and has nobody trading it;
    else left as a hint (the symbol, its venue) for the Settings tab, the
    strategy unassigned. Returns what happened, for the user."""
    sym = p.symbol
    if not sym:
        return (f"under Unassigned: pick its {data.picks(bool(type_hedge(ws, project_dir)))} "
                f"on its Settings tab")
    project_dir = Path(project_dir)
    leg = _project_leg(ws, project_dir)
    if not ct.symbol_supported(leg, sym):
        return (f"its symbol {sym} is not one the template runs on: pick one on its "
                f"Settings tab")
    ex = venues.normalise(p.market.get("exchange"))
    fits = []
    for g in venue_gateways(ws, leg["market_kind"], leg):
        if ex and g.exchange != ex:
            continue
        lst = leg_symbols(g, leg)
        if (sym not in lst) if lst is not None else not ex:
            continue
        if market_owner(ws, g.exchange, sym, gateway_account(g),
                        skip=project_dir.name, port=g.port):
            continue
        fits.append(g)
    if len(fits) == 1:
        try:
            switch_gateway(ws, project_dir, fits[0].name)
            set_symbol(ws, project_dir, sym)
            return f"trading {sym} through {fits[0].name}"
        except ValueError:
            switch_gateway(ws, project_dir, None)
            fits = []
    settings_io.write_settings(project_dir / "project_settings.py",
                               {"EXCHANGE_ID": repr(ex), "SYMBOL_VENUE": repr(sym)})
    why = (f"{len(fits)} gateways can trade {sym}" if fits
           else f"no gateway here can take {sym}")
    return (f"under Unassigned ({why}): pick its "
            f"{data.gateway_name(bool(type_hedge(ws, project_dir)))} on its Settings tab")


def add_preset(ws, src: Path, p: presets.Preset) -> tuple[Path, list[str]]:
    """Add a strategy of the template at *src* with the preset's settings,
    in DRY RUN, named after the preset; its market placed by
    :func:`preset_market`. Returns ``(strategy folder, notes for the
    user)``. Raises ValueError, writing nothing, when the preset does not
    fit the template."""
    chk = check(ws, src)
    if not chk.importable:
        raise ValueError(f"a {chk.manifest.base} strategy: this panel adds Single- and "
                         f"Cross-Exchange ones")
    values, notes = presets.check_inputs(p, chk.manifest,
                                         data.engine_specs("arb" if chk.cross else "single"))
    note = presets.code_note(p, chk.code_hash)
    if note:
        notes.insert(0, note)
    dest = run(ws, src, chk.code_hash, unique_name(ws, p.name))
    project = dest.parent.parent
    try:
        _write_values(dest / "strategy_settings.py", values)
        proj = project / "project_settings.py"
        if "SAVED_STRATEGY" in literals.read_literals(proj):
            settings_io.write_settings(proj, {"SAVED_STRATEGY": repr(p.name)})
        else:
            settings_io.append_settings(proj, {"SAVED_STRATEGY": (
                repr(p.name), "the saved strategy it was made from (a copy: editing "
                "that one changes nothing here)")})
    except Exception:
        shutil.rmtree(project, ignore_errors=True)
        raise
    notes.insert(0, preset_market(ws, project, p))
    return dest, notes


#: what Duplicate copies of a strategy folder (never its state, logs, report)
_DUP_FILES = ("strategy_settings.py", "strategy_settings_template.py")


def duplicate_project(ws, project_dir: Path) -> Path:
    """A copy of the project's SETTINGS as a new project (named
    ``<name>_2``, ``_3`` …): every value of its files, but UNASSIGNED (no
    gateway, account, symbol or magic — it never takes the original's
    market) and in DRY RUN; no state, position, logs or report. Returns the
    new strategy folder; raises ValueError, writing nothing."""
    project_dir = Path(project_dir)
    proj = project_dir / "project_settings.py"
    if not proj.is_file():
        raise ValueError(f"{project_dir.name} has no project_settings.py")
    try:
        folders = sorted(d for d in (project_dir / "strategies").iterdir()
                         if d.is_dir() and not d.name.startswith(("_", ".")))
    except OSError:
        folders = []
    if not folders:
        raise ValueError(f"{project_dir.name} has no strategy folder")
    name = unique_name(ws, project_dir.name)
    path = ws.strategies_dir / name
    path.mkdir(parents=True)
    try:
        shutil.copyfile(proj, path / "project_settings.py")
        settings_io.write_settings(path / "project_settings.py", {
            "EXCHANGE_ID": repr(""), "SYMBOL_VENUE": repr(""), "ACCOUNT": repr(""),
            "VENUE_CLIENT": repr(""), "VENUE_CLIENT_OPTIONS": "{}"})
        if "MT5_CLIENT" in literals.read_literals(path / "project_settings.py"):
            # a Cross-Exchange project: no hedge gateway or symbol either, and
            # a hedge book (magic) of its own, never the original's
            settings_io.write_settings(path / "project_settings.py", {
                "SYMBOL_MT5": repr(""), "MT5_CLIENT": repr(""), "MT5_CLIENT_OPTIONS": "{}",
                "MT5_MAGIC": repr(next_magic(ws))})
        sdir = path / "strategies"
        sdir.mkdir()
        (sdir / "__init__.py").write_text("", encoding="utf-8")
        for d in folders:
            dest = sdir / d.name
            dest.mkdir()
            (dest / f"{d.name}.py").write_text(templates.shim_source(d.name), encoding="utf-8")
            for f in _DUP_FILES:
                if (d / f).is_file():
                    shutil.copyfile(d / f, dest / f)
                    if "LIVE_TRADING" in literals.read_literals(dest / f):
                        settings_io.write_settings(dest / f, {"LIVE_TRADING": "False"})
        if "LIVE_TRADING" in literals.read_literals(path / "project_settings.py"):
            settings_io.write_settings(path / "project_settings.py", {"LIVE_TRADING": "False"})
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path / "strategies" / folders[0].name

