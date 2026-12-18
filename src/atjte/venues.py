"""The crypto exchanges atjte supports — the ONE list every part of the
system consults: the connectors refuse any other CCXT id, the control
panel offers only these on its settings page and in its market catalogue.

The venues, keyed by the CCXT ids that reach them (an exchange with a
separate derivatives API is two ids; ``ibkr`` and ``exante`` are not CCXT
exchanges at all — their gateways hand the bot CCXT-SHAPED markets, so the
engine's math is the same)::

    kraken         Kraken spot                 krakenfutures   Kraken Futures (perpetuals)
    coinbase       Coinbase (Advanced Trade)
    binance        Binance spot                binanceusdm     Binance USDⓈ-M (perpetuals)
    okx            OKX (perpetuals + spot; one id, the gateway's default_type picks)
    hyperliquid    Hyperliquid (perpetuals + spot)
    revolutx       Revolut X (spot; signs with an Ed25519 key pair the gateway makes)
    lighter        Lighter (perpetuals)
    okx            OKX (perpetual swaps; futures incl. the EEA's X-Perps)
    ibkr           Interactive Brokers (listed futures, through TWS / IB Gateway)
    exante         EXANTE (FX, CFDs, stocks, futures; FIX orders, REST reads)
    mt5            an MT5 broker's CFD as the QUOTE leg (market orders only)

``family`` is the exchange name a user thinks in (``kraken``, ``binance``);
``kind`` says what the id trades. Adding an exchange is adding a row here
and, for a bot, an engine that speaks to it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

#: The exchanges, in the order the panel lists them.
FAMILIES = ("kraken", "coinbase", "binance", "okx", "revolutx", "hyperliquid", "lighter",
            "ibkr", "exante", "mt5")

#: The ids that are NOT CCXT exchanges: their gateway speaks the platform's
#: own API and hands the bot CCXT-SHAPED markets, tickers and fills, so the
#: engine is unchanged — but nothing may look them up in ``ccxt`` /
#: ``ccxt.pro`` (the registry's honesty tests, the panel's catalogue).
NON_CCXT = ("ibkr", "exante", "mt5")


#: the order-execution transports, most direct last. These are the values of
#: the ``ORDER_TRANSPORT`` setting, and the choice is STRICT: the bot uses the
#: one it is given and refuses to start if the venue cannot serve it. There is
#: no fallback between them at runtime — a transport that is down makes the
#: call fail, it never quietly becomes another one.
TRANSPORTS = ("rest", "ws", "fix")
TRANSPORT_LABELS = {
    "rest": "REST (HTTP request per order)",
    "ws": "WebSocket (orders on the private socket)",
    "fix": "FIX 4.4 (dedicated session)",
}


@dataclass(frozen=True)
class Venue:
    id: str            # the CCXT id
    family: str        # the exchange (one of FAMILIES)
    label: str
    kind: str          # "spot" | "perp" | "future" (dated contracts) | "both"
    passphrase: bool = False   # the private API needs a third credential
    nonce: bool = False        # nonces are tracked per key (one key per process)
    private_key: bool = False  # signs with a PRIVATE KEY (an on-chain style key:
                               # ``<id>_private_key``, plus the account / key
                               # indexes the venue needs) instead of a key/secret pair
    wallet: bool = False       # ... and needs the ACCOUNT's wallet address
                               # (``<id>_wallet_address``) besides the signing key:
                               # it is what the venue reads balances and positions
                               # FOR, so without it a signed call has no subject.
                               # Mirrors CCXT's ``requiredCredentials``
                               # (hyperliquid: privateKey + walletAddress;
                               # lighter: privateKey alone)
    keypair: str = ""          # signs with a KEY PAIR the user makes ("ed25519"):
                               # the private key stays in the gateway's
                               # gateway.env (``<id>_private_key``, made by the
                               # panel's Generate keys), its PUBLIC half is what
                               # the venue's API key is created from. Takes the
                               # place of the API secret (CCXT: apiKey + privateKey)
    ws_orders: bool = False    # its CCXT Pro client places AND cancels over the
                               # socket (createOrderWs + cancelOrderWs)
    ws_amend: bool = False     # ... and amends there too (editOrderWs). Without
                               # it a ws strategy re-prices by cancel/replace ON
                               # THE SOCKET — never by dropping to REST
    client_order_ids: bool = False  # orders are tracked, cancelled and matched to
                               # their fills by the CLIENT order index the bot
                               # assigns: the order reply carries no venue id, and
                               # a cancel by the venue's order index is accepted
                               # yet cancels nothing (Lighter, measured 2026-09-15)
    fix: bool = False          # the ENGINE'S OWN transport (ORDER_TRANSPORT =
                               # 'fix', engines/arb/fix_transport.py) can carry
                               # this venue's orders. Not the same as "the venue
                               # has FIX", nor even "atjte.fix speaks it" — see
                               # FIX_AT_VENUE: krakenfutures is False here while
                               # atjte.fix has its dialect, because that leg
                               # routes through the FIX GATEWAY connector instead


SUPPORTED: dict[str, Venue] = {
    "kraken": Venue("kraken", "kraken", "Kraken (spot)", "spot", nonce=True,
                    ws_orders=True, ws_amend=True, fix=True),
    "krakenfutures": Venue("krakenfutures", "kraken", "Kraken Futures (perpetuals)", "perp"),
    "coinbase": Venue("coinbase", "coinbase", "Coinbase (Advanced Trade)", "spot", passphrase=True),
    "binance": Venue("binance", "binance", "Binance (spot)", "spot",
                     ws_orders=True, ws_amend=True),
    "binanceusdm": Venue("binanceusdm", "binance", "Binance USDⓈ-M (perpetuals)", "perp",
                         ws_orders=True, ws_amend=True),
    "hyperliquid": Venue("hyperliquid", "hyperliquid", "Hyperliquid (perpetuals + spot)", "both",
                         private_key=True, wallet=True, ws_orders=True, ws_amend=True),
    "lighter": Venue("lighter", "lighter", "Lighter (perpetuals)", "perp", private_key=True,
                     ws_orders=True, client_order_ids=True),
    # OKX's swaps through the CCXT gateway: an API key, its secret AND its
    # passphrase; orders on the private socket (createOrderWs / editOrderWs /
    # cancelOrderWs), the account-wide cancel-all-after as the gateway's
    # backstop. Swaps and futures (OKX_MARKETS): an EEA account trades no
    # swap, its gold is the X-Perp, a 5-year future (traded as a perpetual);
    # and spot since 2026-12-01 (USDC/EUR against EURUSD). ONE CCXT id for
    # every market type (unlike binance / binanceusdm); the third credential
    # is the API passphrase set when the key is created (``okx_password``)
    "okx": Venue("okx", "okx", "OKX", "both", passphrase=True,
                 ws_orders=True, ws_amend=True),
    # Revolut X: spot, REST only (CCXT has no Pro client for it). Its API key
    # is made on the venue's site from an Ed25519 PUBLIC key; requests are
    # signed with the private half, which the gateway generates and keeps
    "revolutx": Venue("revolutx", "revolutx", "Revolut X (spot)", "spot", keypair="ed25519"),
    # not a CCXT exchange: the IBKR gateway (atjte.gateways.ibkr) speaks TWS's
    # API and hands the bot CCXT-shaped markets, tickers and fills. The keys
    # live in TWS itself (the gateway knows only the account id).
    "ibkr": Venue("ibkr", "ibkr", "Interactive Brokers (futures)", "future"),
    # not a CCXT exchange: the EXANTE gateway (atjte.gateways.exante) quotes
    # and orders over EXANTE's FIX, polls its HTTP API, and hands the bot
    # CCXT-shaped markets (XAU/USD:USD for XAU/USD.E.FX), tickers and fills.
    # The keys live in the gateway's own gateway.env.
    "exante": Venue("exante", "exante", "EXANTE (FX, CFDs, stocks, futures)", "perp"),
    # not a CCXT exchange: an MT5 terminal's symbol through that terminal's
    # MT5 gateway (atjte.clients.gateway.MT5VenueClient) — a CFD against
    # another broker's CFD, traded with MARKET orders on both legs
    # (EXECUTION_MODE = 'market'); the market is CCXT-shaped from the specs.
    "mt5": Venue("mt5", "mt5", "MetaTrader 5 (CFD, market orders)", "perp"),
}


#: Venues where Kraken offers a FIX gateway that the engine's DIRECT transport
#: does not carry, and what to use instead. Kept so a refusal can say exactly
#: that rather than the falsehood "this venue has no FIX".
#:
#: Kraken's FIX 4.4 covers derivatives as well as spot, on the same Spot FIX
#: API key: trading on port 4003, L2 market data on 4002, L3 on 4004, with the
#: ``-DRV`` CompID variants issued at onboarding. ``atjte.fix`` speaks that
#: dialect (``kraken.DERIVATIVES``); what differs from spot:
#:   - symbols are the venue's own (``PF_XBTUSD``), not ``BASE/QUOTE``;
#:   - ExecInst ``s`` (single fee) is MANDATORY on derivatives orders;
#:   - OrderCancelReplaceRequest (amend) is not there yet — Kraken lists it as
#:     coming soon — so a derivatives FIX strategy re-prices by cancel/replace,
#:     two ops per move against this engine's ``ORDER_OPS_PER_S`` budget;
#:   - self-trade prevention is account-level over REST, not per-order (7928);
#:   - and the one real win: derivatives FIX gets its OWN rate-limit token
#:     bucket per session, where spot FIX shares the account's bucket with the
#:     websocket and REST. On the futures leg FIX buys quota, not just latency.
#:
#: A krakenfutures strategy takes FIX through the GATEWAY connector
#: (``atjte.gateways.fix``): one daemon owns the -DRV session, the bots lease
#: it. The engine's own in-process transport stays spot-only: it leans on the
#: websocket for the dead man's switch, and Kraken Futures has none there.
FIX_AT_VENUE: dict[str, str] = {
    "krakenfutures": ("Kraken has a derivatives FIX gateway (trading port 4003, "
                      "the -DRV CompIDs) and atjte.fix speaks it, but the engine's "
                      "own 'fix' transport is wired for spot only — route a "
                      "krakenfutures strategy through the FIX gateway connector: "
                      "ORDER_TRANSPORT = 'rest' and VENUE_CLIENT = "
                      "'atjte.clients.gateway.KrakenFuturesFixClient'"),
}


def fix_note(exchange_id: Optional[str]) -> str:
    """Why the engine's own FIX transport is not on offer for this venue:
    ``""`` when it is."""
    v = venue(exchange_id)
    if v.fix:
        return ""
    return FIX_AT_VENUE.get(v.id, f"atjte has no FIX dialect for {v.label}")


#: Markers that make a hostname visibly a test environment. Used to CONFINE
#: the settings that weaken production safety -- an endpoint override, a TLS
#: verification skip -- so neither can be turned on against a real venue
#: however the settings files are edited.
_SANDBOX_MARKERS = (".uat.", "uat.kraken.com", "sandbox", "demo", "localhost",
                    "127.0.0.1")


def is_sandbox_host(host: str) -> bool:
    """Whether ``host`` is visibly a test environment."""
    h = (host or "").lower()
    return any(m in h for m in _SANDBOX_MARKERS)


def transports(exchange_id: Optional[str]) -> tuple[str, ...]:
    """The order-execution transports this venue can actually serve.

    REST is always among them: every venue has it, and it is the only one
    some venues have (Kraken Futures has no websocket order entry at all;
    Coinbase's CCXT Pro client has none either). Used by the control panel to
    offer only what will work, and by the engine to REFUSE a choice the venue
    cannot honour rather than silently serving a different one.
    """
    v = venue(exchange_id)
    out = ["rest"]
    if v.ws_orders:
        out.append("ws")
    if v.fix:
        out.append("fix")
    return tuple(out)


#: EVERY platform connection goes through a gateway (:mod:`atjte.gateways`).
#: Which gateway kind serves a venue — its own where it has one, the CCXT
#: gateway otherwise; a Kraken venue can also take the Kraken FIX gateway.
GATEWAY_KIND_OF = {"hyperliquid": "hyperliquid", "lighter": "lighter", "ibkr": "ibkr",
                   "exante": "exante", "mt5": "mt5"}
FIX_GATEWAY_VENUES = ("kraken", "krakenfutures")
#: the bot-side connector for each gateway kind (``VENUE_CLIENT``)
GATEWAY_CONNECTORS = {
    "ccxt": "atjte.clients.gateway.CcxtGatewayClient",
    "hyperliquid": "atjte.clients.gateway.HyperliquidGatewayClient",
    "lighter": "atjte.clients.gateway.LighterGatewayClient",
    "ibkr": "atjte.clients.gateway.IbkrGatewayClient",
    "exante": "atjte.clients.gateway.ExanteGatewayClient",
    "mt5": "atjte.clients.gateway.MT5VenueClient",
    "fix:kraken": "atjte.clients.gateway.KrakenFixClient",
    "fix:krakenfutures": "atjte.clients.gateway.KrakenFuturesFixClient",
}
#: the MT5 hedge's connector (``MT5_CLIENT``): through the terminal's gateway
MT5_GATEWAY_CONNECTOR = "atjte.clients.gateway.MT5GatewayClient"
#: the hedge on cTrader (``MT5_CLIENT``): through the account's cTrader gateway
CTRADER_GATEWAY_CONNECTOR = "atjte.clients.gateway.CTraderGatewayClient"
#: the hedge on Interactive Brokers (``MT5_CLIENT``): the IBKR gateway's hedge side
IBKR_HEDGE_GATEWAY_CONNECTOR = "atjte.clients.gateway.IbkrHedgeGatewayClient"
#: the hedge connector for each hedge gateway kind
HEDGE_CONNECTORS = {"mt5": MT5_GATEWAY_CONNECTOR, "ctrader": CTRADER_GATEWAY_CONNECTOR,
                    "ibkr": IBKR_HEDGE_GATEWAY_CONNECTOR}


def gateway_kinds(exchange_id: Optional[str]) -> tuple[str, ...]:
    """The gateway kinds that can serve this venue, the default first."""
    vid = normalise(exchange_id)
    own = GATEWAY_KIND_OF.get(vid)
    if own:
        return (own,)
    return ("ccxt", "fix") if vid in FIX_GATEWAY_VENUES else ("ccxt",)


def gateway_connector(exchange_id: Optional[str], fix: bool = False) -> str:
    """The ``VENUE_CLIENT`` dotted path for a venue: its FIX gateway's
    connector with ``fix`` (Kraken spot / derivatives), else the venue's
    default gateway's."""
    vid = normalise(exchange_id)
    if fix:
        if vid not in FIX_GATEWAY_VENUES:
            raise ValueError(f"{vid} has no FIX gateway (Kraken spot and Kraken "
                             f"Futures do)")
        return GATEWAY_CONNECTORS[f"fix:{vid}"]
    return GATEWAY_CONNECTORS[gateway_kinds(vid)[0]]


def normalise(exchange_id: Optional[str]) -> str:
    """The CCXT id spelling: lower case, no punctuation — so the panel's
    backend name ``kraken_futures`` and CCXT's ``krakenfutures`` are one."""
    return re.sub(r"[^a-z0-9]", "", (exchange_id or "").lower())


def is_supported(exchange_id: Optional[str]) -> bool:
    return normalise(exchange_id) in SUPPORTED


def venue(exchange_id: Optional[str]) -> Venue:
    """The venue for a CCXT id; ``ValueError`` naming the supported ones
    when it is not one of them."""
    v = SUPPORTED.get(normalise(exchange_id))
    if v is None:
        raise ValueError(f"{exchange_id!r} is not a supported exchange — atjte supports "
                         f"{', '.join(ids())} ({', '.join(FAMILIES)})")
    return v


def ids(kind: Optional[str] = None, family: Optional[str] = None) -> list[str]:
    """The supported CCXT ids, optionally only those trading *kind*
    (``"spot"`` / ``"perp"``; a ``"both"`` venue counts for either, and a
    ``"future"`` venue counts as ``"perp"`` — the engine trades a dated
    contract exactly as a perpetual) or of one *family*."""
    out = []
    for v in SUPPORTED.values():
        if family and v.family != family:
            continue
        if kind and v.kind not in (kind, "both") and not (kind == "perp" and v.kind == "future"):
            continue
        out.append(v.id)
    return out


def label(exchange_id: Optional[str]) -> str:
    v = SUPPORTED.get(normalise(exchange_id))
    return v.label if v else (exchange_id or "")


# ── spot balances ────────────────────────────────────────────────────────────
#: Codes valued at 1 USD. A spot account's "cash" is whichever of these it
#: holds, and they need no quote.
STABLE_USD = ("USD", "USDT", "USDC", "ZUSD", "DAI")


def pair_usd_hints(base: str, quote: str, mid) -> dict:
    """USD prices the traded pair's own mid gives (2026-12-01): a pair
    quoted in a USD stablecoin prices its base (``PAXG/USD`` -> PAXG = mid);
    a USD stablecoin quoted in another currency prices that currency
    (``USDC/EUR`` at 0.918 -> EUR = 1 / 0.918 USD — OKX lists no EUR/USD to
    fetch). Neither: ``{}`` (the caller fetches). Pure."""
    try:
        m = float(mid)
    except (TypeError, ValueError):
        return {}
    if m <= 0:
        return {}
    b, q = spot_asset_code(base or ""), spot_asset_code(quote or "")
    if q in STABLE_USD and b not in STABLE_USD:
        return {b: m}
    if b in STABLE_USD and q not in STABLE_USD:
        return {q: 1.0 / m}
    return {}

#: Below this an amount is dust: a rounding remnant that would otherwise put
#: a meaningless row in every balance listing.
SPOT_DUST = 1e-8


def spot_asset_code(balance_code: str) -> str:
    """The plain asset behind a venue's balance key.

    Kraken reports staked and earning variants under suffixed codes
    (``PAXG.F``, ``ETH.S``). They are the same ASSET and must be valued as
    one, or an account that has anything earning looks smaller than it is.
    """
    return (balance_code or "").split(".")[0].upper()


#: OKX: the SWAP, FUTURES and SPOT markets (spot since 2026-12-01: USDC/EUR).
#: CCXT loads options too by default (thousands of option series nobody
#: here trades). Futures because
#: an OKX EEA account trades NO swap (its account instruments, measured
#: 2026-11-20: 0 SWAP, 281 FUTURES): its gold is the X-Perp
#: ``XAU-USD_UM_XPERP-310502`` (``XAU/USD:USD-310502``, expiring 2031, funded
#: every 8 h), settled in USDC for that account. An option symbol is missing
#: from the markets and the engine refuses to start — loud, not silent.
OKX_MARKETS = {"fetchMarkets": {"types": ["swap", "futures", "spot"]}}

#: OKX's legal entities, each with its OWN API host: a key exists only on the
#: entity's host — another answers 50119 "API key doesn't exist" (measured
#: 2026-11-20: an EEA account's key, unknown on www.okx.com and us.okx.com,
#: known on eea.okx.com). The public data is the same on all three.
#: region -> (REST host, websocket host, demo websocket host); the websocket
#: hosts are CCXT's own for ``okx`` / ``myokx`` / ``okxus``.
OKX_REGIONS = {
    "global": ("www.okx.com", "ws.okx.com", "wspap.okx.com"),
    "eea": ("eea.okx.com", "wseea.okx.com", "wseeapap.okx.com"),
    "us": ("us.okx.com", "wsus.okx.com", "wsuspap.okx.com"),
}


def okx_region(region: Optional[str]) -> str:
    """The region's name (``""`` -> ``global``); ``ValueError`` naming the
    known ones for anything else."""
    r = (region or "global").strip().lower()
    if r not in OKX_REGIONS:
        raise ValueError(f"OKX region {region!r}: one of {', '.join(OKX_REGIONS)}")
    return r


def okx_hostname(region: Optional[str]) -> str:
    """The REST host of an OKX region (``eea`` -> ``eea.okx.com``)."""
    return OKX_REGIONS[okx_region(region)][0]


def okx_ws_hosts(hostname: Optional[str]) -> tuple[str, str]:
    """``(websocket host, demo websocket host)`` for an OKX REST host; the
    global pair for an unknown one."""
    for rest, ws, demo in OKX_REGIONS.values():
        if rest == (hostname or "").lower():
            return ws, demo
    return OKX_REGIONS["global"][1:]


def market_scope_options(exchange_id: Optional[str], symbol: str) -> dict:
    """CCXT ``options`` that load only the markets a ONE-symbol process needs.

    Hyperliquid: CCXT loads every HIP-3 builder dex by default (up to ten),
    and pays it again on the first ``fetch_ticker``. A bot has three CCXT
    clients (REST, public and private socket), so startup paid it three
    times over. Measured 2026-09-25: ``load_markets`` 13.4 s -> 4.8 s and
    ``fetch_ticker`` 11.0 s -> 1.8 s with the dexes limited to the one
    traded. A HIP-3 symbol (``XYZ-EUR/USDC:USDC``: CCXT writes the venue's
    ``xyz:EUR`` with a dash) loads its own dex; any other loads none. A
    wrong guess is loud, not silent: the symbol is then missing from the
    markets and the engine refuses to start. ``{}`` for every other venue."""
    vid = normalise(exchange_id)
    if vid == "okx":
        return {"fetchMarkets": {"types": list(OKX_MARKETS["fetchMarkets"]["types"])}}
    if vid != "hyperliquid":
        return {}
    base = (symbol or "").split("/")[0]
    if "-" in base:
        dex = base.split("-", 1)[0].lower()
        return {"fetchMarkets": {"types": ["spot", "swap", "hip3"],
                                 "hip3": {"dexes": [dex]}}}
    return {"fetchMarkets": {"types": ["spot", "swap"]}}
