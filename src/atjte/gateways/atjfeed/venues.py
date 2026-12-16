"""The ATJ Feed gateway's sources: public websocket connectors for spot
top-of-book, 24 h volume and public trades on the largest spot venues, for
several coins. No key, no account: public market data only.

Each connector turns venue messages into Update tuples:
    Update(venue, base, symbol, quote, bid, ask, vol24h_base)
where any of bid/ask/vol may be None when that message carries only part of it
(e.g. Binance bookTicker has no volume, its 24h ticker stream does).

Rate markets (USDT/USD, USDC/USD) come through the same path with quote="RATE"
and base = the stablecoin.

Every market is subscribed on its own, wherever the venue allows it, so a pair a
venue does not list fails alone instead of taking the whole subscription down.

EUR (2026-12-15) is a base like the coins: its markets are each venue's
EUR_MARKETS, priced in USD / USDT / USDC per euro. A market the venue lists the
other way round (USDC/EUR: euros per dollar) is turned over as it arrives and
published under the normalised symbol (EUR/USDC): bid = 1 / ask, ask = 1 / bid,
the volume put in euros at its mid, a trade's price inverted, its size put in
euros and its side flipped (buying USDC with euros = selling euros). EURC
(Circle's euro coin) is another asset and is not read.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable, Optional


def _nolog(_msg: str) -> None:
    pass

#: the base coins the feed aggregates, in dropdown order
BASES = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "PAXG", "EUR")
#: the fiat bases: their markets come from each venue's EUR_MARKETS, not from QUOTES
FIAT_BASES = frozenset({"EUR"})


@dataclass(frozen=True)
class Update:
    venue: str
    base: str            # BTC, ETH, ... (or USDT / USDC for rate legs)
    symbol: str          # normalised "BTC/USDT", "USDT/USD", ...
    quote: str           # USD / USDT / USDC, or RATE for stablecoin rate legs
    bid: float | None = None
    ask: float | None = None
    vol: float | None = None   # 24h volume in base units


@dataclass(frozen=True)
class Trade:
    """One public trade. side = the TAKER's side: "buy" lifted the ask, "sell" hit the bid."""
    venue: str
    base: str
    symbol: str
    quote: str
    price: float
    size: float              # base units
    side: str


def _f(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


class Venue:
    name = "base"
    url = ""
    #: quotes this venue is asked for, per base coin
    QUOTES: tuple[str, ...] = ("USDT", "USDC")
    #: app-level keepalive: (seconds, payload) or None
    keepalive: tuple[float, str] | None = None
    #: coins this venue lists under the same ticker as ANOTHER token: never taken
    OTHER_TOKEN: frozenset[str] = frozenset()
    #: the EUR base's markets: native symbol -> (the dollar it is priced in,
    #: inverted). Inverted = listed as <dollar>/EUR. Published as EUR/<dollar>.
    EUR_MARKETS: dict[str, tuple[str, bool]] = {}

    def __init__(self, bases: Iterable[str] = BASES, log: Optional[Callable[[str], None]] = None):
        self.bases = tuple(bases)
        self.log = log or _nolog
        #: native symbol -> (base, "BASE/QUOTE", quote)
        self.markets: dict[str, tuple[str, str, str]] = {}
        #: the natives listed upside down (USDC/EUR), and their last native mid
        self.inverse: set[str] = set()
        self._mid: dict[str, float] = {}
        for b in self.bases:
            if b in self.OTHER_TOKEN or b in FIAT_BASES:
                continue
            for q in self.QUOTES:
                self.markets[self.native(b, q)] = (b, f"{b}/{q}", q)
        if "EUR" in self.bases:
            for native, (q, inv) in self.EUR_MARKETS.items():
                self.markets[native] = ("EUR", f"EUR/{q}", q)
                if inv:
                    self.inverse.add(native)
        for native, (b, sym, q) in self.rate_markets().items():
            self.markets[native] = (b, sym, q)

    def native(self, base: str, quote: str) -> str:
        return f"{base}{quote}"

    def rate_markets(self) -> dict[str, tuple[str, str, str]]:
        return {}

    def subscriptions(self) -> list[str]:
        return []

    def parse(self, msg) -> Iterable[Update]:
        return ()

    def control_reply(self, msg) -> str | None:
        """A reply the venue expects to a control message (e.g. HTX ping)."""
        return None

    def keepalive_payload(self) -> str:
        return self.keepalive[1] if self.keepalive else ""

    def upd(self, native: str, bid=None, ask=None, vol=None) -> Update | None:
        m = self.markets.get(native)
        if not m:
            return None
        if native in self.inverse:
            # <dollar>/EUR -> EUR/<dollar>: the best bid for euros is 1 / the best ask for dollars
            if bid and ask:
                self._mid[native] = (bid + ask) / 2
            elif bid or ask:
                self._mid.setdefault(native, bid or ask)
            bid, ask = (1 / ask if ask else None), (1 / bid if bid else None)
            mid = self._mid.get(native)
            # the volume is in dollars: in euros at the live mid (none until a quote came)
            vol = vol * mid if vol is not None and mid else None
        return Update(self.name, m[0], m[1], m[2], bid, ask, vol)

    def trade(self, native: str, price, size, side: str) -> Trade | None:
        m, px, sz = self.markets.get(native), _f(price), _f(size)
        if not m or m[2] == "RATE" or px is None or sz is None or side not in ("buy", "sell"):
            return None
        if native in self.inverse:
            # bought USDC with euros = sold euros: the price per euro, the size in euros
            px, sz, side = 1 / px, sz * px, {"buy": "sell", "sell": "buy"}[side]
        return Trade(self.name, m[0], m[1], m[2], px, sz, side)

    async def run(self, on_update: Callable[[Update], None], on_state: Callable[[str, bool], None]):
        from websockets.asyncio.client import connect      # the atjfeed extra
        backoff = 1.0
        while True:
            try:
                async with connect(self.url, open_timeout=15, max_size=2**23, ping_interval=20) as ws:
                    for sub in self.subscriptions():
                        await ws.send(sub)
                    on_state(self.name, True)
                    self.log(f"{self.name} connected ({len(self.markets)} markets)")
                    backoff = 1.0
                    ka = asyncio.create_task(self._keepalive(ws)) if self.keepalive else None
                    try:
                        async for raw in ws:
                            if isinstance(raw, bytes):
                                raw = gzip.decompress(raw).decode()
                            if raw in ("pong", "ping"):
                                continue
                            msg = json.loads(raw)
                            reply = self.control_reply(msg)
                            if reply is not None:
                                await ws.send(reply)
                                continue
                            for upd in self.parse(msg):
                                if upd is not None:
                                    on_update(upd)
                    finally:
                        if ka:
                            ka.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  network errors, bad frames: reconnect
                self.log(f"{self.name}: {type(e).__name__}: {e}")
            on_state(self.name, False)
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 2)

    async def _keepalive(self, ws):
        every, _ = self.keepalive
        while True:
            await asyncio.sleep(every)
            await ws.send(self.keepalive_payload())


# --------------------------------------------------------------------------- venues

class Binance(Venue):
    name = "binance"
    EUR_MARKETS = {"EURUSDC": ("USDC", False), "EURUSDT": ("USDT", False)}

    def __init__(self, bases=BASES, log=None):
        super().__init__(bases, log)
        streams = "/".join(f"{s.lower()}@{c}" for s in self.markets for c in ("bookTicker", "ticker", "trade"))
        self.url = f"wss://stream.binance.com:9443/stream?streams={streams}"

    def parse(self, msg):
        d = msg.get("data") or {}
        if d.get("e") == "trade":
            yield self.trade(d.get("s"), d.get("p"), d.get("q"), "sell" if d.get("m") else "buy")
        elif d.get("e") == "24hrTicker":
            # volume only: its bid/ask is up to a second old and would overwrite bookTicker's
            yield self.upd(d.get("s"), vol=_f(d.get("v")))
        elif "b" in d:
            yield self.upd(d.get("s"), _f(d.get("b")), _f(d.get("a")))


class OKX(Venue):
    name = "okx"
    url = "wss://ws.okx.com:443/ws/v5/public"
    keepalive = (20, "ping")
    EUR_MARKETS = {"USDC-EUR": ("USDC", True), "USDT-EUR": ("USDT", True)}

    def native(self, base, quote):
        return f"{base}-{quote}"

    def subscriptions(self):
        return [json.dumps({"op": "subscribe", "args": [{"channel": ch, "instId": i}]})
                for i in self.markets for ch in ("tickers", "trades")]

    def parse(self, msg):
        if msg.get("event") == "error":
            pass
        if "data" not in msg:
            return
        arg = msg.get("arg") or {}
        native = arg.get("instId")
        for d in msg["data"]:
            if arg.get("channel") == "trades":
                yield self.trade(native, d.get("px"), d.get("sz"), d.get("side"))
            else:
                yield self.upd(native, _f(d.get("bidPx")), _f(d.get("askPx")), _f(d.get("vol24h")))


class Bybit(Venue):
    name = "bybit"
    url = "wss://stream.bybit.com/v5/public/spot"
    keepalive = (20, json.dumps({"op": "ping"}))

    def subscriptions(self):
        return [json.dumps({"op": "subscribe", "args": [f"{t}.{s}"]})
                for s in self.markets for t in ("orderbook.1", "tickers", "publicTrade")]

    def parse(self, msg):
        topic = msg.get("topic", "")
        if topic.startswith("publicTrade."):
            for t in msg.get("data") or []:
                yield self.trade(t.get("s"), t.get("p"), t.get("v"), str(t.get("S", "")).lower())
            return
        d = msg.get("data") or {}
        if topic.startswith("orderbook.1."):
            # orderbook deltas may omit a side that did not change
            b = _f(d["b"][0][0]) if d.get("b") else None
            a = _f(d["a"][0][0]) if d.get("a") else None
            yield self.upd(d.get("s"), b, a)
        elif topic.startswith("tickers."):
            yield self.upd(d.get("symbol"), vol=_f(d.get("volume24h")))


class Coinbase(Venue):
    name = "coinbase"
    url = "wss://advanced-trade-ws.coinbase.com"
    # X-USDC is the same book as X-USD on Coinbase, so only USD is taken.
    QUOTES = ("USD", "USDT")
    #: market_trades' side is the MAKER's: SELL = a resting sell was lifted by a buyer
    #: (checked live against the book, 2026-12-12)
    COINBASE_SIDE = {"BUY": "sell", "SELL": "buy"}
    EUR_MARKETS = {"USDC-EUR": ("USDC", True), "USDT-EUR": ("USDT", True)}

    def native(self, base, quote):
        return f"{base}-{quote}"

    def rate_markets(self):
        return {"USDT-USD": ("USDT", "USDT/USD", "RATE")}

    def subscriptions(self):
        # one product per message: an unknown product rejects the whole message
        subs = [json.dumps({"type": "subscribe", "product_ids": [p], "channel": ch})
                for p in self.markets for ch in ("ticker", "market_trades")]
        return subs + [json.dumps({"type": "subscribe", "channel": "heartbeats"})]

    def parse(self, msg):
        if msg.get("channel") == "market_trades":
            for ev in msg.get("events", []):
                if ev.get("type") != "update":      # the first message replays recent trades
                    continue
                for t in ev.get("trades", []):
                    yield self.trade(t.get("product_id"), t.get("price"), t.get("size"),
                                     self.COINBASE_SIDE.get(t.get("side")))
            return
        if msg.get("channel") != "ticker":
            return
        for ev in msg.get("events", []):
            for t in ev.get("tickers", []):
                yield self.upd(t.get("product_id"), _f(t.get("best_bid")), _f(t.get("best_ask")), _f(t.get("volume_24_h")))


class Bitget(Venue):
    name = "bitget"
    url = "wss://ws.bitget.com/v2/ws/public"
    keepalive = (25, "ping")

    def subscriptions(self):
        return [json.dumps({"op": "subscribe", "args": [{"instType": "SPOT", "channel": ch, "instId": i}]})
                for i in self.markets for ch in ("ticker", "trade")]

    def parse(self, msg):
        if "data" not in msg:
            return
        arg = msg.get("arg") or {}
        native = arg.get("instId")
        if arg.get("channel") == "trade":
            if msg.get("action") == "snapshot":     # recent history on subscribe
                return
            for d in msg["data"]:
                yield self.trade(native, d.get("price"), d.get("size"), d.get("side"))
            return
        for d in msg["data"]:
            yield self.upd(native, _f(d.get("bidPr")), _f(d.get("askPr")), _f(d.get("baseVolume")))


class Kraken(Venue):
    name = "kraken"
    url = "wss://ws.kraken.com/v2"
    QUOTES = ("USD", "USDT", "USDC")
    #: Kraken's LIT is Litentry (~$0.04), not the LIT the other venues list (~$2): checked 2026-12-12
    OTHER_TOKEN = frozenset({"LIT"})
    EUR_MARKETS = {"EUR/USD": ("USD", False), "USDC/EUR": ("USDC", True),
                   "USDT/EUR": ("USDT", True)}

    def native(self, base, quote):
        return f"{base}/{quote}"

    def rate_markets(self):
        return {"USDT/USD": ("USDT", "USDT/USD", "RATE"), "USDC/USD": ("USDC", "USDC/USD", "RATE")}

    def subscriptions(self):
        subs = [json.dumps({"method": "subscribe", "params": {
            "channel": "ticker", "symbol": [s], "event_trigger": "bbo"}}) for s in self.markets]
        return subs + [json.dumps({"method": "subscribe", "params": {
            "channel": "trade", "symbol": [s], "snapshot": False}}) for s in self.markets]

    def parse(self, msg):
        if msg.get("channel") == "trade":
            for d in msg.get("data", []):
                yield self.trade(d.get("symbol"), d.get("price"), d.get("qty"), d.get("side"))
            return
        if msg.get("channel") != "ticker":
            return
        for d in msg.get("data", []):
            yield self.upd(d.get("symbol"), _f(d.get("bid")), _f(d.get("ask")), _f(d.get("volume")))


class Gate(Venue):
    name = "gate"
    url = "wss://api.gateio.ws/ws/v4/"
    keepalive = (20, "")

    def native(self, base, quote):
        return f"{base}_{quote}"

    def keepalive_payload(self):
        return json.dumps({"time": int(time.time()), "channel": "spot.ping"})

    def subscriptions(self):
        now = int(time.time())
        return [json.dumps({"time": now, "channel": ch, "event": "subscribe", "payload": [p]})
                for p in self.markets for ch in ("spot.book_ticker", "spot.tickers", "spot.trades")]

    def parse(self, msg):
        if msg.get("event") != "update":
            return
        r = msg.get("result") or {}
        if msg.get("channel") == "spot.trades":
            yield self.trade(r.get("currency_pair"), r.get("price"), r.get("amount"), r.get("side"))
        elif msg.get("channel") == "spot.book_ticker":
            yield self.upd(r.get("s"), _f(r.get("b")), _f(r.get("a")))
        elif msg.get("channel") == "spot.tickers":
            # volume only: book_ticker has the live bid/ask
            yield self.upd(r.get("currency_pair"), vol=_f(r.get("base_volume")))


class HTX(Venue):
    name = "htx"
    url = "wss://api.huobi.pro/ws"

    def native(self, base, quote):
        return f"{base}{quote}".lower()

    def subscriptions(self):
        return [json.dumps({"sub": f"market.{s}.{ch}", "id": f"{s}.{ch}"})
                for s in self.markets for ch in ("ticker", "trade.detail")]

    def control_reply(self, msg):
        if "ping" in msg:
            return json.dumps({"pong": msg["ping"]})
        return None

    def parse(self, msg):
        ch = msg.get("ch", "")
        if ch.endswith(".trade.detail"):
            for t in (msg.get("tick") or {}).get("data", []):
                yield self.trade(ch.split(".")[1], t.get("price"), t.get("amount"), t.get("direction"))
            return
        if not ch.endswith(".ticker"):
            if msg.get("status") == "error":
                pass
            return
        t = msg.get("tick") or {}
        yield self.upd(ch.split(".")[1], _f(t.get("bid")), _f(t.get("ask")), _f(t.get("amount")))


class Hyperliquid(Venue):
    """Hyperliquid spot (on-chain order book). Coins trade there as bridged tokens
    (UBTC, UETH, USOL: Unit's), so they carry a small wrapper basis. Spot pairs are
    addressed by index (@142 = UBTC/USDC); they are looked up once at start in
    the info API's spotMeta: for each base, the most traded USDC pair whose token
    is the coin or its U-wrapped version."""
    name = "hyperliquid"
    url = "wss://api.hyperliquid.xyz/ws"
    keepalive = (30, json.dumps({"method": "ping"}))   # idle sockets are closed after 60 s
    FALLBACK = {"@142": ("BTC", "UBTC/USDC", "USDC")}

    def __init__(self, bases=BASES, log=None):
        self.bases = tuple(bases)
        self.log = log or _nolog
        self.inverse, self._mid = set(), {}
        try:
            self.markets = self._discover()
        except Exception as e:                              # noqa: BLE001
            self.log(f"hyperliquid: spot pair lookup failed ({e}); BTC only")
            self.markets = dict(self.FALLBACK)

    def _discover(self):
        req = urllib.request.Request("https://api.hyperliquid.xyz/info", json.dumps({"type": "spotMetaAndAssetCtxs"}).encode(),
                                     {"Content-Type": "application/json", "User-Agent": "atjte-feed"})
        meta, ctxs = json.load(urllib.request.urlopen(req, timeout=15))
        tok = {t["index"]: t["name"] for t in meta["tokens"]}
        vol = {c["coin"]: float(c.get("dayNtlVlm") or 0) for c in ctxs}
        best: dict[str, tuple[float, str, str]] = {}
        for u in meta["universe"]:
            b, q = (tok[i] for i in u["tokens"])
            if q != "USDC":
                continue
            for base in self.bases:
                if base in FIAT_BASES:
                    continue
                if b in (base, f"U{base}"):
                    v = vol.get(u["name"], 0)
                    if v > best.get(base, (-1,))[0]:
                        best[base] = (v, u["name"], f"{b}/USDC")
        return {coin: (base, sym, "USDC") for base, (_, coin, sym) in best.items()}

    def subscriptions(self):
        return [json.dumps({"method": "subscribe", "subscription": {"type": t, "coin": c}})
                for c in self.markets for t in ("bbo", "activeAssetCtx", "trades")]

    def parse(self, msg):
        ch, d = msg.get("channel"), msg.get("data") or {}
        if ch == "trades" and isinstance(d, list):
            for t in d:
                yield self.trade(t.get("coin"), t.get("px"), t.get("sz"), {"B": "buy", "A": "sell"}.get(t.get("side")))
            return
        if not isinstance(d, dict):
            return
        if ch == "bbo":
            bid, ask = (d.get("bbo") or [None, None])[:2]
            yield self.upd(d.get("coin"), _f(bid and bid["px"]), _f(ask and ask["px"]))
        elif ch == "activeSpotAssetCtx":
            yield self.upd(d.get("coin"), vol=_f((d.get("ctx") or {}).get("dayBaseVlm")))


class Bitstamp(Venue):
    """Bitstamp: top of book from the order_book channel (its top 100 levels, sent
    on every change), public trades from live_trades. The websocket carries no
    24 h volume: the REST ticker is read for it every VOLUME_POLL_S."""
    name = "bitstamp"
    url = "wss://ws.bitstamp.net"
    QUOTES = ("USD", "USDT", "USDC")
    EUR_MARKETS = {"eurusd": ("USD", False), "usdceur": ("USDC", True), "usdteur": ("USDT", True)}
    VOLUME_POLL_S = 60.0

    def native(self, base, quote):
        return f"{base}{quote}".lower()

    def subscriptions(self):
        return [json.dumps({"event": "bts:subscribe", "data": {"channel": f"{ch}_{p}"}})
                for p in self.markets for ch in ("order_book", "live_trades")]

    def parse(self, msg):
        ev, ch, d = msg.get("event"), msg.get("channel", ""), msg.get("data") or {}
        if ev == "bts:request_reconnect":
            raise ConnectionError("bitstamp asked for a reconnect")
        if ev == "trade" and ch.startswith("live_trades_"):
            # type 0 = a buy (the taker bought), 1 = a sell
            yield self.trade(ch[len("live_trades_"):], d.get("price"), d.get("amount"),
                             {0: "buy", 1: "sell"}.get(d.get("type")))
        elif ev == "data" and ch.startswith("order_book_"):
            b, a = d.get("bids") or [], d.get("asks") or []
            yield self.upd(ch[len("order_book_"):], _f(b[0][0]) if b else None,
                           _f(a[0][0]) if a else None)

    async def run(self, on_update, on_state):
        await asyncio.gather(super().run(on_update, on_state), self._volumes(on_update))

    async def _volumes(self, on_update):
        def fetch(p):
            req = urllib.request.Request(f"https://www.bitstamp.net/api/v2/ticker/{p}/",
                                         headers={"User-Agent": "atjte-feed"})
            return json.load(urllib.request.urlopen(req, timeout=15))
        while True:
            for p in list(self.markets):
                try:
                    t = await asyncio.to_thread(fetch, p)
                    # the mid first, so an inverted market's volume can be put in euros
                    u = self.upd(p, _f(t.get("bid")), _f(t.get("ask")), _f(t.get("volume")))
                    if u is not None:
                        on_update(Update(u.venue, u.base, u.symbol, u.quote, vol=u.vol))
                except Exception:                           # noqa: BLE001  unlisted pair, network
                    pass
            await asyncio.sleep(self.VOLUME_POLL_S)


ALL_VENUES: dict[str, type[Venue]] = {v.name: v for v in (Binance, OKX, Bybit, Coinbase, Bitget, Kraken, Gate, HTX,
                                                          Hyperliquid, Bitstamp)}
