"""The simulated venue behind a PAPER gateway: markets from the config,
quotes from a Databento gateway, fills from :class:`.book.SimBook`.

It answers the gateway what :class:`atjte.gateways.ibkr.upstream.IbkrUpstream`
answers (the same market, order, fill, position and account-summary shapes),
so :class:`atjte.gateways.ibkr.gateway.IbkrGateway` runs on it unchanged —
leases, ownership, the reaper, post-only / reduce-only — and a bot connects
with the stock ``IbkrGatewayClient`` (``network 'paper'``). Nothing here
reaches a broker.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import ccxt

from atjte.gateways.common import book_payload, jsonable
from atjte.gateways.ibkr.upstream import option_symbol, strike_text

from .book import Refused, SimBook

#: a quote older than this marks its symbol's stream down (the IBKR gateway's
#: Databento rule)
STALE_S = 60.0
STATE_NAME = "sim_state.json"
FILLS_NAME = "sim_fills.jsonl"
MONTH_CODES = "FGHJKMNQUVXZ"


def _ms_of_day(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _market(symbol: str, base: str, kind: str, contract_size: float, tick: float,
            expiry: Optional[str], *, strike=None, right=None, underlying=None,
            db_symbol: str = "", contract_month: str = "", first_delivery: str = "") -> dict:
    exp_ms = _ms_of_day(expiry) if expiry else None
    return {
        "id": symbol, "symbol": symbol, "base": base, "quote": "USD", "settle": "USD",
        "baseId": base, "quoteId": "USD", "settleId": "USD", "type": kind,
        "spot": False, "margin": False, "swap": False, "future": kind == "future",
        "option": kind == "option", "contract": True, "linear": True, "inverse": False,
        "active": True, "taker": None, "maker": None, "contractSize": float(contract_size),
        "expiry": exp_ms,
        "expiryDatetime": (expiry + "T00:00:00Z") if expiry else None,
        "strike": strike, "optionType": right, "underlying": underlying,
        "precision": {"amount": 1.0, "price": float(tick)},
        "limits": {"amount": {"min": 1.0, "max": None}, "price": {"min": None, "max": None},
                   "cost": {"min": None, "max": None}, "leverage": {"min": None, "max": None}},
        "info": {"localSymbol": db_symbol, "exchange": "SIM", "secType":
                 "FOP" if kind == "option" else "FUT", "lastTradeDate":
                 expiry.replace("-", "") if expiry else None,
                 "contractMonth": contract_month or None,
                 "firstDeliveryDate": first_delivery.replace("-", "") or None,
                 "databento": db_symbol, "sim": True,
                 **({"right": right[0].upper(), "strike": strike} if kind == "option" else {})},
    }


def build_markets(specs: list[dict]) -> tuple[dict, dict]:
    """``(markets, databento symbol per market)`` from the config's
    ``markets`` list: ``{"future": ...}`` entries and ``{"options": ...}``
    chains (calls and puts for every strike from ``strike_min`` to
    ``strike_max`` by ``strike_step``)."""
    markets, db = {}, {}
    for s in specs:
        if s["kind"] == "future":
            m = _market(s["symbol"], s["base"], "future", s["contract_size"], s["tick"],
                        s["expiry"], db_symbol=s["databento"],
                        contract_month=s.get("contract_month", ""),
                        first_delivery=s.get("first_delivery", ""))
            markets[m["symbol"]], db[m["symbol"]] = m, s["databento"]
            continue
        k = float(s["strike_min"])
        last = s["expiry"].replace("-", "")
        while k <= float(s["strike_max"]) + 1e-9:
            for right in ("call", "put"):
                sym = option_symbol(s["base"], "USD", last, k, right)
                dbs = f"{s['databento_root']} {right[0].upper()}{strike_text(k)}"
                m = _market(sym, s["base"], "option", s["contract_size"], s["tick"],
                            s["expiry"], strike=k, right=right, underlying=s.get("underlying"),
                            db_symbol=dbs)
                markets[sym], db[sym] = m, dbs
            k = round(k + float(s["strike_step"]), 8)
    return markets, db


class SimUpstream:
    def __init__(self, *, accounts: list[str], markets: dict, db_of: dict, quotes,
                 book: SimBook, state_dir: Optional[Path] = None,
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._accounts = list(accounts)
        self._markets = markets
        self._db_of = dict(db_of)
        self._syms_of_db: dict[str, tuple] = {}
        for s, d in self._db_of.items():
            self._syms_of_db.setdefault(d, ())
            self._syms_of_db[d] += (s,)
        self.quotes = quotes
        self.book = book
        self.dir = Path(state_dir) if state_dir else None
        self._log = log or (lambda _m: None)
        self._clock = clock
        self._lock = threading.RLock()
        self._h: dict[str, Any] = {}
        self._last: dict[str, dict] = {}
        self._symbols: set[str] = set()
        self._started = False
        self.network = "paper"
        self.counters = {"tickers": 0, "fills": 0, "posts": 0, "reads": 0, "errors": 0}
        self.last_error = ""
        if quotes is not None:
            quotes.set_handler(self._on_db_ticker)
        self._load()

    # ── the gateway's contract ───────────────────────────────────────────────
    def set_handlers(self, *, on_ticker, on_fill, on_order, on_event, on_book=None) -> None:
        self._h = {"ticker": on_ticker, "fill": on_fill, "order": on_order, "event": on_event,
                   "book": on_book}

    def accounts(self) -> list[str]:
        return list(self._accounts)

    def account_id(self, account: str) -> str:
        return f"SIM-{account}"

    def start(self, timeout_s: float = 30.0) -> None:
        if self.quotes is not None:
            self.quotes.start()
        self._started = True

    def stop(self) -> None:
        self._started = False
        if self.quotes is not None:
            try:
                self.quotes.stop()
            except Exception:                           # noqa: BLE001
                pass
        self._save()

    @property
    def public_ok(self) -> bool:
        return all(self.public_ok_for(s) for s in list(self._symbols))

    def public_ok_for(self, symbol: str) -> bool:
        if symbol not in self._symbols:
            return False
        t = self._last.get(symbol)
        db = self._db_of.get(symbol)
        fresh = bool(t) and self._clock() - t["timestamp"] / 1000.0 <= STALE_S
        return bool(fresh and (self.quotes is None or self.quotes.ok(db)))

    def private_ok(self, account: str) -> bool:
        return self._started and account in self._accounts

    def quote_source_of(self, symbol: str) -> str:
        return f"databento:{self._db_of.get(symbol)}"

    def subscribe_ticker(self, symbol: str) -> None:
        if symbol not in self._markets:
            raise ValueError(f"{symbol} is not among this paper gateway's markets")
        self._symbols.add(symbol)
        if self.quotes is not None:
            self.quotes.subscribe(self._db_of[symbol])

    def schedule_cancel(self, account: str, when_ms: Optional[int]) -> None:
        """No venue-side switch to arm: the gateway's reaper is the switch."""

    def orders_paused(self, symbol: str) -> Optional[str]:
        return None

    def margin_held(self, account: str) -> Optional[str]:
        return None

    def status(self) -> dict:
        return {"network": self.network, "public_ok": self.public_ok, "connected": True,
                "accounts": {a: self.private_ok(a) for a in self._accounts},
                "symbols": sorted(self._symbols), "markets": len(self._markets),
                "quotes": self.quotes.status() if self.quotes is not None else None,
                "quote_source": {s: self.quote_source_of(s) for s in sorted(self._symbols)},
                "simulated": True, "counters": dict(self.counters),
                "last_error": self.last_error}

    # ── markets ──────────────────────────────────────────────────────────────
    def markets(self, symbol: str = "") -> dict:
        return {"markets": {s: jsonable(m if s == symbol else
                                        {k: v for k, v in m.items() if k != "info"})
                            for s, m in self._markets.items()}, "currencies": {}}

    def market_rows(self) -> list[dict]:
        return [{"symbol": s, "base": m["base"], "quote": m["quote"],
                 "kind": "option" if m.get("option") else "future",
                 "contract_size": m["contractSize"], "active": True,
                 "venue_name": m["info"]["databento"], "expiry": m["info"]["lastTradeDate"],
                 "contract_month": m["info"]["contractMonth"],
                 "delivery": m["info"]["firstDeliveryDate"],
                 **({"strike": m["strike"], "option_type": m["optionType"],
                     "underlying": m.get("underlying")} if m.get("option") else {})}
                for s, m in self._markets.items()]

    def spec(self, symbol: str) -> tuple:
        m = self._markets[symbol]
        return float(m["contractSize"]), "option" if m.get("option") else "future"

    # ── quotes ───────────────────────────────────────────────────────────────
    def _on_db_ticker(self, db_symbol: str, t: dict) -> None:
        bid, ask = t.get("bid"), t.get("ask")
        if bid is None or ask is None:
            return
        now_ms = int(self._clock() * 1000)
        for sym in self._syms_of_db.get(db_symbol, ()):
            d = {"symbol": sym, "bid": float(bid), "ask": float(ask), "last": None,
                 "bidVolume": t.get("bidVolume"), "askVolume": t.get("askVolume"),
                 "timestamp": now_ms,
                 "info": {"source": "databento", "databentoSymbol": db_symbol, "sim": True}}
            with self._lock:
                self._last[sym] = d
                fills = self.book.on_quote(sym, d["bid"], d["ask"])
                if fills:
                    self._persist(fills)
            self.counters["tickers"] += 1
            self._emit("ticker", sym, d)
            if self._h.get("book") is not None:
                b = book_payload(sym, {"bids": [[d["bid"], d["bidVolume"] or 0.0]],
                                       "asks": [[d["ask"], d["askVolume"] or 0.0]]})
                if b is not None:
                    self._emit("book", sym, b)
            self._push(fills)

    def _emit(self, kind: str, *args) -> None:
        fn = self._h.get(kind)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:                               # noqa: BLE001
            self.counters["errors"] += 1

    def _push(self, fills: list) -> None:
        for f in fills:
            self.counters["fills"] += 1
            self._log(f"sim fill: {f['side']} {f['amount']:g} {f['symbol']} @ {f['price']:g} "
                      f"({f['takerOrMaker']}, fee {f['fee']['cost']:g})")
            self._emit("fill", f["info"]["account"], f)
            o = self.book.orders.get(f["order"])
            if o is not None:
                self._emit("order", o.account, o.as_ccxt())

    def _quote(self, symbol: str) -> tuple:
        t = self._last.get(symbol)
        if t is None or self._clock() - t["timestamp"] / 1000.0 > STALE_S:
            return None, None
        return t["bid"], t["ask"]

    # ── orders ───────────────────────────────────────────────────────────────
    def place(self, account, symbol, side, amount, price, *, post_only, reduce_only,
              cloid) -> dict:
        if symbol not in self._markets:
            raise ccxt.BadSymbol(f"{symbol} is not among this paper gateway's markets")
        bid, ask = self._quote(symbol)
        self.counters["posts"] += 1
        with self._lock:
            try:
                o, fills = self.book.place(account, symbol, side, float(amount), float(price),
                                           cloid=cloid, post_only=bool(post_only),
                                           reduce_only=bool(reduce_only), bid=bid, ask=ask)
            except Refused as e:
                raise ccxt.InvalidOrder(f"the venue: {e}") from None
            self._persist(fills)
            out = o.as_ccxt()
        self._push(fills)
        return out

    def amend(self, account, symbol, order_id, side, price, amount, *, cloid,
              post_only, reduce_only) -> dict:
        bid, ask = self._quote(symbol)
        with self._lock:
            try:
                o, fills = self.book.amend(str(order_id), float(price),
                                           None if amount is None else float(amount),
                                           bid=bid, ask=ask)
            except Refused as e:
                raise ccxt.InvalidOrder(f"the venue: {e}") from None
            self._persist(fills)
            out = o.as_ccxt()
        self._push(fills)
        return out

    def cancel(self, account, symbol, order_ids) -> list[dict]:
        out = []
        with self._lock:
            for oid in order_ids:
                o = self.book.cancel(str(oid))
                if o is not None:
                    out.append(o.as_ccxt())
        for d in out:
            self._emit("order", account, d)
        return out

    # ── reads ────────────────────────────────────────────────────────────────
    def _marks(self) -> dict:
        return {s: (t["bid"] + t["ask"]) / 2.0 for s, t in self._last.items()}

    def _positions(self, account: str, symbols) -> list[dict]:
        marks = self._marks()
        out = []
        for (a, sym), p in list(self.book.positions.items()):
            if a != account or abs(p.qty) < 1e-9 or (symbols and sym not in symbols):
                continue
            cs = self.spec(sym)[0]
            mark = marks.get(sym)
            out.append({"symbol": sym, "id": sym, "contracts": abs(p.qty), "contractSize": cs,
                        "side": "long" if p.qty > 0 else "short", "entryPrice": p.avg,
                        "markPrice": mark,
                        "unrealizedPnl": None if mark is None else (mark - p.avg) * p.qty * cs,
                        "liquidationPrice": None, "leverage": None, "marginMode": "cross",
                        "info": {"account": self.account_id(account), "position": p.qty,
                                 "sim": True}})
        return out

    def _summary(self, account: str) -> dict:
        eq = self.book.equity(account, self._marks())
        im = self.book.margin(account)
        upnl = sum(p["unrealizedPnl"] or 0.0 for p in self._positions(account, None))
        free = None if eq is None else eq - im
        return {"availableMargin": free, "initialMargin": im, "initialMarginWithOrders": im,
                "maintenanceMargin": im, "marginEquity": eq, "portfolioValue": eq,
                "totalUnrealized": upnl, "unrealizedFunding": None,
                "pnl": self.book.realized.get(account, 0.0), "excessLiquidity": free,
                "cash": self.book.cash.get(account, 0.0), "lookAheadExcessLiquidity": free,
                "cushion": None if not eq else (free or 0.0) / eq,
                "currency": "USD", "baseCurrency": "USD", "fxRate": 1.0}

    def read(self, account: str, what: str, args: dict) -> Any:
        a = dict(args or {})
        self.counters["reads"] += 1
        with self._lock:
            if what == "fetch_balance":
                s = self._summary(account)
                return jsonable({"free": {"USD": s["availableMargin"]},
                                 "used": {"USD": s["initialMargin"]},
                                 "total": {"USD": s["portfolioValue"]},
                                 "USD": {"free": s["availableMargin"],
                                         "used": s["initialMargin"],
                                         "total": s["portfolioValue"]}, "info": {"sim": True}})
            if what == "account_summary":
                return jsonable(self._summary(account))
            if what == "fetch_positions":
                return jsonable(self._positions(account, a.get("symbols")))
            if what in ("fetch_open_orders", "fetch_closed_orders"):
                sym = a.get("symbol")
                want_open = what == "fetch_open_orders"
                return [o.as_ccxt() for o in self.book.orders.values()
                        if o.account == account and (sym is None or o.symbol == sym)
                        and (o.status == "open") == want_open]
            if what == "fetch_order":
                o = self.book.orders.get(str(a.get("id")))
                if o is None:
                    raise ccxt.OrderNotFound(f"sim: no order {a.get('id')}")
                return o.as_ccxt()
            if what == "fetch_my_trades":
                sym, since, limit = a.get("symbol"), a.get("since"), a.get("limit")
                rows = [f for f in self.book.fills if f["info"]["account"] == account
                        and (sym is None or f["symbol"] == sym)
                        and (not since or f["timestamp"] >= int(since))]
                return rows[-int(limit):] if limit else rows
        if what == "fetch_ohlcv":
            sym = str(a.get("symbol"))
            if self.quotes is None or sym not in self._db_of:
                return []
            # the Databento gateway's FREE live 1 m mid bars only: never a paid fetch
            return self.quotes.ohlcv(self._db_of[sym], a.get("timeframe") or "1m",
                                     a.get("since"), a.get("limit"), max_cost_usd=0.0)
        raise ValueError(f"unknown read {what!r}")

    # ── persistence ──────────────────────────────────────────────────────────
    def _persist(self, fills: list) -> None:
        if not fills or self.dir is None:
            return
        try:
            with open(self.dir / FILLS_NAME, "a", encoding="utf-8") as f:
                for t in fills:
                    f.write(json.dumps(t) + "\n")
        except OSError as e:
            self.last_error = f"{FILLS_NAME}: {e}"
        self._save()

    def _save(self) -> None:
        if self.dir is None:
            return
        from atjte.reporting import atomic_write_json
        try:
            atomic_write_json(self.dir / STATE_NAME, {"updated": self._clock(),
                                                      **self.book.state()})
        except OSError as e:
            self.last_error = f"{STATE_NAME}: {e}"

    def _load(self) -> None:
        if self.dir is None:
            return
        try:
            self.book.restore(json.loads((self.dir / STATE_NAME).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        try:
            for line in (self.dir / FILLS_NAME).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.book.fills.append(json.loads(line))
        except (OSError, ValueError):
            pass
