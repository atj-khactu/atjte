"""Gateways on ANOTHER machine, reached over Tailscale.

A gateway listens on loopback unless its ``gateway.json`` says otherwise. A
GATEWAY HOST (``atjte gateway-host``: a machine that runs gateways for bots
elsewhere, typically MT5 on a Windows VM, or a Databento feed) sets
``"listen_host": "tailscale"``: the gateway then binds the machine's
Tailscale address (100.64.0.0/10) and nothing else. A public or wildcard
address is refused: a gateway holds live keys and places orders, and the
only network it is ever on is the tailnet, where WireGuard encrypts the link
and names the machines. The gateway's token and client allowlist still
apply on top.

The CLIENT side: a workspace that uses a remote gateway keeps it in its
registry, ``<workspace>/gateways/remote/<name>/gateway.json``::

    {"name": "mt5_ld", "kind": "mt5", "host": "100.92.241.80", "listen_port": 5620,
     "status_port": 8790, "source": "<the gateway host's name>"}

and its two secrets in the workspace's ``env/.env`` by NAME (never in a
settings file): ``remote_<name>_token`` (the gateway's handshake token) and
``remote_<name>_status_key`` (the host's read-only status key). A bot whose
settings route it to ``gateway_host`` / ``gateway_port`` of a registered
remote gateway is given that token by :func:`token_for`; nothing else in its
settings changes.

The gateway host hands both over in one CONNECTION STRING, copied from its
page and pasted into the Strategy Panel (or ``atjte remote-gateway add``)::

    atjgw://100.92.241.80:5620/mt5/mt5_ld?token=...&status=8790&key=...
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, urlsplit

LOOPBACK = "127.0.0.1"
TAILSCALE = "tailscale"
#: the address ranges a gateway may listen on besides loopback: Tailscale's
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"),
            ipaddress.ip_network("fd7a:115c:a1e0::/48"))
#: the gateway host's page and status API
DEFAULT_STATUS_PORT = 8790
SCHEME = "atjgw"
REMOTE_DIR = "remote"
CONFIG = "gateway.json"


class RemoteError(ValueError):
    """Refused, in words for the user (never a secret's value)."""


# ── the LISTEN side: what address a gateway binds ────────────────────────────

def is_tailnet(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(addr).strip().strip("[]"))
    except ValueError:
        return False
    return any(ip in n for n in _TAILNET)


def is_loopback(addr: str) -> bool:
    a = str(addr or "").strip().strip("[]").lower()
    if a in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(a).is_loopback
    except ValueError:
        return False


def check_listen_host(value) -> str:
    """The ``listen_host`` setting, normalised: ``127.0.0.1`` (the default),
    ``tailscale`` (this machine's Tailscale address, found at start) or a
    Tailscale address written out. Anything else, a public address or
    0.0.0.0 included, raises :class:`RemoteError`."""
    v = str(value or "").strip().lower()
    if v in ("", "localhost", "loopback") or is_loopback(v):
        return LOOPBACK
    if v == TAILSCALE:
        return TAILSCALE
    if is_tailnet(v):
        return str(ipaddress.ip_address(v.strip("[]")))
    raise RemoteError(f"listen_host {value!r}: a gateway listens on loopback (127.0.0.1) "
                      f"or on this machine's Tailscale address ('tailscale', or a 100.x "
                      f"address) — never a public or wildcard address")


def _tailscale_cli() -> Optional[str]:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    for p in (r"C:\Program Files\Tailscale\tailscale.exe",
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        if os.path.isfile(p):
            return p
    return None


def tailscale_ipv4() -> Optional[str]:
    """This machine's Tailscale IPv4, or None (Tailscale not up). The route
    to Tailscale's own resolver (100.100.100.100) answers without sending a
    packet; the ``tailscale`` command is asked when that does not."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("100.100.100.100", 53))
            ip = s.getsockname()[0]
        if is_tailnet(ip):
            return ip
    except OSError:
        pass
    exe = _tailscale_cli()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    ip = (out.stdout or "").strip().splitlines()[0:1]
    return ip[0].strip() if ip and is_tailnet(ip[0].strip()) else None


def resolve_listen_host(value) -> str:
    """The address to BIND for ``listen_host`` *value* (``tailscale``
    resolved now); raises :class:`RemoteError` when it cannot be."""
    v = check_listen_host(value)
    if v != TAILSCALE:
        return v
    ip = tailscale_ipv4()
    if not ip:
        raise RemoteError("listen_host 'tailscale': this machine has no Tailscale address "
                          "(is Tailscale installed and signed in?)")
    return ip


# ── connection strings ───────────────────────────────────────────────────────

def connection_string(*, host: str, port: int, kind: str, name: str, token: str,
                      status_port: int, status_key: str) -> str:
    h = f"[{host}]" if ":" in host else host
    return (f"{SCHEME}://{h}:{int(port)}/{quote(kind)}/{quote(name)}"
            f"?token={quote(token)}&status={int(status_port)}&key={quote(status_key)}")


def parse_connection(text: str) -> dict:
    """``{host, port, kind, name, token, status_port, status_key}`` from a
    connection string; raises :class:`RemoteError`."""
    s = str(text or "").strip()
    u = urlsplit(s)
    if u.scheme != SCHEME or not u.hostname:
        raise RemoteError(f"not a gateway connection string (it starts {SCHEME}://)")
    try:
        port = u.port
    except ValueError:
        port = None
    parts = [p for p in u.path.split("/") if p]
    q = parse_qs(u.query)
    one = lambda k: (q.get(k) or [""])[0].strip()               # noqa: E731
    if not port or len(parts) != 2:
        raise RemoteError("the connection string has no port, kind or name")
    if not is_tailnet(u.hostname):
        raise RemoteError(f"{u.hostname} is not a Tailscale address: a remote gateway is "
                          f"only ever reached over the tailnet")
    try:
        status_port = int(one("status") or DEFAULT_STATUS_PORT)
    except ValueError:
        raise RemoteError("status: a port number") from None
    out = {"host": u.hostname, "port": int(port), "kind": parts[0], "name": parts[1],
           "token": one("token"), "status_port": status_port, "status_key": one("key")}
    if not out["token"]:
        raise RemoteError("the connection string carries no token")
    return out


# ── the CLIENT side: the registry ────────────────────────────────────────────

def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


@dataclass(frozen=True)
class Remote:
    name: str
    kind: str
    host: str
    port: int
    status_port: int
    dir: Path
    source: str = ""

    @property
    def token_name(self) -> str:
        return f"remote_{_slug(self.name)}_token"

    @property
    def status_key_name(self) -> str:
        return f"remote_{_slug(self.name)}_status_key"

    @property
    def status_url(self) -> str:
        h = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{h}:{self.status_port}/api/status"


def root(ws=None) -> Path:
    if ws is not None:
        return Path(ws.gateways_dir) / REMOTE_DIR
    from . import instances_root
    return instances_root() / REMOTE_DIR


def _read(d: Path) -> Optional[Remote]:
    try:
        raw = json.loads((d / CONFIG).read_text(encoding="utf-8"))
        return Remote(name=str(raw.get("name") or d.name), kind=str(raw["kind"]),
                      host=str(raw["host"]), port=int(raw["listen_port"]),
                      status_port=int(raw.get("status_port") or DEFAULT_STATUS_PORT),
                      dir=d, source=str(raw.get("source") or ""))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def entries(ws=None) -> list[Remote]:
    """Every registered remote gateway (an unreadable entry is left out)."""
    try:
        dirs = sorted(d for d in root(ws).iterdir() if d.is_dir())
    except OSError:
        return []
    return [r for r in (_read(d) for d in dirs) if r is not None]


def find(host: str, port: int, ws=None) -> Optional[Remote]:
    h = str(host or "").strip().strip("[]")
    return next((r for r in entries(ws) if r.host == h and r.port == int(port or 0)), None)


def add(ws, text: str, name: str = "", *, replace: bool = False) -> Remote:
    """Register the gateway a connection string names (under *name*, else
    its own name); its secrets go to the workspace's ``env/.env``. An
    existing entry of that name is updated only with *replace*."""
    from . import KINDS, name_problem
    c = parse_connection(text)
    if c["kind"] not in KINDS:
        raise RemoteError(f"unknown gateway kind {c['kind']!r}")
    name = str(name or c["name"]).strip()
    problem = name_problem(name)
    if problem:
        raise RemoteError(problem)
    d = root(ws) / name
    if (d / CONFIG).exists() and not replace:
        raise RemoteError(f"a remote gateway named {name} is registered already")
    clash = next((r for r in entries(ws) if r.host == c["host"] and r.port == c["port"]
                  and r.name != name), None)
    if clash is not None:
        raise RemoteError(f"{c['host']}:{c['port']} is registered already, as {clash.name}")
    d.mkdir(parents=True, exist_ok=True)
    (d / CONFIG).write_text(json.dumps(
        {"name": name, "kind": c["kind"], "host": c["host"], "listen_port": c["port"],
         "status_port": c["status_port"], "source": c["name"],
         "added": time.strftime("%Y-%m-%d %H:%M:%S")}, indent=2) + "\n", encoding="utf-8")
    r = _read(d)
    from atjte.panel.gateway_ctl import set_env
    set_env(Path(ws.env_file), {r.token_name: c["token"],
                                r.status_key_name: c["status_key"] or None})
    os.environ[r.token_name] = c["token"]
    return r


def remove(ws, name: str) -> None:
    r = next((x for x in entries(ws) if x.name == name), None)
    if r is None:
        raise RemoteError(f"no remote gateway named {name}")
    from atjte.panel.gateway_ctl import set_env
    if Path(ws.env_file).is_file():
        set_env(Path(ws.env_file), {r.token_name: None, r.status_key_name: None})
    shutil.rmtree(r.dir)


def token_for(host: str, port: int, default_name: str) -> str:
    """The handshake token for the gateway at *host*:*port*: a registered
    remote gateway's own (``remote_<name>_token``), else the local one by
    *default_name* — both read from the workspace's ``env/.env``."""
    from atjte import credentials
    credentials.load_env()
    if host and not is_loopback(host):
        try:
            r = find(host, port)
        except Exception:                                    # noqa: BLE001
            r = None
        if r is not None:
            return os.environ.get(r.token_name, "")
    return os.environ.get(default_name, "") if default_name else ""


def fetch_status(r: Remote, key: str, timeout: float = 3.0) -> dict:
    """The gateway host's status of every gateway it runs (raises OSError /
    ValueError when it cannot be reached or read)."""
    from urllib.request import Request, urlopen
    req = Request(r.status_url, headers={"Authorization": f"Bearer {key}",
                                         "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:                 # noqa: S310 (tailnet http)
        return json.loads(resp.read().decode("utf-8"))
