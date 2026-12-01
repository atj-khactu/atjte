"""A PAPER gateway's folder (``<workspace>/gateways/sim/<name>/``):
``gateway.json`` + its own ``gateway.env``.

gateway.json::

    {"name": "sim_gc", "venue": "sim", "network": "paper", "listen_port": 5664,
     "accounts": ["main"], "start_cash_usd": 100000,
     "future_margin_usd": 36156,            # per future contract (IB's GC maintenance)
     "fees": {"future": 2.40, "option": 2.50},   # USD per contract per fill
     "quote_source": {"gateway": "databento_cme"},
     "markets": [
       {"kind": "future", "symbol": "GC/USD:USD-270224", "base": "GC",
        "databento": "GCG7", "contract_size": 100, "tick": 0.1,
        "expiry": "2027-02-24", "contract_month": "202702",
        "first_delivery": "2027-02-01"},
       {"kind": "options", "base": "GC", "underlying": "GC/USD:USD-270224",
        "databento_root": "OGG7", "expiry": "2027-01-26", "contract_size": 100,
        "tick": 0.1, "strike_min": 3100, "strike_max": 4100, "strike_step": 50}]}

Optional ``hedge``: a SIMULATED hedge account on the MT5 wire (:mod:`.hedge`)::

    "hedge": {"listen_port": 5665, "price_gateway_port": 5620, "price_magic": 77998,
              "start_cash_usd": 100000, "margin_pct": 5, "commission_per_lot": 0}

priced from a real MT5 gateway over a READ-ONLY lease; bots hedge on it with
the stock ``MT5GatewayClient`` (``mt5_gateway_token``).

gateway.env: ``ib_gateway_token`` (the loopback token the bots present — the
same NAME as the IBKR gateways', so a bot's ``IbkrGatewayClient`` reads it
unchanged) and ``db_gateway_token`` (the Databento gateway's).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from atjte.credentials import parse_env_text

CONFIG_NAME = "gateway.json"
ENV_NAME = "gateway.env"
TOKEN_NAME = "ib_gateway_token"
DB_TOKEN_NAME = "db_gateway_token"
MT5_TOKEN_NAME = "mt5_gateway_token"
DEFAULT_HEDGE_PORT = 5665
DEFAULT_PORT = 5664
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ConfigError(ValueError):
    pass


def gateways_dir() -> Path:
    """``<workspace>/gateways/sim`` (not a panel gateway kind yet)."""
    from .. import instances_root
    return instances_root() / "sim"


def _resolve(name_or_path: str) -> Path:
    p = Path(name_or_path)
    for cand in (p, gateways_dir() / name_or_path):
        f = cand / CONFIG_NAME
        if f.is_file():
            try:
                if json.loads(f.read_text(encoding="utf-8")).get("venue") == "sim":
                    return cand
            except ValueError:
                pass
    raise ConfigError(f"no paper (sim) gateway {name_or_path!r} (looked in {gateways_dir()})")


@dataclass
class SimConfig:
    dir: Path
    name: str
    listen_port: int
    accounts: list
    start_cash_usd: float
    future_margin_usd: float
    fee_future: float
    fee_option: float
    quote_gateway: str
    markets: list
    token: str = ""
    quote_token: str = ""
    clients: list = field(default_factory=list)
    msgs_per_min: float = 2400.0
    publish_accounts: bool = True
    accounts_every_s: float = 15.0
    hedge: Optional[dict] = None
    mt5_token: str = ""


def _num(raw: dict, key: str, default: Optional[float] = None, *, positive=False) -> float:
    v = raw.get(key, default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{key} must be a number — got {v!r}") from None
    if positive and not f > 0:
        raise ConfigError(f"{key} must be > 0")
    return f


def _market(raw: dict) -> dict:
    kind = raw.get("kind")
    if kind not in ("future", "options"):
        raise ConfigError(f"markets: kind must be 'future' or 'options' — got {kind!r}")
    need = (("symbol", "base", "databento", "expiry") if kind == "future" else
            ("base", "databento_root", "expiry", "strike_min", "strike_max", "strike_step"))
    missing = [k for k in need if raw.get(k) in (None, "")]
    if missing:
        raise ConfigError(f"markets {kind}: {', '.join(missing)} required")
    if not _DATE.match(str(raw["expiry"])):
        raise ConfigError(f"markets {kind}: expiry {raw['expiry']!r} is not YYYY-MM-DD")
    out = dict(raw)
    out["contract_size"] = _num(raw, "contract_size", 100, positive=True)
    out["tick"] = _num(raw, "tick", 0.1, positive=True)
    if kind == "options":
        lo, hi, st = (_num(raw, "strike_min", positive=True), _num(raw, "strike_max", positive=True),
                      _num(raw, "strike_step", positive=True))
        if lo > hi or (hi - lo) / st > 400:
            raise ConfigError("markets options: strike_min..strike_max by strike_step must "
                              "be a range of at most 400 strikes")
    return out


def load(name_or_path: str) -> SimConfig:
    d = _resolve(name_or_path)
    raw = json.loads((d / CONFIG_NAME).read_text(encoding="utf-8"))
    envp = d / ENV_NAME
    env = ({k.lower(): v for k, v in parse_env_text(envp.read_text(encoding="utf-8")).items()}
           if envp.is_file() else {})
    if str(raw.get("network") or "paper") != "paper":
        raise ConfigError("a sim gateway is always network 'paper'")
    markets = [_market(m) for m in raw.get("markets") or []]
    if not markets:
        raise ConfigError("markets: at least one future or option chain")
    fees = raw.get("fees") or {}
    q = raw.get("quote_source") or {}
    hedge = raw.get("hedge")
    if hedge is not None:
        if not isinstance(hedge, dict):
            raise ConfigError("hedge must be an object")
        hedge = {"listen_port": int(hedge.get("listen_port") or DEFAULT_HEDGE_PORT),
                 "price_gateway_port": int(hedge.get("price_gateway_port") or 0),
                 "price_magic": int(hedge.get("price_magic") or 77998),
                 "start_cash_usd": _num(hedge, "start_cash_usd", 100000.0, positive=True),
                 "margin_pct": _num(hedge, "margin_pct", 5.0, positive=True),
                 "commission_per_lot": _num(hedge, "commission_per_lot", 0.0)}
        if not hedge["price_gateway_port"]:
            raise ConfigError("hedge.price_gateway_port: the real MT5 gateway that prices it")
    return SimConfig(
        dir=d, name=str(raw.get("name") or d.name),
        listen_port=int(raw.get("listen_port") or DEFAULT_PORT),
        accounts=list(raw.get("accounts") or ["main"]),
        start_cash_usd=_num(raw, "start_cash_usd", 100000.0, positive=True),
        future_margin_usd=_num(raw, "future_margin_usd", 0.0),
        fee_future=float(fees.get("future", 0.0)), fee_option=float(fees.get("option", 0.0)),
        quote_gateway=str(q.get("gateway") or ""), markets=markets,
        token=str(env.get(TOKEN_NAME) or ""), quote_token=str(env.get(DB_TOKEN_NAME) or ""),
        hedge=hedge, mt5_token=str(env.get(MT5_TOKEN_NAME) or ""),
        clients=list(raw.get("clients") or []),
        msgs_per_min=float(raw.get("msgs_per_min") or 2400.0),
        publish_accounts=bool(raw.get("publish_accounts", True)),
        accounts_every_s=float(raw.get("accounts_every_s") or 15.0))
