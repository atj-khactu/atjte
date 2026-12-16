"""The workspace's REMOTE gateways (:mod:`atjte.gateways.remote`), as the
rest of the panel sees a local one.

A thread per workspace asks each registered gateway's host for its status
every :data:`POLL_S` (the host's read-only status key) and writes what it
says into the registry folder, ``gateways/remote/<name>/``, under the names
a local gateway writes: ``gateway_state.json`` (its heartbeat, stamped at
the host's age of it, so the two clocks need not agree), ``account_state.json``,
``markets.json`` / ``symbols.json`` and ``logs/gateway_remote.log``, plus
``remote_config.json`` (its settings, never a secret). The Gateways tab,
the account views and the strategy import then read a remote gateway
exactly like a local one. A host that does not answer leaves the heartbeat
to go stale (the gateway reads as stopped) and its reason in
``remote_error.json``.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

from .. import credentials
from ..gateways import remote

POLL_S = 3.0
STATE = "gateway_state.json"
ACCOUNTS = "account_state.json"
MARKETS = "markets.json"
SYMBOLS = "symbols.json"
CONFIG = "remote_config.json"
ERROR = "remote_error.json"
LOG = "gateway_remote.log"

_lock = threading.Lock()
_threads: dict[str, threading.Thread] = {}


def _write(path: Path, doc) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)


def _status_key(ws, r: remote.Remote) -> str:
    try:
        env = credentials.parse_env_text(Path(ws.env_file).read_text(encoding="utf-8"))
    except OSError:
        return ""
    return env.get(r.status_key_name, "")


def match(doc: dict, r: remote.Remote) -> Optional[dict]:
    """The host's entry for gateway *r* (its port; the kind must agree)."""
    for g in doc.get("gateways") or []:
        if isinstance(g, dict) and g.get("port") == r.port and g.get("kind") == r.kind:
            return g
    return None


def mirror(r: remote.Remote, doc: dict, now: Optional[float] = None) -> str:
    """Write the host's status of *r* into its folder; returns "" or why
    there is nothing to write."""
    now = time.time() if now is None else now
    g = match(doc, r)
    if g is None:
        return (f"the host {doc.get('host') or r.host} runs no {r.kind} gateway on port "
                f"{r.port}")
    d = r.dir
    _write(d / CONFIG, {k: v for k, v in (g.get("config") or {}).items()
                        if k not in ("listen_port", "listen_host")})
    hb, age = g.get("heartbeat"), g.get("age_s")
    if isinstance(hb, dict) and isinstance(age, (int, float)):
        _write(d / STATE, {**hb, "t": now - float(age), "remote_host": r.host})
    if isinstance(g.get("accounts"), dict):
        _write(d / ACCOUNTS, g["accounts"])
    if isinstance(g.get("markets"), dict):
        _write(d / (SYMBOLS if r.kind == "mt5" else MARKETS), g["markets"])
    if isinstance(g.get("log"), str):
        logs = d / "logs"
        logs.mkdir(exist_ok=True)
        (logs / LOG).write_text(g["log"], encoding="utf-8")
    try:
        (d / ERROR).unlink()
    except OSError:
        pass
    return ""


def poll_once(ws) -> None:
    for r in remote.entries(ws):
        try:
            why = mirror(r, remote.fetch_status(r, _status_key(ws, r)))
        except Exception as e:                               # noqa: BLE001
            why = f"its host {r.host}:{r.status_port} does not answer ({type(e).__name__}: {e})"
        if why:
            try:
                _write(r.dir / ERROR, {"t": time.time(), "error": why})
            except OSError:
                pass


def _run(ws) -> None:
    while True:
        try:
            if remote.entries(ws):
                poll_once(ws)
        except Exception:                                    # noqa: BLE001
            pass
        time.sleep(POLL_S)


def ensure(ws) -> None:
    """Keep the workspace's remote gateways mirrored (one thread per
    workspace, started by the first call)."""
    key = str(Path(ws.root).resolve())
    with _lock:
        t = _threads.get(key)
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=_run, args=(ws,), name="remote-gw-mirror", daemon=True)
        _threads[key] = t
        t.start()


def error_of(folder: Path) -> str:
    try:
        return str(json.loads((Path(folder) / ERROR).read_text(encoding="utf-8")).get("error")
                   or "")
    except (OSError, ValueError):
        return ""
