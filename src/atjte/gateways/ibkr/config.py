"""An IBKR gateway's folder: ``gateway.json`` + its own ``gateway.env``.

    <workspace>/gateways/ibkr/<name>/     (gitignored IN FULL)
        gateway.json       what it connects to and which contracts it lists
        gateway.env        the account id and the loopback token — never anywhere else
        slots.json         client -> slot (the owners the order references carry)
        markets.json       the contracts the running session lists (for the panel's catalogue)
        gateway_state.json the heartbeat the panel reads (while running)
        stop.signal        written by the panel to stop it cleanly
        logs/

``gateway.json``::

    {"name": "ib_paper", "venue": "ibkr", "network": "paper",
     "listen_port": 5661,
     "host": "127.0.0.1", "port": 7497, "client_id": 7,   # the TWS / IB Gateway API socket
     "accounts": ["main"],                # names the bots' hello uses
     "contracts": [{"symbol": "MGC", "exchange": "COMEX", "currency": "USD",
                    "sec_type": "FUT"}],  # every listed expiry becomes a market
     "msgs_per_min": 2400, "max_inflight": 20,
     "clients": [],                       # allowlist; empty = any client with the token
     "hedge": {"listen_port": 5663,       # OPTIONAL: also serve the HEDGE leg (hedge.py)
               "account": "main", "fill_timeout_s": 10,
               "symbols": [{"sec_type": "CASH", "symbol": "USDJPY"},
                           {"sec_type": "STK", "symbol": "SPY"},
                           {"sec_type": "FUT", "symbol": "MGC", "exchange": "COMEX",
                            "expiry": "202612"}]}}

``contracts`` may be empty when the gateway only hedges.

Optional: ``quote_source`` — CME Group futures (GC, MGC, ES …) priced from a
Databento gateway on ``GLBX.MDP3`` instead of TWS's market data (orders,
fills and reads stay IB's; :mod:`.upstream`)::

    "quote_source": {"gateway": "databento_cme",     # a Databento gateway's name
                     "port": 5670,                    # optional: read from its gateway.json
                     "symbols": {"GC/USD:USD-261229": "GCZ6"}}   # optional overrides

The Databento gateway's loopback token goes in THIS gateway's
``gateway.env`` as ``db_gateway_token`` (the same value as there).

``network`` is ``live`` or ``paper`` — which TWS login this gateway is for.
Nothing on the API socket says which one it is (a paper account id merely
starts with ``D``), so the gateway CHECKS: a ``paper`` gateway refuses an
account id that does not start with ``D``, a ``live`` one refuses one that
does. A bot names the network in its hello and is refused on a mismatch.

``gateway.env`` (read from this file only — never the process environment or
the workspace's ``env/.env``: the gateway's account is the gateway's). Account
``main`` takes the bare name, any other account with its name as a suffix::

    ibkr_account = DU1234567          # the account this gateway trades as 'main'
    ibkr_account_sub1 = U7654321      # ... one per other account listed
    ib_gateway_token = ...            # the loopback handshake secret
    db_gateway_token = ...            # with quote_source: the Databento gateway's

TWS itself holds the login (the gateway never sees a password): TWS or IB
Gateway must be running, logged in, with the API enabled (Configure → API →
Settings: "Enable ActiveX and Socket Clients", the port above, and
127.0.0.1 among the trusted IPs). Nothing here ever returns a value in a
message — :meth:`GatewayConfig.status` names variables only.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from atjte.gateways import accounts as _A

from atjte.credentials import parse_env_text

CONFIG_NAME = "gateway.json"
ENV_NAME = "gateway.env"
STATE_NAME = "gateway_state.json"
STOP_NAME = "stop.signal"
SLOTS_NAME = "slots.json"
MARKETS_NAME = "markets.json"
LOG_DIR_NAME = "logs"
DEFAULT_LISTEN_PORT = 5660
#: a paper gateway listens beside the live one by default
PAPER_LISTEN_PORT = 5661
MAIN = "main"
NETWORKS = ("live", "paper")
#: the TWS API ports by network (IB Gateway's are 4001 / 4002)
TWS_PORTS = {"live": 7496, "paper": 7497}
DEFAULT_CLIENT_ID = 7
TOKEN_NAME = "ib_gateway_token"
#: the Databento gateway's loopback token (with ``quote_source``)
DB_TOKEN_NAME = "db_gateway_token"
#: the one dataset a quote source may serve: CME Globex (GC, MGC, ...)
QUOTE_DATASET = "GLBX.MDP3"
ACCOUNT_NAME = "ibkr_account"
#: what a contract spec may be: futures (every expiry TWS lists becomes a
#: market) and CMDTY — IBKR's spot commodities (XAUUSD on SMART), one market
#: each, served as a price reference (PRICE_REFERENCE) — and options on
#: futures (``FOP``, 2026-11-24): only the ``expiries`` a spec names, and
#: only strikes within ``strike_min`` .. ``strike_max`` when it sets them (a
#: whole chain is hundreds of contracts per expiry)
SEC_TYPES = ("FUT", "CMDTY", "FOP")

#: the HEDGE side (``hedge`` in gateway.json): what a hedge symbol may be —
#: FX on IDEALPRO, stocks / ETFs, CFDs, ONE dated future (its expiry named:
#: a hedge never rolls by itself) and spot commodities
HEDGE_SEC_TYPES = ("CASH", "STK", "CFD", "FUT", "CMDTY")
#: the hedge listener's default port by network (the venue side's + 2)
HEDGE_LISTEN_PORTS = {"live": 5662, "paper": 5663}
#: the exchange a hedge symbol is routed to when the config names none
HEDGE_EXCHANGES = {"CASH": "IDEALPRO", "STK": "SMART", "CFD": "SMART", "CMDTY": "SMART"}
#: a market hedge not filled in this long is CANCELLED (a closed market)
HEDGE_FILL_TIMEOUT_S = 10.0
#: the hedge symbols the running gateway resolved, for the panel's catalogue
HEDGE_SYMBOLS_NAME = "hedge_symbols.json"

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_HEDGE_NAME_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,29}$")
_KNOWN = {"name", "venue", "network", "listen_port", "host", "port", "client_id",
          "accounts", "contracts", "msgs_per_min", "max_inflight", "clients", "_comment",
          "reject_pause_s", "manual_fills_poll_s", "hedge", "quote_source"}
_QUOTE_KEYS = {"gateway", "port", "symbols", "_comment"}
_HEDGE_KEYS = {"listen_port", "account", "symbols", "fill_timeout_s", "quote_source",
               "_comment"}
_HEDGE_QUOTE_KEYS = {"gateway", "port", "symbols", "max_cost_usd", "_comment"}
_HEDGE_SYMBOL_KEYS = {"name", "sec_type", "symbol", "exchange", "currency",
                      "primary_exchange", "expiry", "contract_size", "qty_per_lot",
                      "volume_min", "volume_step", "volume_max", "limit_through_pct",
                      "outside_rth", "trading_class"}
#: the furthest a limit hedge may be priced through the quote (% of it)
MAX_LIMIT_THROUGH_PCT = 5.0
_KNOWN |= _A.KEYS       # publish_accounts, accounts_every_s
_CONTRACT_KEYS = {"symbol", "exchange", "currency", "sec_type", "trading_class",
                  "expiries", "strike_min", "strike_max"}
_EXPIRY_RE = re.compile(r"^\d{6}(\d{2})?$")


class ConfigError(ValueError):
    pass


def env_name(account: str) -> str:
    """The ``gateway.env`` name holding one account's IB account id."""
    return ACCOUNT_NAME if account == MAIN else f"{ACCOUNT_NAME}_{account}"


def is_paper_account(account_id: str) -> bool:
    """IB paper accounts are ``DU…`` / ``DF…``: the D is the only mark."""
    return (account_id or "").strip().upper().startswith("D")


@dataclass(frozen=True)
class ContractSpec:
    """One line of ``contracts``: what to ask TWS for. Every expiry TWS
    lists for it becomes a market (``MGC/USD:USD-261229``)."""
    symbol: str
    exchange: str
    currency: str = "USD"
    sec_type: str = "FUT"
    #: IB's trading class (``OG`` = COMEX gold's monthly options; on a FUT it
    #: picks one of the symbol's classes: IB files the 1,000 oz micro silver
    #: as symbol ``SI``, class ``SIL``), then FOP only: the expiries listed
    #: (``YYYYMMDD`` last trade date, or ``YYYYMM``), and the strike window
    #: (None = no bound)
    trading_class: str = ""
    expiries: tuple = ()
    strike_min: Optional[float] = None
    strike_max: Optional[float] = None

    def as_dict(self) -> dict:
        d = {"symbol": self.symbol, "exchange": self.exchange,
             "currency": self.currency, "sec_type": self.sec_type}
        if self.trading_class and self.sec_type != "FOP":
            d["trading_class"] = self.trading_class
        if self.sec_type == "FOP":
            d.update({"trading_class": self.trading_class, "expiries": list(self.expiries),
                      "strike_min": self.strike_min, "strike_max": self.strike_max})
        return d


@dataclass(frozen=True)
class HedgeSymbol:
    """One line of ``hedge.symbols``: an IBKR contract a bot hedges on, by
    the NAME its ``SYMBOL_MT5`` uses. A lot is ``qty_per_lot`` of IB's
    quantity (units of FX base, shares, contracts) and is worth
    ``contract_size`` × the price — MT5's own meaning, so the engine sizes
    an IBKR hedge exactly as an MT5 one. None = from the contract
    (:func:`atjte.gateways.ibkr.hedge.hedge_spec`)."""
    name: str
    sec_type: str
    symbol: str
    exchange: str
    currency: str = "USD"
    primary_exchange: str = ""
    expiry: str = ""
    #: a FUT's IB trading class, where one symbol + expiry lists several
    #: contracts: SI on COMEX is the 5,000 oz silver (SI) AND the 1,000 oz
    #: micro (SIL) — "" = whatever TWS answers for symbol + expiry alone
    trading_class: str = ""
    contract_size: Optional[float] = None
    qty_per_lot: Optional[float] = None
    volume_min: Optional[float] = None
    volume_step: Optional[float] = None
    volume_max: Optional[float] = None
    #: send the hedge as a LIMIT priced this % through the latest quote
    #: (buy at ask × (1 + pct/100), sell at bid × (1 − pct/100)) instead of a
    #: market order; None = market
    limit_through_pct: Optional[float] = None
    #: let that limit trade outside regular trading hours (IB's outsideRth:
    #: a US stock's 04:00–20:00 New York) — a market order never can
    outside_rth: bool = False

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()
                if v not in (None, "") and not (k == "outside_rth" and v is False)}


@dataclass
class HedgeConfig:
    """``hedge`` in gateway.json: the gateway ALSO serves the hedge leg — a
    second listener on the MT5 wire (``listen_port``), market hedges on
    ``account`` for the ``symbols`` listed."""
    listen_port: int
    account: str = MAIN
    symbols: list = field(default_factory=list)        # [HedgeSymbol]
    fill_timeout_s: float = HEDGE_FILL_TIMEOUT_S
    #: ``hedge.quote_source``: hedge symbols priced from a Databento gateway
    #: (any dataset: a US stock on EQUS / ARCX) instead of IB market data —
    #: their quotes AND bars; orders stay IB's. name -> Databento symbol
    quote_gateway: str = ""
    quote_port: int = 0
    quote_symbols: dict = field(default_factory=dict)
    #: the most one automatic bar fetch may cost (Databento bills historical
    #: data); 0 = only the Databento gateway's free live buffer
    quote_max_cost_usd: float = 0.0

    def status(self) -> dict:
        return {"listen_port": self.listen_port, "account": self.account,
                "symbols": [s.name for s in self.symbols],
                "fill_timeout_s": self.fill_timeout_s,
                "quote_source": ({"gateway": self.quote_gateway,
                                  "symbols": dict(self.quote_symbols),
                                  "max_cost_usd": self.quote_max_cost_usd}
                                 if self.quote_gateway else None)}


def _pos(raw: dict, key: str, label: str) -> Optional[float]:
    v = raw.get(key)
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"hedge symbol {label}: {key} must be a number") from None
    if not f > 0:
        raise ConfigError(f"hedge symbol {label}: {key} must be more than 0")
    return f


def _strike(raw: dict, key: str, sym: str) -> Optional[float]:
    v = raw.get(key)
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"contract {sym} FOP: {key} must be a number") from None
    if not f > 0:
        raise ConfigError(f"contract {sym} FOP: {key} must be more than 0")
    return f


def parse_hedge_symbol(raw) -> HedgeSymbol:
    """One ``hedge.symbols`` entry. ``{"sec_type": "CASH", "symbol":
    "USDJPY"}`` is USD.JPY on IDEALPRO; a FUT names its ``expiry``
    (``YYYYMM`` or ``YYYYMMDD``) and its exchange; the name defaults to the
    pair (CASH), the ticker (STK, CFD, CMDTY) or ticker + expiry (FUT)."""
    if not isinstance(raw, dict):
        raise ConfigError(f"hedge symbol {raw!r}: a dict with sec_type and symbol")
    unknown = sorted(set(raw) - _HEDGE_SYMBOL_KEYS)
    if unknown:
        raise ConfigError(f"hedge symbol: unknown key(s) {', '.join(unknown)}")
    sec = str(raw.get("sec_type") or "").strip().upper()
    if sec not in HEDGE_SEC_TYPES:
        raise ConfigError(f"hedge symbol {raw.get('symbol')!r}: sec_type must be one of "
                          f"{', '.join(HEDGE_SEC_TYPES)}")
    sym = str(raw.get("symbol") or "").strip().upper()
    if not sym:
        raise ConfigError("hedge symbol: symbol is required (e.g. USDJPY, SPY, MGC)")
    ccy = str(raw.get("currency") or "").strip().upper()
    if sec == "CASH":
        if len(sym) == 6 and sym.isalpha() and not ccy:
            sym, ccy = sym[:3], sym[3:]
        if len(sym) != 3 or len(ccy) != 3:
            raise ConfigError(f"hedge symbol {sym}: an FX pair is symbol 'USDJPY' (or "
                              f"symbol 'USD' with currency 'JPY')")
    ccy = ccy or "USD"
    exch = str(raw.get("exchange") or HEDGE_EXCHANGES.get(sec, "")).strip().upper()
    if not exch:
        raise ConfigError(f"hedge symbol {sym}: a {sec} needs its exchange (e.g. COMEX)")
    expiry = str(raw.get("expiry") or "").strip()
    if sec == "FUT":
        if not (expiry.isdigit() and len(expiry) in (6, 8)):
            raise ConfigError(f"hedge symbol {sym}: a future names its expiry, YYYYMM or "
                              f"YYYYMMDD — a hedge never rolls to the next contract by "
                              f"itself")
    elif expiry:
        raise ConfigError(f"hedge symbol {sym}: only a FUT has an expiry")
    tclass = str(raw.get("trading_class") or "").strip().upper()
    if tclass and sec != "FUT":
        raise ConfigError(f"hedge symbol {sym}: only a FUT has a trading_class")
    default = (sym + ccy if sec == "CASH" else sym + expiry if sec == "FUT" else sym)
    name = str(raw.get("name") or default).strip().upper()
    if not _HEDGE_NAME_RE.match(name):
        raise ConfigError(f"hedge symbol name {name!r}: letters, digits, . _ -, up to 30")
    label = name
    return HedgeSymbol(
        name=name, sec_type=sec, symbol=sym, exchange=exch, currency=ccy,
        primary_exchange=str(raw.get("primary_exchange") or "").strip().upper(),
        expiry=expiry, trading_class=tclass,
        contract_size=_pos(raw, "contract_size", label),
        qty_per_lot=_pos(raw, "qty_per_lot", label),
        volume_min=_pos(raw, "volume_min", label),
        volume_step=_pos(raw, "volume_step", label),
        volume_max=_pos(raw, "volume_max", label),
        limit_through_pct=_limit_pct(raw, label),
        outside_rth=_outside_rth(raw, label))


def _limit_pct(raw: dict, label: str) -> Optional[float]:
    pct = _pos(raw, "limit_through_pct", label)
    if pct is not None and pct > MAX_LIMIT_THROUGH_PCT:
        raise ConfigError(f"hedge symbol {label}: limit_through_pct is a percent of the "
                          f"quote, at most {MAX_LIMIT_THROUGH_PCT:g}")
    return pct


def _outside_rth(raw: dict, label: str) -> bool:
    v = raw.get("outside_rth", False)
    if not isinstance(v, bool):
        raise ConfigError(f"hedge symbol {label}: outside_rth is true or false")
    if v and raw.get("limit_through_pct") is None:
        raise ConfigError(f"hedge symbol {label}: outside_rth needs limit_through_pct — IB "
                          f"takes only LIMIT orders outside regular trading hours")
    return v


def parse_hedge(raw, *, network: str, accounts: list, listen_port: int
                ) -> Optional[HedgeConfig]:
    """``hedge`` in gateway.json, or None when absent / listing no symbol."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{CONFIG_NAME}: hedge must be an object")
    unknown = sorted(set(raw) - _HEDGE_KEYS)
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: hedge: unknown key(s) {', '.join(unknown)}")
    symbols = [parse_hedge_symbol(s) for s in (raw.get("symbols") or [])]
    if not symbols:
        return None
    names = [s.name for s in symbols]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ConfigError(f"{CONFIG_NAME}: hedge symbol(s) listed twice: {', '.join(dup)}")
    account = str(raw.get("account") or MAIN)
    if account not in accounts:
        raise ConfigError(f"{CONFIG_NAME}: hedge account {account!r} is not among the "
                          f"accounts ({', '.join(accounts)})")
    try:
        port = int(raw.get("listen_port") or HEDGE_LISTEN_PORTS[network])
        timeout = float(raw.get("fill_timeout_s") or HEDGE_FILL_TIMEOUT_S)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: hedge listen_port and fill_timeout_s are "
                          f"numbers") from None
    if port == listen_port:
        raise ConfigError(f"{CONFIG_NAME}: hedge listen_port {port} is the venue side's "
                          f"own — give the hedge its own port "
                          f"({HEDGE_LISTEN_PORTS[network]} by default)")
    if not 1.0 <= timeout <= 60.0:
        raise ConfigError(f"{CONFIG_NAME}: hedge fill_timeout_s is 1 to 60 seconds")
    qg, qp, qs, qc = parse_hedge_quote_source(raw.get("quote_source"), names)
    return HedgeConfig(listen_port=port, account=account, symbols=symbols,
                       fill_timeout_s=timeout, quote_gateway=qg, quote_port=qp,
                       quote_symbols=qs, quote_max_cost_usd=qc)


def parse_hedge_quote_source(raw, names: list) -> tuple[str, int, dict, float]:
    """``hedge.quote_source`` -> (Databento gateway, port or 0, {hedge name:
    Databento symbol}, max cost USD). ``symbols`` is a list of hedge names
    (the Databento symbol is the same) or a {name: symbol} map; every name
    must be a hedge symbol."""
    if raw is None:
        return "", 0, {}, 0.0
    if not isinstance(raw, dict):
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source is one object: "
                          f'{{"gateway": "databento_eq", "symbols": ["GLD"]}}')
    unknown = sorted(set(raw) - _HEDGE_QUOTE_KEYS)
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source: unknown key(s) "
                          f"{', '.join(unknown)}")
    name = str(raw.get("gateway") or "").strip()
    if not name:
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source.gateway names a Databento "
                          f"gateway")
    try:
        port = int(raw.get("port") or 0)
        cost = float(raw.get("max_cost_usd") or 0.0)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source port and max_cost_usd are "
                          f"numbers") from None
    if cost < 0:
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source.max_cost_usd is 0 or more")
    syms = raw.get("symbols") or []
    if isinstance(syms, list):
        syms = {str(s): str(s) for s in syms}
    if not isinstance(syms, dict) or not syms:
        raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source.symbols lists the hedge "
                          f"symbols it prices: [\"GLD\"] or {{\"GLD\": \"GLD\"}}")
    out = {}
    for k, v in syms.items():
        k, v = str(k).strip().upper(), str(v).strip()
        if k not in names:
            raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source.symbols: {k} is not a "
                              f"hedge symbol ({', '.join(names)})")
        if not v:
            raise ConfigError(f"{CONFIG_NAME}: hedge.quote_source.symbols: {k} has no "
                              f"Databento symbol")
        out[k] = v
    return name, port, out, cost


@dataclass
class GatewayConfig:
    name: str
    dir: Path
    network: str = "paper"
    listen_port: int = DEFAULT_LISTEN_PORT
    host: str = "127.0.0.1"
    port: int = TWS_PORTS["paper"]
    client_id: int = DEFAULT_CLIENT_ID
    accounts: list = field(default_factory=lambda: [MAIN])
    contracts: list = field(default_factory=list)      # [ContractSpec]
    msgs_per_min: float = 2400.0
    max_inflight: int = 20
    #: after IBKR rejects an order (201 / 203), new orders on that symbol are
    #: refused this long (0 = off) — see upstream.ORDER_REJECT_CODES
    reject_pause_s: float = 60.0
    #: how often TWS's executions are read for trades NOT placed by this
    #: gateway (by hand in TWS, another API client), pushed to the bot on
    #: that account + symbol so it hedges them (0 = off) — see
    #: upstream.MANUAL_POLL_S
    manual_fills_poll_s: float = 5.0
    clients: list = field(default_factory=list)
    #: account_state.json (:mod:`atjte.gateways.accounts`)
    publish_accounts: bool = True
    accounts_every_s: float = _A.EVERY_S
    #: account name -> IB account id (raw text; never returned in a message)
    account_ids: dict = field(default_factory=dict)
    token: str = ""
    #: the hedge side (``hedge`` in gateway.json), None = venue side only
    hedge: Optional[HedgeConfig] = None
    #: ``quote_source``: the Databento gateway CME Group futures are priced
    #: from ("" = TWS's market data), its port (0 = its gateway.json's),
    #: per-symbol overrides, and its loopback token (gateway.env)
    quote_gateway: str = ""
    quote_port: int = 0
    quote_symbols: dict = field(default_factory=dict)
    quote_token: str = ""

    @property
    def missing(self) -> list[str]:
        out = []
        for a in self.accounts:
            aid = self.account_ids.get(a) or ""
            if not aid:
                out.append(env_name(a))
            elif self.network == "paper" and not is_paper_account(aid):
                out.append(f"{env_name(a)} (a paper account, DU…, on a paper gateway)")
            elif self.network == "live" and is_paper_account(aid):
                out.append(f"{env_name(a)} (a live account on a live gateway — this "
                           f"one is a paper account)")
        if not self.contracts and self.hedge is None:
            out.append("contracts in gateway.json")
        return out

    @property
    def complete(self) -> bool:
        return not self.missing

    def status(self) -> dict:
        """Names and flags only — never an account id or the token."""
        return {"name": self.name, "venue": "ibkr", "network": self.network,
                "listen_port": self.listen_port, "host": self.host, "port": self.port,
                "client_id": self.client_id, "accounts": list(self.accounts),
                "contracts": [c.as_dict() for c in self.contracts],
                "complete": self.complete, "missing": self.missing,
                "token_set": bool(self.token), "clients_allowed": list(self.clients),
                "msgs_per_min": self.msgs_per_min,
                "hedge": self.hedge.status() if self.hedge is not None else None,
                "quote_source": ({"gateway": self.quote_gateway,
                                  "port": self.quote_port or None,
                                  "token_set": bool(self.quote_token),
                                  "symbols": dict(self.quote_symbols)}
                                 if self.quote_gateway else None)}


def gateways_dir() -> Path:
    """``<workspace>/gateways/ibkr`` — the instances, never tracked."""
    from .. import instances_dir
    return instances_dir("ibkr")


def template_dir() -> Path:
    from .. import template_dir as _t
    return _t("ibkr")


def discover() -> list[Path]:
    d = gateways_dir()
    return sorted(p for p in d.iterdir() if (p / CONFIG_NAME).is_file()) if d.is_dir() else []


def _resolve(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if (p / CONFIG_NAME).is_file():
        return p
    if p.name == CONFIG_NAME and p.is_file():
        return p.parent
    q = gateways_dir() / name_or_path
    if (q / CONFIG_NAME).is_file():
        return q
    raise ConfigError(f"no IBKR gateway {name_or_path!r} (looked in {gateways_dir()})")


def parse_contract(raw) -> ContractSpec:
    """One ``contracts`` entry — a dict, or ``"MGC COMEX [USD [FUT]]"``."""
    if isinstance(raw, str):
        parts = raw.split()
        if len(parts) < 2:
            raise ConfigError(f"contract {raw!r}: SYMBOL EXCHANGE [CURRENCY [FUT]]")
        raw = dict(zip(("symbol", "exchange", "currency", "sec_type"), parts))
    if not isinstance(raw, dict):
        raise ConfigError(f"contract {raw!r}: a dict with symbol and exchange")
    unknown = sorted(set(raw) - _CONTRACT_KEYS)
    if unknown:
        raise ConfigError(f"contract: unknown key(s) {', '.join(unknown)}")
    sym = str(raw.get("symbol") or "").strip().upper()
    exch = str(raw.get("exchange") or "").strip().upper()
    if not sym or not exch:
        raise ConfigError("contract: symbol and exchange are required (e.g. MGC COMEX)")
    sec = str(raw.get("sec_type") or "FUT").strip().upper()
    if sec not in SEC_TYPES:
        raise ConfigError(f"contract {sym}: sec_type {sec!r} — only {', '.join(SEC_TYPES)} "
                          f"(e.g. XAUUSD SMART USD CMDTY)")
    ccy = str(raw.get("currency") or "USD").strip().upper()
    tclass = str(raw.get("trading_class") or "").strip().upper()
    if sec != "FOP":
        extra = sorted(k for k in ("expiries", "strike_min", "strike_max")
                       if raw.get(k) not in (None, "", []))
        if tclass and sec != "FUT":
            extra = ["trading_class", *extra]
        if extra:
            raise ConfigError(f"contract {sym}: {', '.join(extra)} only on an FOP contract"
                              f"{' (trading_class: FUT too)' if 'trading_class' in extra else ''}")
        return ContractSpec(sym, exch, ccy, sec, trading_class=tclass)
    exps = raw.get("expiries")
    if isinstance(exps, str):
        exps = [exps]
    if not isinstance(exps, list) or not exps:
        raise ConfigError(f"contract {sym} FOP: expiries is required — a list of "
                          f"\"YYYYMMDD\" last trade dates (or \"YYYYMM\"); a whole "
                          f"chain is never listed")
    clean = []
    for e in exps:
        e = str(e).strip()
        if not _EXPIRY_RE.match(e):
            raise ConfigError(f"contract {sym} FOP: expiry {e!r} is not YYYYMMDD or YYYYMM")
        clean.append(e)
    lo, hi = _strike(raw, "strike_min", sym), _strike(raw, "strike_max", sym)
    if lo is not None and hi is not None and lo > hi:
        raise ConfigError(f"contract {sym} FOP: strike_min {lo:g} > strike_max {hi:g}")
    return ContractSpec(sym, exch, ccy, sec,
                        trading_class=str(raw.get("trading_class") or "").strip().upper(),
                        expiries=tuple(clean), strike_min=lo, strike_max=hi)


def load(name_or_path: str, env_file: Optional[Path] = None) -> GatewayConfig:
    d = _resolve(str(name_or_path))
    try:
        raw = json.loads((d / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"{d / CONFIG_NAME}: {e}") from None
    if (raw.get("venue") or "") != "ibkr":
        # not ours: a folder of another gateway kind is never taken for one
        raise ConfigError(f"{CONFIG_NAME}: venue must be 'ibkr'")
    unknown = sorted(set(raw) - _KNOWN)
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: unknown key(s) {', '.join(unknown)}")
    network = str(raw.get("network") or "paper")
    if network not in NETWORKS:
        raise ConfigError(f"{CONFIG_NAME}: network must be one of {', '.join(NETWORKS)}")
    accounts = [str(a) for a in (raw.get("accounts") or [MAIN])]
    for a in accounts:
        if not _NAME_RE.match(a):
            raise ConfigError(f"account name {a!r}: lower-case letters, digits, _")
    contracts = [parse_contract(c) for c in (raw.get("contracts") or [])]
    try:
        port = int(raw.get("port") or TWS_PORTS[network])
        client_id = int(raw.get("client_id") if raw.get("client_id") is not None
                        else DEFAULT_CLIENT_ID)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: port and client_id are numbers") from None
    if client_id < 0:
        raise ConfigError(f"{CONFIG_NAME}: client_id is 0 or more (0 sees TWS's own orders)")
    cfg = GatewayConfig(
        name=str(raw.get("name") or d.name), dir=d, network=network,
        listen_port=int(raw.get("listen_port") or (PAPER_LISTEN_PORT if network == "paper"
                                                   else DEFAULT_LISTEN_PORT)),
        host=str(raw.get("host") or "127.0.0.1"), port=port, client_id=client_id,
        accounts=accounts, contracts=contracts,
        msgs_per_min=float(raw.get("msgs_per_min") or 2400.0),
        max_inflight=int(raw.get("max_inflight") or 20),
        reject_pause_s=float(60.0 if raw.get("reject_pause_s") is None
                             else raw["reject_pause_s"]),
        manual_fills_poll_s=float(5.0 if raw.get("manual_fills_poll_s") is None
                                  else raw["manual_fills_poll_s"]),
        clients=[str(c) for c in (raw.get("clients") or [])])
    cfg.hedge = parse_hedge(raw.get("hedge"), network=network, accounts=accounts,
                            listen_port=cfg.listen_port)
    cfg.publish_accounts, cfg.accounts_every_s = _A.settings(raw, ConfigError)
    cfg.quote_gateway, cfg.quote_port, cfg.quote_symbols = parse_quote_source(
        raw.get("quote_source"))
    envp = Path(env_file) if env_file else d / ENV_NAME
    try:
        env = {k.lower(): v for k, v in parse_env_text(envp.read_text(encoding="utf-8")).items()}
    except OSError:
        env = {}
    cfg.token = env.get(TOKEN_NAME, "")
    cfg.quote_token = env.get(DB_TOKEN_NAME, "")
    cfg.account_ids = {a: env.get(env_name(a), "") for a in accounts}
    return cfg


def parse_quote_source(raw) -> tuple[str, int, dict]:
    """``quote_source`` -> (Databento gateway name, port or 0, overrides);
    absent / null -> ("", 0, {}). ONE source: an IBKR gateway's futures are
    CME Group's, all on ``GLBX.MDP3``."""
    if raw in (None, "", {}):
        return "", 0, {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{CONFIG_NAME}: quote_source is one object: "
                          f'{{"gateway": "<a Databento gateway on {QUOTE_DATASET}>"}}')
    unknown = sorted(set(raw) - _QUOTE_KEYS)
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: quote_source: unknown key(s) {', '.join(unknown)}")
    name = str(raw.get("gateway") or "").strip()
    from atjte.gateways import name_problem
    if name_problem(name):
        raise ConfigError(f"{CONFIG_NAME}: quote_source.gateway names a Databento gateway "
                          f"({name_problem(name)})")
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError):
        raise ConfigError(f"{CONFIG_NAME}: quote_source.port is a number") from None
    syms = raw.get("symbols") or {}
    if not isinstance(syms, dict):
        raise ConfigError(f"{CONFIG_NAME}: quote_source.symbols maps a market (or IB's local "
                          f'symbol) to its Databento symbol: {{"GC/USD:USD-261229": "GCZ6"}}')
    return name, port, {str(k): str(v).strip() for k, v in syms.items() if str(v).strip()}


def make_quotes(cfg: GatewayConfig, *, log=None):
    """The Databento lease of a gateway with a ``quote_source`` (else None):
    the EXANTE gateway's :class:`~atjte.gateways.exante.quotes.DatabentoQuotes`,
    on the Databento gateway's port (``quote_source.port``, else its own
    gateway.json — never its gateway.env). Refuses a source that does not
    serve :data:`QUOTE_DATASET`."""
    if not cfg.quote_gateway:
        return None
    from atjte.gateways.databento import config as DC
    from atjte.gateways.exante.quotes import DatabentoQuotes
    try:
        dataset = DC.dataset_of(cfg.quote_gateway)
        port = cfg.quote_port or DC.listen_port_of(cfg.quote_gateway)
    except DC.ConfigError as e:
        raise ConfigError(f"quote_source: {e}") from None
    if dataset != QUOTE_DATASET:
        raise ConfigError(f"quote_source: the Databento gateway {cfg.quote_gateway} serves "
                          f"{dataset}, not {QUOTE_DATASET} (CME Globex)")
    return DatabentoQuotes(port=port, token=cfg.quote_token, client=f"ibkr:{cfg.name}",
                           gateway=cfg.quote_gateway, dataset=dataset, log=log)


def make_hedge_quotes(cfg: GatewayConfig, *, log=None):
    """The HEDGE side's Databento lease (``hedge.quote_source``), else None:
    a :class:`~atjte.gateways.exante.quotes.DatabentoQuotes` on that
    gateway's dataset (any: a US stock dataset for GLD), its own client name
    beside the venue side's lease. The token is this gateway's
    ``db_gateway_token``."""
    h = cfg.hedge
    if h is None or not h.quote_gateway:
        return None
    from atjte.gateways.databento import config as DC
    from atjte.gateways.exante.quotes import DatabentoQuotes
    try:
        dataset = DC.dataset_of(h.quote_gateway)
        port = h.quote_port or DC.listen_port_of(h.quote_gateway)
    except DC.ConfigError as e:
        raise ConfigError(f"hedge.quote_source: {e}") from None
    return DatabentoQuotes(port=port, token=cfg.quote_token, client=f"ibkr:{cfg.name}:hedge",
                           gateway=h.quote_gateway, dataset=dataset, log=log)


def scaffold(name: str, network: str = "paper") -> Path:
    """``atjte-gateway --new NAME --venue ibkr [--network live]``."""
    if network not in NETWORKS:
        raise ConfigError(f"network must be one of {', '.join(NETWORKS)}")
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
    raw["network"] = network
    raw["port"] = TWS_PORTS[network]
    raw["listen_port"] = PAPER_LISTEN_PORT if network == "paper" else DEFAULT_LISTEN_PORT
    p.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return d
