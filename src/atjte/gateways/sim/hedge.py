"""A SIMULATED hedge account behind the MT5 wire: the backend an
:class:`atjte.gateways.mt5.gateway.MT5Gateway` serves, so a bot hedges here
with the stock ``MT5GatewayClient`` exactly as on a real terminal.

Prices, symbol specs and bars come from a REAL MT5 gateway over a READ-ONLY
lease (the live IC Markets terminal's XAUUSD: the price the strategy's
signal reads); orders never reach it. A market order fills at once, whole,
at the touch (a buy at the ask, a sell at the bid). The account is a
HEDGING account (``margin_mode`` 2: one ticket per order, the gateway closes
the caller's opposite tickets first), in USD, with margin = lots × contract
size × price × ``margin_pct`` / 100. No swap, no stop-out (the margin level
is reported, never enforced). Cash, tickets and deals persist in
``sim_hedge_state.json`` in the gateway's folder.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from atjte.clients.base import (Account, Margin, Order, OrderSide, OrderStatus, OrderType,
                                Position, PositionSide)

STATE_NAME = "sim_hedge_state.json"
EPS = 1e-9
#: a tick older than this (by when it was READ) does not price a fill
TICK_STALE_S = 30.0


class SimHedgeBackend:
    name = "sim-mt5"

    def __init__(self, ref, *, start_cash_usd: float = 100000.0, margin_pct: float = 5.0,
                 commission_per_lot: float = 0.0, state_dir: Optional[Path] = None,
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.ref = ref                      # a read-only MT5GatewayClient (prices only)
        self.margin_pct = float(margin_pct)
        self.commission_per_lot = float(commission_per_lot)
        self.dir = Path(state_dir) if state_dir else None
        self._log = log or (lambda _m: None)
        self._clock = clock
        self._lock = threading.RLock()
        self.cash = float(start_cash_usd)
        self.tickets: dict[str, dict] = {}  # ticket -> {symbol, side, volume, price, magic, ...}
        self.deals: list[dict] = []
        self.next_id = 1
        self._specs: dict[str, dict] = {}
        self._load()

    # ── the terminal ─────────────────────────────────────────────────────────
    @property
    def is_connected(self) -> bool:
        return bool(getattr(self.ref, "ready", False))

    def connect(self) -> None:
        self.ref.connect()

    def reconnect(self) -> None:
        pass                                # the read-only lease reconnects itself

    def disconnect(self) -> None:
        self._save()
        try:
            self.ref.disconnect()
        except Exception:                               # noqa: BLE001
            pass

    def health(self) -> dict:
        up = self.is_connected
        reasons = [] if up else ["the price source (MT5 gateway, read-only) is not attached"]
        return {"ok": up, "reachable": up, "connected": up, "reasons": reasons,
                "simulated": True}

    # ── prices and specs: the real terminal's ────────────────────────────────
    def get_ticker(self, symbol: str):
        return self.ref.get_ticker(symbol)

    def get_symbol_specs(self, symbol: str) -> dict:
        s = self._specs.get(symbol)
        if s is None:
            s = self._specs[symbol] = dict(self.ref.get_symbol_specs(symbol))
        return s

    def symbol_names(self) -> list[str]:
        return sorted(self._specs)

    def rates(self, symbol: str, frm, to, timeframe: str = "M1") -> list[dict]:
        return self.ref.rates(symbol, frm, to, timeframe)

    def bar_open(self, symbol: str, timeframe: str = "H1"):
        return self.ref.bar_open(symbol, timeframe)

    def _cs(self, symbol: str) -> float:
        return float(self.get_symbol_specs(symbol)["contract_size"])

    def _mid(self, symbol: str) -> Optional[float]:
        try:
            t = self.ref.get_ticker(symbol)
        except Exception:                               # noqa: BLE001
            return None
        return (float(t.bid) + float(t.ask)) / 2.0 if t and t.bid and t.ask else None

    # ── the account ──────────────────────────────────────────────────────────
    def _upnl(self) -> Optional[float]:
        total = 0.0
        for t in self.tickets.values():
            mid = self._mid(t["symbol"])
            if mid is None:
                return None
            sign = 1.0 if t["side"] == "buy" else -1.0
            total += (mid - t["price"]) * t["volume"] * self._cs(t["symbol"]) * sign
        return total

    def _used(self) -> float:
        used = 0.0
        for t in self.tickets.values():
            px = self._mid(t["symbol"]) or t["price"]
            used += t["volume"] * self._cs(t["symbol"]) * px * self.margin_pct / 100.0
        return used

    def get_account(self) -> Account:
        with self._lock:
            upnl = self._upnl()
            eq = None if upnl is None else self.cash + upnl
            return Account(exchange=self.name, currency="USD", balance=self.cash, equity=eq,
                           balances={"USD": self.cash},
                           raw={"currency": "USD", "balance": self.cash, "equity": eq,
                                "margin": self._used(), "margin_mode": 2,
                                "margin_so_mode": 0, "margin_so_call": 100.0,
                                "margin_so_so": 50.0, "trade_allowed": True,
                                "trade_expert": True, "platform": "sim"})

    def get_margin(self) -> Margin:
        with self._lock:
            used = self._used()
            upnl = self._upnl()
            eq = None if upnl is None else self.cash + upnl
            return Margin(used=used, free=None if eq is None else eq - used,
                          level=(eq / used * 100.0) if (eq is not None and used) else None,
                          leverage=100.0 / self.margin_pct if self.margin_pct else None)

    def calc_margin(self, symbol: str, side: str, lots: float,
                    price: Optional[float] = None) -> Optional[float]:
        px = price or self._mid(symbol)
        return None if px is None else float(lots) * self._cs(symbol) * px * self.margin_pct / 100.0

    def calc_profit(self, symbol: str, side: str, lots: float, price_open: float,
                    price_close: float) -> Optional[float]:
        sign = 1.0 if str(side).lower() == "buy" else -1.0
        return (float(price_close) - float(price_open)) * float(lots) * self._cs(symbol) * sign

    # ── positions, deals ─────────────────────────────────────────────────────
    def _position(self, tid: str, t: dict) -> Position:
        mid = self._mid(t["symbol"])
        sign = 1.0 if t["side"] == "buy" else -1.0
        return Position(exchange=self.name, symbol=t["symbol"],
                        side=PositionSide.LONG if t["side"] == "buy" else PositionSide.SHORT,
                        size=t["volume"], entry_price=t["price"], current_price=mid,
                        unrealized_pnl=(None if mid is None else
                                        (mid - t["price"]) * t["volume"]
                                        * self._cs(t["symbol"]) * sign),
                        position_id=tid,
                        raw={"ticket": int(tid), "magic": t["magic"], "comment": t["comment"],
                             "time": int(t["time"]), "symbol": t["symbol"],
                             "volume": t["volume"], "price_open": t["price"],
                             "type": 0 if t["side"] == "buy" else 1, "sim": True})

    def get_positions(self, symbol: Optional[str] = None) -> list[Position]:
        with self._lock:
            return [self._position(tid, t) for tid, t in sorted(self.tickets.items(),
                                                               key=lambda kv: int(kv[0]))
                    if symbol is None or t["symbol"] == symbol]

    def history_deals(self, frm, to, symbol: Optional[str] = None) -> list[dict]:
        def ts(x):
            return x.timestamp() if isinstance(x, datetime) else float(x)
        lo, hi = ts(frm), ts(to)
        with self._lock:
            return [dict(d) for d in self.deals if lo <= d["time"] <= hi
                    and (symbol is None or d["symbol"] == symbol)]

    def get_trades(self, symbol: Optional[str] = None, since=None, limit: int = 100) -> list:
        return []

    def get_open_orders(self, symbol: Optional[str] = None) -> list:
        return []

    # ── orders ───────────────────────────────────────────────────────────────
    def place_order(self, symbol: str, side: OrderSide, amount: float,
                    order_type: OrderType = OrderType.MARKET, price: Optional[float] = None,
                    **kwargs: Any) -> Order:
        if order_type is not OrderType.MARKET:
            raise ValueError("the simulated hedge account takes MARKET orders only")
        t = self.ref.get_ticker(symbol)
        if t is None or not t.bid or not t.ask:
            raise ConnectionError(f"{symbol}: no price from the MT5 gateway — not filled")
        buy = side is OrderSide.BUY or str(side).lower().endswith("buy")
        px = float(t.ask if buy else t.bid)
        vol = round(float(amount), 8)
        magic = int(kwargs.get("magic") or 0)
        comment = str(kwargs.get("comment") or "")
        pos_id = kwargs.get("position")
        now = self._clock()
        with self._lock:
            oid = str(self.next_id)
            self.next_id += 1
            fee = self.commission_per_lot * vol
            cs = self._cs(symbol)
            if pos_id:
                tk = self.tickets.get(str(pos_id))
                if tk is None or tk["symbol"] != symbol or (tk["side"] == "buy") == buy:
                    raise ValueError(f"position {pos_id}: no opposite ticket on {symbol} to close")
                vol = min(vol, tk["volume"])
                sign = 1.0 if tk["side"] == "buy" else -1.0
                profit = (px - tk["price"]) * vol * cs * sign
                self.cash += profit - fee
                tk["volume"] = round(tk["volume"] - vol, 8)
                if tk["volume"] <= EPS:
                    self.tickets.pop(str(pos_id))
                entry, position = 1, str(pos_id)
            else:
                position = oid
                self.tickets[oid] = {"symbol": symbol, "side": "buy" if buy else "sell",
                                     "volume": vol, "price": px, "magic": magic,
                                     "comment": comment, "time": now}
                self.cash -= fee
                profit, entry = 0.0, 0
            self.deals.append({"ticket": int(oid), "order": int(oid), "time": now,
                               "time_msc": int(now * 1000), "type": 0 if buy else 1,
                               "entry": entry, "magic": magic, "position_id": int(position),
                               "volume": vol, "price": px, "profit": profit,
                               "commission": -fee, "swap": 0.0, "fee": 0.0,
                               "symbol": symbol, "comment": comment, "sim": True})
            self._save()
        self._log(f"sim hedge: {'BUY' if buy else 'SELL'} {vol:g} {symbol} @ {px:g} magic "
                  f"{magic}" + (f" (closes {pos_id}, profit {profit:+.2f})" if pos_id else ""))
        return Order(exchange=self.name, order_id=oid, symbol=symbol,
                     side=OrderSide.BUY if buy else OrderSide.SELL, type=OrderType.MARKET,
                     amount=vol, price=None, filled=vol, remaining=0.0,
                     status=OrderStatus.FILLED, timestamp=datetime.now(timezone.utc),
                     raw={"price": px, "volume": vol, "order": int(oid), "deal": int(oid),
                          "retcode": 10009, "position": int(position), "sim": True})

    def close_by(self, position_id: str, opposite_id: str) -> bool:
        return False

    def cancel_order(self, order_id: str, symbol: Optional[str] = None) -> bool:
        return False

    def modify_order(self, *a: Any, **k: Any):
        raise NotImplementedError("the simulated hedge account rests no orders")

    # ── persistence ──────────────────────────────────────────────────────────
    def _save(self) -> None:
        if self.dir is None:
            return
        from atjte.reporting import atomic_write_json
        try:
            atomic_write_json(self.dir / STATE_NAME, {
                "updated": self._clock(), "cash": self.cash, "tickets": self.tickets,
                "deals": self.deals[-5000:], "next_id": self.next_id})
        except OSError as e:
            self._log(f"sim hedge: cannot write {STATE_NAME}: {e}")

    def _load(self) -> None:
        if self.dir is None:
            return
        try:
            d = json.loads((self.dir / STATE_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.cash = float(d.get("cash", self.cash))
        self.tickets = {str(k): v for k, v in (d.get("tickets") or {}).items()}
        self.deals = list(d.get("deals") or [])
        self.next_id = max(self.next_id, int(d.get("next_id") or 1))
