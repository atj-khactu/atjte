"""ONE gateway per connection, across every workspace on the machine.

A gateway connection — a venue account, an API key, an MT5 login, a TWS API
session, a loopback port — may be set up in one workspace only: two
gateways on one connection would be two signers on one nonce stream, two
owners of one account's orders, or two daemons on one port. The gateway
setup asks :func:`clashes` before it writes, and refuses what another
LISTED workspace (:mod:`atjte.workspace_registry`) already holds.

Identities are compared as SHA-256 fingerprints: an API key, an address or
a login never leaves this module, and a refusal names only the KIND of
connection (and a port, a host, a client id, which are not secrets).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from .. import workspace as _workspace
from .. import workspace_registry
from ..credentials import key_names, parse_env_text

CONFIG_NAME = "gateway.json"
ENV_NAME = "gateway.env"


def _fp(tag: str, *parts) -> str:
    text = "|".join([tag, *(str(p).strip().lower() for p in parts)])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _accounts(raw: dict) -> list[str]:
    acc = raw.get("accounts")
    if isinstance(acc, list) and acc:
        return [str(a) for a in acc if str(a).strip()]
    return ["main"]


def _named(env: dict, base: str, account: str) -> str:
    return (env.get(base) if account == "main" else env.get(f"{base}_{account}")) or ""


def identities(kind: str, raw: dict, env: dict) -> dict[str, str]:
    """The gateway's connections: fingerprint -> what it is, for a message
    (never a secret value). Unset fields add nothing."""
    out: dict[str, str] = {}

    def add(label: str, tag: str, *parts) -> None:
        if all(str(p).strip() for p in parts):
            out[_fp(tag, *parts)] = label

    for port, what in ((raw.get("listen_port"), "listen port"),
                       ((raw.get("hedge") or {}).get("listen_port")
                        if isinstance(raw.get("hedge"), dict) else None, "hedge port")):
        if port not in (None, ""):
            add(f"{what} {port}", "port", port)
    net = str(raw.get("network") or "")
    if kind == "hyperliquid":
        net = net or "mainnet"
        for a in _accounts(raw):
            base = "hyperliquid_wallet_address" if a == "main" else f"hyperliquid_sub_account_{a}"
            add(f"the Hyperliquid account ({net}, account {a})", "hyperliquid", net,
                env.get(base) or "")
    elif kind == "lighter":
        net = net or "mainnet"
        for a in _accounts(raw):
            add(f"the Lighter account ({net}, account {a})", "lighter", net,
                _named(env, "lighter_account_index", a))
    elif kind == "ibkr":
        host = str(raw.get("host") or "127.0.0.1")
        host = "127.0.0.1" if host in ("localhost", "::1") else host
        add(f"the TWS API session {host}:{raw.get('port')}, client id {raw.get('client_id')}",
            "ibkr-api", host, raw.get("port") or "", raw.get("client_id") or "")
        for a in _accounts(raw):
            add(f"the IBKR account (account {a})", "ibkr", _named(env, "ibkr_account", a))
    elif kind == "mt5":
        add("the MT5 login", "mt5", env.get("mt5_server") or raw.get("server") or "",
            env.get("mt5_login") or raw.get("login") or "")
        path = env.get("mt5_path") or raw.get("path") or ""
        if path:
            add("the MT5 terminal", "mt5-path", str(Path(path)).replace("/", "\\"))
    elif kind == "ctrader":
        add(f"the cTrader account ({net or 'demo'})", "ctrader", net or "demo",
            env.get("ctrader_account_id") or "")
    elif kind == "ccxt":
        ex = str(raw.get("exchange") or "")
        for a in _accounts(raw):
            k = key_names(ex, "" if a == "main" else a)[0]
            add(f"the {ex} API key (account {a})", "ccxt", ex, env.get(k) or "")
    elif kind == "fix":
        add("the Kraken FIX SenderCompID", "fix", raw.get("venue") or "kraken",
            env.get("kraken_fix_sender") or "")
    elif kind == "exante":
        add(f"the EXANTE account ({net or 'demo'})", "exante", net or "demo",
            env.get("exante_account_id") or "")
    elif kind == "databento":
        add("the Databento API key", "databento", env.get("databento_api_key") or "")
    return out


def read(folder: Path) -> tuple[dict, dict]:
    """A gateway folder's ``gateway.json`` and ``gateway.env`` (empty when unreadable)."""
    try:
        raw = json.loads((folder / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    try:
        env = parse_env_text((folder / ENV_NAME).read_text(encoding="utf-8"))
    except OSError:
        env = {}
    return (raw if isinstance(raw, dict) else {}), env


@dataclass(frozen=True)
class Instance:
    workspace: Path
    kind: str
    folder: Path


def instances(ws: _workspace.Workspace) -> Iterator[Instance]:
    """Every gateway folder of *ws*: ``gateways/<kind>/<name>/gateway.json``
    (``_removed/`` and other ``_`` folders skipped)."""
    root = ws.gateways_dir
    if not root.is_dir():
        return
    for kind_dir in sorted(root.iterdir()):
        if not kind_dir.is_dir() or kind_dir.name.startswith("_"):
            continue
        for folder in sorted(kind_dir.iterdir()):
            if folder.is_dir() and (folder / CONFIG_NAME).is_file():
                yield Instance(ws.root, kind_dir.name, folder)


def other_workspaces(ws: _workspace.Workspace) -> list[_workspace.Workspace]:
    me = Path(ws.root).resolve()
    out = []
    for root in workspace_registry.known():
        try:
            if root.resolve() == me or not workspace_registry.is_workspace(root):
                continue
        except OSError:
            continue
        out.append(_workspace.from_root(root, source="registry"))
    return out


def clashes(ws: _workspace.Workspace, kind: str, raw: dict, env: dict, *,
            before: Optional[dict] = None) -> list[str]:
    """What this gateway setup would share with a gateway of ANOTHER listed
    workspace, as messages. *before* is the gateway's identities before an
    edit: a clash it already had is not the edit's (only a NEW one refuses)."""
    mine = identities(kind, raw, env)
    new = {fp: label for fp, label in mine.items() if fp not in (before or {})}
    if not new:
        return []
    out = []
    for other in other_workspaces(ws):
        for inst in instances(other):
            theirs = identities(inst.kind, *read(inst.folder))
            for fp in new.keys() & theirs.keys():
                out.append(f"{new[fp]} is already set up in another workspace: gateway "
                           f"'{inst.folder.name}' in {other.root}. One connection, one "
                           f"gateway: use that workspace, or remove the gateway there first.")
    return out
