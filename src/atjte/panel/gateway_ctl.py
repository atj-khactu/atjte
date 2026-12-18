"""The Gateways tab's controls — start, stop, delete and set up a gateway —
with no UI (the form is :func:`atjte.panel.webactions.gateway_form`).

- **Start**: ``python -m atjte.gateways.fix <folder>`` (the
  ``atjte-gateway`` entry point, which picks the daemon from the folder's
  kind), detached, its output in the folder's ``logs/``
  (:mod:`.procs`). Refused while it runs, or when its own loader says a
  setting is missing.
- **Stop**: its ``stop.signal`` — the daemon cancels every client's orders
  and exits. Never a kill.
- **Delete**: refused while it runs or while a project of the workspace
  names its port; the folder is MOVED to
  ``gateways/_removed/<kind>/<name>-<stamp>/`` (nothing erased: moving it
  back restores it).
- **Setup**: a new gateway (the kind's template, its own ``scaffold``) or
  an edit. Settings go to ``gateway.json``, credentials to the gateway's
  own ``gateway.env`` by NAME: a secret is never read back into the form
  (a blank field keeps what is saved). The loopback token is generated,
  never typed, and written to the workspace's ``env/.env`` too (what the
  bots read). Refused when another listed workspace holds the same
  account / key / terminal (:func:`atjte.gateways.identity.clashes`), and
  undone when the gateway's own loader refuses what was written.
- **Key pair** (a venue that signs with a key pair the user makes: Revolut
  X): Generate keys writes a new private key to the gateway's own
  ``gateway.env`` (:mod:`atjte.gateways.keypair`); the panel only ever shows
  its PUBLIC half, to paste where the venue's API key is made.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import secrets
import shutil
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .. import credentials, literals
from .. import gateways as _gw
from ..gateways import identity
from ..gateways import keypair as _keypair
from . import data, procs

REMOVED_DIR = "_removed"
CONFIG = "gateway.json"
ENV = "gateway.env"


class SetupError(ValueError):
    """Refused, in words for the user (never a secret's value)."""


# ── start / stop / delete ────────────────────────────────────────────────────
def state(g: data.Gateway) -> str:
    """running | stopping | starting | stopped (from the heartbeat; a stop
    request left behind by a stopped daemon is cleared). A REMOTE gateway:
    running | stopped | unreachable (its host does not answer)."""
    if g.remote is not None:
        if g.running:
            return "running"
        return "unreachable" if g.remote.get("error") else "stopped"
    if g.running:
        procs.started(g.dir)
        return "stopping" if procs.stopping(g.dir) else "running"
    if procs.starting(g.dir):
        return "starting"
    procs.clear_stop(g.dir)
    return "stopped"


def _config_module(kind: str):
    return importlib.import_module(f"atjte.gateways.{kind}.config")


def missing(g: data.Gateway) -> list[str]:
    """What the gateway's own loader says is missing ([] = complete); a
    loader refusal is returned as one item."""
    if g.remote is not None:
        return []
    try:
        cfg = _config_module(g.kind).load(str(g.dir))
    except Exception as e:                                   # noqa: BLE001
        return [str(e)]
    if getattr(cfg, "complete", True):
        return []
    return [str(m) for m in getattr(cfg, "missing", [])] or ["settings"]


def command(g: data.Gateway) -> list[str]:
    """``atjte-gateway [--venue KIND] <folder>``: the kind named, since a
    folder PATH alone is taken by the first daemon whose loader reads it
    (a Kraken FIX folder takes no ``--venue``: there it is the dialect)."""
    venue = [] if g.kind == "fix" else ["--venue", g.kind]
    return [procs.python(), "-m", "atjte.gateways.fix", *venue, str(g.dir)]


def _on_its_host(g: data.Gateway) -> SetupError:
    return SetupError(f"{g.name} runs on its gateway host ({g.remote['host']}): start, stop "
                      f"and set it up on that host's page, "
                      f"http://{g.remote['host']}:{g.remote['status_port']}/")


def start(ws, g: data.Gateway) -> str:
    if g.remote is not None:
        raise _on_its_host(g)
    st = state(g)
    if st != "stopped":
        raise SetupError(f"{g.name} is {st}")
    gaps = missing(g)
    if gaps:
        raise SetupError(f"{g.name} is not ready — missing {', '.join(gaps)} "
                         f"(Setup sets them)")
    pid = procs.spawn(command(g), g.dir, "gateway", ws.root)
    return f"started {g.name} (pid {pid}), port {g.port}"


def stop(g: data.Gateway) -> str:
    if g.remote is not None:
        raise _on_its_host(g)
    st = state(g)
    if st not in ("running", "starting"):
        raise SetupError(f"{g.name} is {st}")
    procs.request_stop(g.dir)
    return f"stopping {g.name}: its clients' orders are cancelled on the way out"


def _ports(proj_dir: Path) -> set[tuple[str, int]]:
    """``(host, port)`` of every gateway the project's settings name."""
    lit = literals.read_literals(proj_dir / "project_settings.py")
    out = set()
    for name in ("VENUE_CLIENT_OPTIONS", "MT5_CLIENT_OPTIONS"):
        opts = lit.get(name)
        if isinstance(opts, dict) and isinstance(opts.get("gateway_port"), int):
            out.add((str(opts.get("gateway_host") or "127.0.0.1"), int(opts["gateway_port"])))
    return out


def users(ws, g: data.Gateway) -> list[str]:
    """The workspace's projects whose order or hedge gateway is *g*'s port."""
    ports = {g.port} | ({int(g.config["hedge"]["listen_port"])}
                       if isinstance(g.config.get("hedge"), dict)
                       and isinstance(g.config["hedge"].get("listen_port"), int) else set())
    ports.discard(None)
    mine = lambda hp: hp[1] in ports and data.same_host(hp[0], g.host)   # noqa: E731
    out = []
    try:
        projects = sorted(p for p in ws.strategies_dir.iterdir()
                          if (p / "project_settings.py").is_file())
    except OSError:
        return out
    for p in projects:
        if any(mine(hp) for hp in _ports(p)):
            out.append(p.name)
    return out


def delete_blockers(ws, g: data.Gateway) -> list[str]:
    out = []
    st = state(g)
    if g.remote is None and st != "stopped":
        out.append(f"{g.name} is {st}: stop it first")
    used = users(ws, g)
    if used:
        out.append(f"project(s) set to use it: {', '.join(used)}")
    return out


def delete(ws, g: data.Gateway, now: Optional[float] = None) -> Path:
    """Move the gateway's folder to ``gateways/_removed/<kind>/<name>-<stamp>/``
    (a REMOTE gateway: its registry entry and its two secrets go; the
    gateway itself runs on, on its host)."""
    why = delete_blockers(ws, g)
    if why:
        raise SetupError("; ".join(why))
    if g.remote is not None:
        from ..gateways import remote
        remote.remove(ws, g.dir.name)
        return g.dir
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    dest = Path(ws.gateways_dir) / REMOVED_DIR / g.kind / f"{g.dir.name}-{stamp}"
    if dest.exists():
        raise SetupError(f"{dest.name} exists already: try again in a second")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(g.dir), str(dest))
    except OSError as e:
        raise SetupError(f"could not move it ({e.strerror or e}): is a file in "
                         f"{g.dir} open in another program?") from None
    return dest


# ── setup ────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Field:
    key: str                 # the gateway.json key, or the gateway.env NAME
    label: str
    where: str               # json | env | key (a CCXT key, named per exchange) | acct
    kind: str = "text"       # text | secret | number | select | list
    required: bool = False
    options: tuple = ()
    default: Any = None
    hint: str = ""
    create_only: bool = False


@dataclass(frozen=True)
class Kind:
    id: str                  # the gateways/<kind> folder
    label: str
    token: str               # the loopback token's NAME
    port: int                # the default listen port
    fields: tuple


HL_SUB_PREFIX = "hyperliquid_sub_account_"

#: where a gateway listens: this machine only, or the tailnet (a gateway host
#: serving bots on other machines, :mod:`atjte.gateways.remote`)
LISTEN_HOST = Field("listen_host", "Listen on", "json", "select",
                    options=("127.0.0.1", "tailscale"), default="127.0.0.1",
                    hint="127.0.0.1 = bots on this machine; tailscale = bots on other "
                         "machines of the tailnet (a gateway host), never the internet")

KINDS: dict[str, Kind] = {k.id: k for k in (
    Kind("mt5", "MetaTrader 5", "mt5_gateway_token", 5620, (
        Field("mt5_path", "Terminal", "env", required=True,
              hint=r"the terminal64.exe this gateway owns — one gateway per terminal"),
        Field("mt5_login", "Account number", "env",
              hint="the account the terminal must be on: any other is refused"),
        Field("mt5_server", "Server", "env",
              hint="only to log the terminal in; empty = attach to it as it is"),
        Field("mt5_password", "Password", "env", "secret",
              hint="only to log the terminal in; empty = attach to it as it is"),
        Field("tick_poll_ms", "Tick poll (ms)", "json", "number", default=10),
        LISTEN_HOST,
    )),
    Kind("databento", "Databento (CME data)", "db_gateway_token", 5670, (
        Field("databento_api_key", "API key", "env", "secret", required=True,
              hint="db-… from databento.com: billed per historical request, live by "
                   "subscription"),
        Field("dataset", "Dataset", "json", default="GLBX.MDP3",
              hint="GLBX.MDP3 = CME Globex"),
        Field("symbols", "Bar symbols", "json", "list", default=(),
              hint="comma-separated, for bars (GCZ6, 6E.c.0); empty for a quotes-only "
                   "gateway: a bot subscribes the future it prices off"),
        Field("quote_schema", "Live quotes", "json", "select",
              options=("mbp-1", "mbp-10", "cmbp-1"), default="mbp-1",
              hint="mbp-1 top of book, mbp-10 the 10-level book, cmbp-1 with CME's "
                   "implied prices"),
        LISTEN_HOST,
    )),
    Kind("hyperliquid", "Hyperliquid", "hl_gateway_token", 5610, (
        Field("network", "Network", "json", "select", options=("mainnet", "testnet"),
              default="mainnet", create_only=True),
        Field("account_type", "Account to trade", "acct", "select", options=("main", "sub"),
              default="main", hint="one account per gateway"),
        Field("hyperliquid_private_key", "Signing key", "env", "secret", required=True,
              hint="an API wallet approved on the main account, or its own key"),
        Field("hyperliquid_wallet_address", "Main account address", "env", required=True,
              hint="the MAIN account (not the API wallet), for a sub-account too "
                   "(0x…; HL:0x… as Hyperliquid copies it is fine)"),
        Field("sub_account_address", "Sub-account address", "acct",
              hint="only when the account to trade is sub (0x…, or HL:0x…)"),
        Field("dexes", "HIP-3 dexes", "json", "list", default=("xyz",),
              hint="comma-separated builder dexes (xyz for xyz:EUR); empty = main dex"),
    )),
    Kind("lighter", "Lighter", "lt_gateway_token", 5630, (
        Field("network", "Network", "json", "select", options=("mainnet", "testnet"),
              default="mainnet", create_only=True),
        Field("lighter_library_path", "Signing library", "env", required=True,
              hint="the lighter-signer-<os>-<arch> file"),
        Field("lighter_account_index", "Account index", "env", required=True),
        Field("lighter_api_key_index", "API key index", "env", required=True, hint="4..254"),
        Field("lighter_private_key", "API private key", "env", "secret", required=True,
              hint="an EXISTING API key (80 hex), never the L1 wallet key"),
    )),
    Kind("ibkr", "Interactive Brokers (TWS / IB Gateway)", "ib_gateway_token", 5660, (
        Field("network", "Network", "json", "select", options=("paper", "live"),
              default="paper", create_only=True),
        Field("host", "TWS host", "json", default="127.0.0.1"),
        Field("port", "TWS API port", "json", "number", default=7497,
              hint="TWS 7496 live / 7497 paper; IB Gateway 4001 / 4002"),
        Field("client_id", "API client id", "json", "number", default=7),
        Field("ibkr_account", "Account id", "env", required=True,
              hint="U… (live) or DU… (paper); TWS holds the login"),
        Field("contracts", "Contracts", "json", "list",
              hint="comma-separated SYMBOL EXCHANGE [CURRENCY], e.g. MGC COMEX USD"),
    )),
    Kind("ccxt", "CCXT", "ccxt_gateway_token",
         5650, (
        Field("exchange", "Exchange", "json", "select", required=True, default="kraken",
              create_only=True, hint="one gateway per exchange"),
        Field("order_transport", "Orders over", "json", "select",
              options=("auto", "ws", "rest"), default="auto"),
        # OKX only (shown for it alone): the entity whose API host the key
        # was made on — a key exists on ONE (atjte.venues.OKX_REGIONS)
        Field("region", "Region", "json", "select", options=("global", "eea", "us"),
              default="global", hint="the OKX site the key was made on"),
        Field("api_key", "API key", "key", "secret", required=True,
              hint="trading permission, never withdrawal"),
        Field("api_secret", "API secret", "key", "secret", required=True),
        Field("api_password", "Passphrase", "key", "secret",
              hint="only where the exchange has one (OKX)"),
        # the gateway's own risk limits (atjte.gateways.risk): a second line
        # behind each bot's — empty = that limit off
        Field("risk_max_daily_drawdown", "Max daily drawdown", "json",
              hint="the account's day PnL (net of deposits) this far below the day's "
                   "high halts it: USD, or % of the day's opening NAV (1%); empty = off"),
        Field("risk_max_daily_volume_usd", "Max daily volume (USD)", "json", "number",
              hint="the account's fills of the day; empty = off"),
        Field("risk_max_hourly_volume_usd", "Max hourly volume (USD)", "json", "number",
              hint="the account's fills of the last 60 min; empty = off"),
    )),
    Kind("atjfeed", "ATJ Feed (aggregated spot data)", "atjfeed_gateway_token", 5680, (
        Field("bases", "Coins", "json", "list", default=("BTC",),
              hint="comma-separated: BTC, ETH, SOL, XRP, BNB, DOGE (BTC = BTC/USD, BTC/USDC, "
                   "BTC/USDT)"),
        Field("venues", "Venues", "json", "list",
              default=("binance", "okx", "bybit", "coinbase", "bitget", "kraken", "gate",
                       "htx", "hyperliquid"),
              hint="the spot venues aggregated (public data, no key); empty = every one"),
        Field("min_vol_usd", "Min 24 h volume (USD)", "json", "number", default=500000,
              hint="a market with less 24 h notional is left out"),
        Field("outlier_bps", "Outlier (bps)", "json", "number", default=100,
              hint="a market this far from the others' median is left out"),
        Field("stale_s", "Stale after (s)", "json", "number", default=30),
        Field("hz", "Quotes per second", "json", "number", default=20),
        LISTEN_HOST,
    )),
    Kind("ctrader", "cTrader", "ct_gateway_token", 5625, (
        Field("network", "Account", "json", "select", options=("demo", "live"),
              default="demo"),
        Field("ctrader_client_id", "Open API client id", "env", required=True),
        Field("ctrader_client_secret", "Open API client secret", "env", "secret",
              required=True),
        Field("ctrader_access_token", "Access token", "env", "secret", required=True),
        Field("ctrader_refresh_token", "Refresh token", "env", "secret"),
        Field("ctrader_account_id", "Account (ctidTraderAccountId)", "env", required=True),
    )),
)}


def ccxt_exchanges() -> tuple[str, ...]:
    from .. import venues
    return tuple(x for x in venues.ids() if x not in ("hyperliquid", "lighter", "ibkr",
                                                      "mt5", "exante"))


def shows(kind: str, key: str, exchange: str) -> bool:
    """Does the form show field *key* for a *kind* gateway on *exchange*?
    (The CCXT ``region`` is OKX's alone; a key pair venue has no API secret
    or passphrase: its private key is generated, never typed.)"""
    if kind != "ccxt":
        return True
    if key in ("region", "risk_max_daily_drawdown"):
        return exchange == "okx"          # the drawdown reads OKX's day NAV (nav_day)
    if key in ("api_secret", "api_password"):
        return not keypair_algorithm(exchange)
    return True


def required(kind: str, f: Field, exchange: str) -> bool:
    """Must *f* be filled in to save? A key pair venue's API key is not: it is
    made on the venue's site FROM the public key Generate keys makes after
    the gateway exists (until it is saved the gateway does not start)."""
    if kind == "ccxt" and f.key == "api_key" and keypair_algorithm(exchange):
        return False
    return f.required


def shown_fields(kind: str, exchange: str) -> tuple[str, ...]:
    """The keys of the fields the form shows for *exchange* (a change of
    exchange that changes them redraws the form)."""
    return tuple(f.key for f in KINDS[kind].fields if shows(kind, f.key, exchange))


def keypair_algorithm(exchange: str) -> str:
    """The key pair a CCXT exchange signs with ("ed25519"), "" for none."""
    from .. import venues
    return venues.venue(exchange).keypair if venues.is_supported(exchange) else ""


def keypair_of(g: data.Gateway) -> Optional[dict]:
    """A key pair gateway's key, for the Detail pane: ``{"algorithm", "name"
    (its gateway.env NAME), "public" (PEM, or None before Generate keys),
    "error"}`` — never the private key. None: the gateway has no key pair."""
    if g.remote is not None or g.kind != "ccxt":
        return None
    raw, env = _read(g.dir)
    alg = keypair_algorithm(str(raw.get("exchange") or ""))
    if not alg:
        return None
    name = _keypair.env_name(str(raw.get("exchange")))
    out = {"algorithm": alg, "name": name, "public": None, "error": ""}
    stored = env.get(name) or ""
    if stored:
        try:
            out["public"] = _keypair.public_pem(stored)
        except _keypair.KeyPairError as e:
            out["error"] = str(e)
    return out


def risk_of(g: data.Gateway) -> Optional[dict]:
    """A gateway's risk limits as it runs them (``gateway_state.json``:
    ``{"limits", "on", "accounts": {name: {...}}}``), else as configured
    (``{"limits", "on", "accounts": {}}``); None for a gateway without them."""
    st = g.state.get("risk") if g.running else None
    if isinstance(st, dict):
        return st
    if g.kind != "ccxt":
        return None
    from ..gateways import risk as _risk
    try:
        lim = _risk.settings(g.config or {})
    except _risk.RiskConfigError:
        return None
    return {"limits": lim.as_dict(), "on": lim.any, "accounts": {}}


def risk_halted(g: data.Gateway) -> list[str]:
    """The accounts the running gateway has halted for its risk limits."""
    r = risk_of(g) or {}
    return [a for a, st in (r.get("accounts") or {}).items() if (st or {}).get("halted")]


def reset_risk(g: data.Gateway, account: str = "") -> str:
    """The gateway lifts its risk halt (all accounts, or *account*) at its
    next second: ``risk_reset.signal`` in its folder."""
    from ..gateways import risk as _risk
    if g.remote is not None:
        raise SetupError("a remote gateway is reset on its own host's panel")
    if not g.running:
        raise SetupError(f"{g.name} is not running: its halt is lifted when it is reset "
                         f"running, or at the next day")
    (g.dir / _risk.RESET_NAME).write_text(account, encoding="utf-8")
    return (f"Reset sent: {g.name} accepts orders again on "
            f"{account or 'every account'}. The day's figures are kept, so a limit still "
            f"reached halts it again at once.")


def generate_keypair(g: data.Gateway) -> str:
    """A new private key in the gateway's ``gateway.env`` (the one there is
    replaced: an API key made from the old public key stops working)."""
    kp = keypair_of(g)
    if kp is None:
        raise SetupError(f"{g.name} does not sign with a key pair")
    set_env(g.dir / ENV, {kp["name"]: _keypair.generate(kp["algorithm"])})
    again = " — restart the gateway to use it" if g.running else ""
    return (f"✓ new {kp['algorithm']} key pair: copy the public key to the venue and make "
            f"the API key from it, then save that API key here{again}")


def options(f: Field) -> tuple:
    return ccxt_exchanges() if f.key == "exchange" else f.options


def _read(folder: Path) -> tuple[dict, dict]:
    raw, env = identity.read(folder)
    return dict(raw), dict(env)


def _key_name(exchange: str, field_key: str) -> str:
    k, s, pw = credentials.key_names(exchange or "")
    return {"api_key": k, "api_secret": s, "api_password": pw}[field_key]


def current(g: data.Gateway) -> dict:
    """What the edit form shows: settings as they are, plain gateway.env
    values as they are, each SECRET only as set / not set (``_set``)."""
    k = KINDS[g.kind]
    raw, env = _read(g.dir)
    out: dict = {"name": g.dir.name, "listen_port": raw.get("listen_port"), "_set": {}}
    for f in k.fields:
        if f.where == "json":
            v = raw.get(f.key, f.default)
            if f.key == "contracts":
                v = ", ".join(" ".join(str(c.get(x)) for x in ("symbol", "exchange", "currency")
                                       if c.get(x)) for c in (v or []) if isinstance(c, dict))
            elif isinstance(v, (list, tuple)):
                v = ", ".join(str(x) for x in v)
            out[f.key] = "" if v is None else v
        elif f.where == "env":
            if f.kind == "secret":
                out["_set"][f.key] = bool(env.get(f.key))
            else:
                out[f.key] = env.get(f.key, "")
        elif f.where == "key":
            out["_set"][f.key] = bool(env.get(_key_name(str(raw.get("exchange") or ""), f.key)))
    if g.kind == "hyperliquid":
        accts = list(raw.get("accounts") or ["main"])
        out["account_type"] = "main" if accts == ["main"] else "sub"
        sub = next((a for a in accts if a != "main"), None)
        out["sub_account_address"] = env.get(HL_SUB_PREFIX + sub, "") if sub else ""
    return out


def _ports_of(raw: dict) -> set[int]:
    out = set()
    for p in (raw.get("listen_port"), (raw.get("hedge") or {}).get("listen_port")
              if isinstance(raw.get("hedge"), dict) else None):
        if isinstance(p, int):
            out.add(p)
    return out


def _port_in_use(port: int) -> bool:
    """Something on this machine already listens on the loopback *port*."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def ports_taken(ws) -> set[int]:
    """Every listen port a gateway holds: in this workspace, and in every
    other listed workspace (a port is one connection: :mod:`identity`
    refuses a second gateway on it anywhere on the machine)."""
    used = set()
    for g in data.gateways(ws):
        if g.port:
            used.add(g.port)
        used |= _ports_of(g.config)
    for other in identity.other_workspaces(ws):
        for inst in identity.instances(other):
            used |= _ports_of(identity.read(inst.folder)[0])
    return used


def suggest_port(ws, kind: str) -> int:
    """The kind's default port, else the next one no gateway in any listed
    workspace holds and nothing on this machine listens on."""
    used = ports_taken(ws)
    port = KINDS[kind].port
    while port in used or _port_in_use(port):
        port += 1
    return port


@contextmanager
def _in_workspace(ws):
    """The gateway modules' ``gateways_dir()`` = this workspace's."""
    old = os.environ.get(_gw.ENV_DIR)
    os.environ[_gw.ENV_DIR] = str(ws.gateways_dir)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(_gw.ENV_DIR, None)
        else:
            os.environ[_gw.ENV_DIR] = old


def set_env(path: Path, values: dict[str, Optional[str]]) -> None:
    """Rewrite ``name=value`` lines of an env file by NAME (a None value
    removes the line), keeping every other line; appends the rest."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    left = dict(values)
    out = []
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in left:
            v = left.pop(m.group(1))
            if v is not None:
                out.append(f"{m.group(1)}={_quote(v)}")
        else:
            out.append(line)
    out += [f"{k}={_quote(v)}" for k, v in left.items() if v is not None]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _quote(v: str) -> str:
    return f'"{v}"' if re.search(r"[\s#'\"]", v) and '"' not in v else v


def _number(f: Field, v: Any) -> Any:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise SetupError(f"{f.label}: a number") from None
    return int(x) if x.is_integer() else x


def _is_address(s: str) -> bool:
    return bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", s))


def hl_address(s) -> str:
    """An address as Hyperliquid's site copies it (``HL:0x…``, the prefix in
    any case, spaces around) as the plain ``0x…`` the gateway signs with."""
    s = str(s or "").strip()
    return re.sub(r"(?i)^hl\s*:\s*", "", s)


def save(ws, kind: str, name: str, values: dict, *, create: bool) -> tuple[Path, list[str]]:
    """Create (``create``) or update the gateway; returns its folder and
    what was written, as NAMES. A blank secret keeps what is saved."""
    if kind not in KINDS:
        raise SetupError(f"the panel does not set up {kind} gateways: edit its "
                         f"{CONFIG} / {ENV} by hand")
    k = KINDS[kind]
    name = str(name or "").strip()
    mod = _config_module(kind)
    with _in_workspace(ws):
        if create:
            try:
                if kind in ("hyperliquid", "lighter", "ibkr"):
                    folder = mod.scaffold(name, str(values.get("network") or
                                                    _default(k, "network")))
                elif kind == "ccxt":
                    folder = mod.scaffold(name, str(values.get("exchange") or ""))
                else:
                    folder = mod.scaffold(name)
            except Exception as e:                           # noqa: BLE001
                raise SetupError(str(e)) from None
        else:
            folder = Path(ws.gateways_dir) / kind / name
            if not (folder / CONFIG).is_file():
                raise SetupError(f"{folder} is not a gateway folder")
        folder = Path(folder)
        before_files = {p: (p.read_bytes() if p.is_file() else None)
                        for p in (folder / CONFIG, folder / ENV, ws.env_file)}
        try:
            written = _write(ws, k, folder, values, create=create)
            try:
                mod.load(str(folder))
            except Exception as e:                           # noqa: BLE001
                raise SetupError(f"the gateway does not accept it: {e}") from None
        except Exception:
            if create:
                shutil.rmtree(folder, ignore_errors=True)
                p = ws.env_file
                if before_files[p] is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_bytes(before_files[p])
            else:
                for p, b in before_files.items():
                    if b is None:
                        p.unlink(missing_ok=True)
                    else:
                        p.write_bytes(b)
            raise
    return folder, written


def _default(k: Kind, key: str) -> Any:
    return next((f.default for f in k.fields if f.key == key), None)


def _write(ws, k: Kind, folder: Path, values: dict, *, create: bool) -> list[str]:
    raw, env = _read(folder)
    before = {} if create else identity.identities(k.id, dict(raw), dict(env))
    updates: dict[str, Optional[str]] = {}
    port = values.get("listen_port")
    if port not in (None, ""):
        p = _number(Field("listen_port", "Port", "json"), port)
        if not isinstance(p, int) or not 1024 <= p <= 65535:
            raise SetupError("Port: a whole number from 1024 to 65535")
        raw["listen_port"] = p
    for f in k.fields:
        v = values.get(f.key)
        if isinstance(v, str):
            v = v.strip()
        if f.create_only and not create:
            continue
        if not shows(k.id, f.key, str(raw.get("exchange") or "")):
            continue                              # not this exchange's (OKX's region,
                                                  # a key pair venue's secret)
        exchange = str(raw.get("exchange") or "")
        if f.where == "json":
            if f.kind == "number":
                raw[f.key] = _number(f, v) if v not in (None, "") else f.default
            elif f.key == "contracts":
                parts = [x.strip() for x in str(v or "").replace("\n", ",").split(",")
                         if x.strip()]
                mod = _config_module("ibkr")
                try:
                    raw["contracts"] = [mod.parse_contract(x).as_dict() for x in parts]
                except Exception as e:                       # noqa: BLE001
                    raise SetupError(f"Contracts: {e}") from None
            elif f.kind == "list":
                raw[f.key] = [x.strip() for x in str(v or "").split(",") if x.strip()]
            elif f.kind == "select":
                opts = options(f)
                v = v or f.default
                if v not in opts:
                    raise SetupError(f"{f.label}: one of {', '.join(map(str, opts))}")
                raw[f.key] = v
            else:
                raw[f.key] = v if v not in (None, "") else f.default
        elif f.where in ("env", "key"):
            nm = f.key if f.where == "env" else _key_name(str(raw.get("exchange") or ""), f.key)
            if v:
                updates[nm] = str(v)
            elif f.kind != "secret":
                if required(k.id, f, exchange):
                    raise SetupError(f"{f.label} is required")
                if env.get(nm):
                    updates[nm] = None            # a plain field emptied: removed
            elif required(k.id, f, exchange) and not env.get(nm):
                raise SetupError(f"{f.label} is required")
    if k.id == "ccxt" and not shows(k.id, "region", str(raw.get("exchange") or "")):
        raw.pop("region", None)                  # an OKX setting: the config refuses it elsewhere
        raw.pop("risk_max_daily_drawdown", None)
    if k.id == "ccxt":
        from ..gateways import risk as _risk
        for key in _risk.KEYS:
            if raw.get(key) in ("", None):
                raw.pop(key, None)               # off: not written at all
        _risk.settings(raw, SetupError)          # a bad value refused here, not at start
    if k.id == "hyperliquid":
        main = updates.get("hyperliquid_wallet_address")
        if main:
            main = hl_address(main)
            if not _is_address(main):
                raise SetupError("Main account address: 0x + 40 hex characters "
                                 "(HL:0x… is fine too)")
            updates["hyperliquid_wallet_address"] = main
        _hl_account(raw, env, values, updates)
        if raw.get("network") == "testnet":
            raw["dexes"] = []
    if k.id == "lighter":
        key = updates.get("lighter_private_key")
        if key and len(key) <= 66:
            raise SetupError("API private key: that is an L1 wallet key — paste an "
                             "existing API private key (80 hex) instead")
    if k.id == "mt5" and not Path(str(updates.get("mt5_path") or env.get("mt5_path") or "")
                                  ).is_file():
        raise SetupError("Terminal: no such file (the terminal64.exe)")
    # the loopback token: generated once per kind, the bots read it from env/.env
    ws_env = credentials.parse_env_text(ws.env_file.read_text(encoding="utf-8")) \
        if ws.env_file.is_file() else {}
    token = env.get(k.token) or ws_env.get(k.token) or secrets.token_hex(24)
    if env.get(k.token) != token:
        updates[k.token] = token
    merged = {**env, **{n: v for n, v in updates.items() if v is not None}}
    for n, v in updates.items():
        if v is None:
            merged.pop(n, None)
    clash = identity.clashes(ws, k.id, raw, merged, before=before)
    if clash:
        raise SetupError(clash[0])
    written = []
    (folder / CONFIG).write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    written.append(CONFIG)
    if updates:
        set_env(folder / ENV, updates)
        written += [f"{ENV}: {n}" for n in sorted(updates)]
    if ws_env.get(k.token) != token:
        set_env(ws.env_file, {k.token: token})
        written.append(f"env/.env: {k.token}")
    return written


def _hl_account(raw: dict, env: dict, values: dict, updates: dict) -> None:
    accts = list(raw.get("accounts") or ["main"])
    if len(accts) > 1:
        raise SetupError(f"this gateway trades {len(accts)} accounts: edit its "
                         f"{CONFIG} by hand")
    kind = str(values.get("account_type") or ("main" if accts == ["main"] else "sub"))
    for n in env:
        if n.startswith(HL_SUB_PREFIX):
            updates[n] = None
    if kind == "main":
        raw["accounts"] = ["main"]
        return
    name = accts[0] if accts[0] != "main" else "sub"
    addr = hl_address(values.get("sub_account_address"))
    if not addr:
        addr = hl_address(env.get(HL_SUB_PREFIX + name, ""))
    if not _is_address(addr):
        raise SetupError("Sub-account address: 0x + 40 hex characters (HL:0x… is fine too)")
    main = str(updates.get("hyperliquid_wallet_address")
               or env.get("hyperliquid_wallet_address") or "")
    if addr.lower() == main.lower():
        raise SetupError("the sub-account address is the main account's: pick main")
    updates[HL_SUB_PREFIX + name] = addr
    raw["accounts"] = [name]
