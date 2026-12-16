"""An ATJ Feed gateway's folder: ``gateway.json`` + its own ``gateway.env``.

    <workspace>/gateways/atjfeed/<name>/      (gitignored IN FULL)
        gateway.json       the coins, the venues and the aggregate's filters
        gateway.env        the loopback token (no venue key: public data only)
        markets.json       the symbols it serves (for the panel)
        gateway_state.json the heartbeat the panel reads (while running)
        stop.signal        written by the panel to stop it cleanly
        logs/

``gateway.json``::

    {"name": "ATJ Feed Gateway", "venue": "atjfeed", "listen_port": 5680,
     "bases": ["BTC"],                    # the coins aggregated (BTC/USD, BTC/USDC, BTC/USDT)
     "venues": ["binance", "okx", ...],   # the spot venues read; empty = every one
     "hz": 20,                            # at most this many quotes a second per symbol
     "stale_s": 30,                       # a venue quote older than this is left out
     "outlier_bps": 100,                  # a market this far from the others' median is left out
     "min_vol_usd": 500000,               # a market under this 24 h notional is left out
     "clients": []}                       # allowlist; empty = any client with the token

A DATA-ONLY gateway: a trading hello is refused.

``gateway.env`` (read from this file only)::

    atjfeed_gateway_token = ...           # the loopback handshake secret
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from atjte.credentials import parse_env_text
from atjte.gateways.remote import RemoteError, check_listen_host

from .venues import ALL_VENUES, BASES

CONFIG_NAME = "gateway.json"
ENV_NAME = "gateway.env"
STATE_NAME = "gateway_state.json"
STOP_NAME = "stop.signal"
MARKETS_NAME = "markets.json"
LOG_DIR_NAME = "logs"
DEFAULT_LISTEN_PORT = 5680
TOKEN_NAME = "atjfeed_gateway_token"
VENUE = "atjfeed"

_KNOWN = {"name", "venue", "listen_port", "listen_host", "bases", "venues", "hz", "stale_s", "outlier_bps",
          "min_vol_usd", "clients", "_comment"}


class ConfigError(ValueError):
    pass


@dataclass
class GatewayConfig:
    name: str
    dir: Path
    listen_port: int = DEFAULT_LISTEN_PORT
    #: 127.0.0.1, or "tailscale" on a gateway host (:mod:`atjte.gateways.remote`)
    listen_host: str = "127.0.0.1"
    bases: list = field(default_factory=lambda: ["BTC"])
    venues: list = field(default_factory=lambda: list(ALL_VENUES))
    hz: float = 20.0
    stale_s: float = 30.0
    outlier_bps: float = 100.0
    min_vol_usd: float = 500_000.0
    clients: list = field(default_factory=list)
    token: str = ""

    @property
    def missing(self) -> list[str]:
        return []                   # public data: nothing to fill in

    @property
    def complete(self) -> bool:
        return True

    def status(self) -> dict:
        """Names and flags only — never the token."""
        return {"name": self.name, "venue": VENUE, "listen_port": self.listen_port,
                "listen_host": self.listen_host,
                "bases": list(self.bases), "venues": list(self.venues), "hz": self.hz,
                "stale_s": self.stale_s, "outlier_bps": self.outlier_bps,
                "min_vol_usd": self.min_vol_usd, "complete": True, "missing": [],
                "token_set": bool(self.token), "clients_allowed": list(self.clients)}


def gateways_dir() -> Path:
    """``<workspace>/gateways/atjfeed`` — the instances, never tracked."""
    from .. import instances_dir
    return instances_dir(VENUE)


def template_dir() -> Path:
    from .. import template_dir as _t
    return _t(VENUE)


def discover() -> list[Path]:
    d = gateways_dir()
    return sorted(p for p in d.iterdir() if (p / CONFIG_NAME).is_file()) if d.is_dir() else []


def _resolve(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if (p / CONFIG_NAME).is_file() and _is_ours(p):
        return p
    if p.name == CONFIG_NAME and p.is_file() and _is_ours(p.parent):
        return p.parent
    q = gateways_dir() / name_or_path
    if (q / CONFIG_NAME).is_file() and (not p.is_absolute() or _is_ours(q)):
        return q
    raise ConfigError(f"no ATJ Feed gateway {name_or_path!r} (looked in {gateways_dir()})")


def _is_ours(d: Path) -> bool:
    """A folder PATH is taken only when its gateway.json says atjfeed: the
    entry point tries every kind's loader on a path."""
    try:
        return json.loads((d / CONFIG_NAME).read_text(encoding="utf-8")).get("venue") == VENUE
    except (OSError, ValueError, AttributeError):
        return False


def listen_port_of(name_or_path: str) -> int:
    """The port an ATJ Feed gateway listens on, from its ``gateway.json``."""
    return load(name_or_path).listen_port


def _names(raw, what: str, allowed) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw)
    out = []
    for x in raw or []:
        x = str(x).strip()
        if not x:
            continue
        x = x.upper() if what == "bases" else x.lower()
        if x not in allowed:
            raise ConfigError(f"{CONFIG_NAME}: {what}: {x!r} is not one of {', '.join(allowed)}")
        if x not in out:
            out.append(x)
    return out


def _num(raw: dict, key: str, default: float, lo: float) -> float:
    v = raw.get(key, default)
    try:
        x = float(default if v in (None, "") else v)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: {key} is a number") from None
    if x < lo:
        raise ConfigError(f"{CONFIG_NAME}: {key} is at least {lo:g}")
    return x


def load(name_or_path: str, env_file: Optional[Path] = None) -> GatewayConfig:
    d = _resolve(str(name_or_path))
    try:
        raw = json.loads((d / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"{d / CONFIG_NAME}: {e}") from None
    if (raw.get("venue") or "") != VENUE:
        raise ConfigError(f"{CONFIG_NAME}: venue must be '{VENUE}'")
    unknown = sorted(set(raw) - _KNOWN)
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: unknown key(s) {', '.join(unknown)}")
    try:
        port = int(raw.get("listen_port") or DEFAULT_LISTEN_PORT)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: listen_port is a number") from None
    try:
        host = check_listen_host(raw.get("listen_host"))
    except RemoteError as e:
        raise ConfigError(f"{CONFIG_NAME}: {e}") from None
    bases = _names(raw.get("bases"), "bases", BASES) or ["BTC"]
    venues = _names(raw.get("venues"), "venues", tuple(ALL_VENUES)) or list(ALL_VENUES)
    cfg = GatewayConfig(
        name=str(raw.get("name") or d.name), dir=d, listen_port=port, listen_host=host,
        bases=bases,
        venues=venues, hz=_num(raw, "hz", 20.0, 0.5), stale_s=_num(raw, "stale_s", 30.0, 1.0),
        outlier_bps=_num(raw, "outlier_bps", 100.0, 1.0),
        min_vol_usd=_num(raw, "min_vol_usd", 500_000.0, 0.0),
        clients=[str(c) for c in (raw.get("clients") or [])])
    envp = Path(env_file) if env_file else d / ENV_NAME
    try:
        env = {k.lower(): v for k, v in parse_env_text(envp.read_text(encoding="utf-8")).items()}
    except OSError:
        env = {}
    cfg.token = env.get(TOKEN_NAME, "")
    return cfg


def scaffold(name: str) -> Path:
    """``atjte-gateway --new NAME --venue atjfeed``."""
    from atjte.gateways import name_clash, name_problem
    problem = name_problem(name)
    if problem:
        raise ConfigError(problem)
    d = gateways_dir() / name
    taken = name_clash(d)
    if taken is not None:
        raise ConfigError(f"{taken} already exists")
    shutil.copytree(template_dir(), d)
    p = d / CONFIG_NAME
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["name"] = name
    p.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return d
