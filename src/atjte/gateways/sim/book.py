"""The simulated venue's book, pure: orders, fills, positions and cash.

The fill model (quotes only: Databento's top of book, no trades, no depth):

- an order that CROSSES when it arrives (a buy at or above the ask, a sell at
  or below the bid) fills at once, whole, at the touch — a TAKER fill;
- a resting order fills, whole, at ITS OWN price once the opposite quote
  reaches it (a buy once the ask is at or below its price, a sell once the
  bid is at or above it) — a MAKER fill. A quote merely touching our level
  from our own side (the bid rising to our bid) fills nothing: no queue is
  modelled, so a fill needs the other side to come to us;
- no partial fills, no slippage beyond the touch, no latency.

Accounting is in the quote currency (USD), cash-flow style for every
instrument: a fill moves ``signed qty × price × contract size`` out of
cash plus its fee; equity = cash + Σ position × mark × contract size. For a
future that is exactly variation margin; for an option it is the premium
paid and the position's market value. Margin is a fixed amount per future
contract (``future_margin``) and nothing for a bought option.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

EPS = 1e-9


class Refused(ValueError):
    """An order the simulated venue does not take (the text says why)."""


@dataclass
class SimOrder:
    id: str
    account: str
    symbol: str
    side: str
    amount: float
    price: float
    cloid: str = ""
    post_only: bool = False
    reduce_only: bool = False
    filled: float = 0.0
    average: Optional[float] = None
    status: str = "open"            # open | closed | canceled
    ts_ms: int = 0

    def as_ccxt(self) -> dict:
        return {"id": self.id, "clientOrderId": self.cloid or None, "symbol": self.symbol,
                "side": self.side, "type": "limit", "price": self.price,
                "amount": self.amount, "filled": self.filled,
                "remaining": max(self.amount - self.filled, 0.0), "average": self.average,
                "status": self.status, "postOnly": self.post_only,
                "reduceOnly": self.reduce_only, "timestamp": self.ts_ms,
                "info": {"orderRef": self.cloid, "account": self.account, "sim": True}}


@dataclass
class Position:
    qty: float = 0.0                # signed contracts
    avg: float = 0.0                # average entry price


@dataclass
class SimBook:
    """One simulated venue. ``spec(symbol)`` gives ``(contract_size, kind)``
    (kind: 'future' | 'option'); ``fee(symbol)`` the fee per contract."""
    spec: Callable[[str], tuple]
    fee: Callable[[str], float]
    start_cash: dict = field(default_factory=dict)      # account -> USD
    future_margin: float = 0.0                          # USD per future contract
    clock: Callable[[], float] = time.time
    cash: dict = field(default_factory=dict)
    positions: dict = field(default_factory=dict)       # (account, symbol) -> Position
    realized: dict = field(default_factory=dict)        # account -> USD (gross of fees)
    fees_paid: dict = field(default_factory=dict)       # account -> USD
    orders: dict = field(default_factory=dict)          # id -> SimOrder
    fills: list = field(default_factory=list)           # ccxt trades, oldest first
    next_id: int = 1
    next_fill: int = 1

    def __post_init__(self) -> None:
        for a, c in self.start_cash.items():
            self.cash.setdefault(a, float(c))

    # ── helpers ──────────────────────────────────────────────────────────────
    def _ms(self) -> int:
        return int(self.clock() * 1000)

    def position(self, account: str, symbol: str) -> Position:
        return self.positions.setdefault((account, symbol), Position())

    def _crosses(self, side: str, price: float, bid: Optional[float],
                 ask: Optional[float]) -> bool:
        if side == "buy":
            return ask is not None and price >= ask - EPS
        return bid is not None and price <= bid + EPS

    def _closable(self, o: SimOrder) -> float:
        q = self.position(o.account, o.symbol).qty
        return max(-q, 0.0) if o.side == "buy" else max(q, 0.0)

    # ── orders ───────────────────────────────────────────────────────────────
    def place(self, account: str, symbol: str, side: str, amount: float, price: float, *,
              cloid: str = "", post_only: bool = False, reduce_only: bool = False,
              bid: Optional[float] = None, ask: Optional[float] = None
              ) -> tuple[SimOrder, list]:
        if side not in ("buy", "sell"):
            raise Refused(f"side {side!r}")
        if not amount > 0 or not price > 0:
            raise Refused(f"amount {amount} and price {price} must be > 0")
        if bid is None or ask is None:
            raise Refused(f"{symbol}: no quote yet — the simulated venue fills against "
                          f"the live book only")
        crosses = self._crosses(side, price, bid, ask)
        if post_only and crosses:
            raise Refused(f"post-only {side} at {price:g} would cross ({bid:g} / {ask:g}) "
                          f"(postWouldExecute)")
        o = SimOrder(str(self.next_id), account, symbol, side, float(amount), float(price),
                     cloid, post_only, reduce_only, ts_ms=self._ms())
        self.next_id += 1
        if reduce_only and self._closable(o) < amount - EPS:
            raise Refused(f"reduce-only {side} of {amount:g} {symbol}: the position is "
                          f"{self.position(account, symbol).qty:+g}")
        self.orders[o.id] = o
        fills = [self._fill(o, ask if side == "buy" else bid, "taker")] if crosses else []
        return o, fills

    def amend(self, order_id: str, price: float, amount: Optional[float] = None, *,
              bid: Optional[float] = None, ask: Optional[float] = None
              ) -> tuple[SimOrder, list]:
        o = self.orders.get(str(order_id))
        if o is None or o.status != "open":
            raise Refused(f"order {order_id} is not open")
        if amount is not None:
            if amount < o.filled - EPS:
                raise Refused(f"order {order_id}: {amount:g} is under what filled "
                              f"({o.filled:g})")
            o.amount = float(amount)
        crosses = self._crosses(o.side, price, bid, ask)
        if o.post_only and crosses:
            raise Refused(f"post-only {o.side} at {price:g} would cross ({bid:g} / {ask:g}) "
                          f"(postWouldExecute)")
        o.price = float(price)
        fills = ([self._fill(o, ask if o.side == "buy" else bid, "taker")]
                 if crosses else [])
        return o, fills

    def cancel(self, order_id: str) -> Optional[SimOrder]:
        o = self.orders.get(str(order_id))
        if o is not None and o.status == "open":
            o.status = "canceled"
        return o

    def open_orders(self, account: Optional[str] = None, symbol: Optional[str] = None) -> list:
        return [o for o in self.orders.values() if o.status == "open"
                and (account is None or o.account == account)
                and (symbol is None or o.symbol == symbol)]

    def on_quote(self, symbol: str, bid: Optional[float], ask: Optional[float]) -> list:
        """Resting orders the new quote reaches fill at their own price."""
        out = []
        for o in self.open_orders(symbol=symbol):
            if o.side == "buy" and ask is not None and ask <= o.price + EPS:
                out.append(self._fill(o, o.price, "maker"))
            elif o.side == "sell" and bid is not None and bid >= o.price - EPS:
                out.append(self._fill(o, o.price, "maker"))
        return [f for f in out if f is not None]

    # ── fills ────────────────────────────────────────────────────────────────
    def _fill(self, o: SimOrder, price: float, liquidity: str) -> Optional[dict]:
        qty = round(o.amount - o.filled, 8)
        if o.reduce_only:
            qty = min(qty, self._closable(o))
        if qty <= EPS:
            o.status = "canceled" if o.filled <= EPS else "closed"
            return None
        cs, _kind = self.spec(o.symbol)
        fee = round(self.fee(o.symbol) * qty, 6)
        signed = qty if o.side == "buy" else -qty
        pos = self.position(o.account, o.symbol)
        # realized PnL of the part that closes (reporting only: cash already
        # carries it through the cash-flow accounting)
        if pos.qty and (pos.qty > 0) != (signed > 0):
            closing = min(abs(signed), abs(pos.qty))
            pnl = (price - pos.avg) * closing * cs * (1.0 if pos.qty > 0 else -1.0)
            self.realized[o.account] = self.realized.get(o.account, 0.0) + pnl
        new = pos.qty + signed
        if abs(new) < EPS:
            pos.qty, pos.avg = 0.0, 0.0
        elif pos.qty == 0 or (pos.qty > 0) == (signed > 0):
            pos.avg = (pos.avg * abs(pos.qty) + price * abs(signed)) / abs(new)
            pos.qty = new
        elif (new > 0) != (pos.qty > 0):            # flipped through zero
            pos.qty, pos.avg = new, price
        else:
            pos.qty = new
        self.cash[o.account] = (self.cash.get(o.account, 0.0) - signed * price * cs - fee)
        self.fees_paid[o.account] = self.fees_paid.get(o.account, 0.0) + fee
        o.average = ((o.average or 0.0) * o.filled + price * qty) / (o.filled + qty)
        o.filled = round(o.filled + qty, 8)
        if o.filled >= o.amount - EPS:
            o.status = "closed"
        t = {"id": f"sim-{self.next_fill}", "order": o.id, "symbol": o.symbol,
             "side": o.side, "amount": qty, "price": price, "timestamp": self._ms(),
             "fee": {"cost": fee, "currency": "USD"}, "takerOrMaker": liquidity,
             "info": {"orderRef": o.cloid, "account": o.account, "sim": True}}
        self.next_fill += 1
        self.fills.append(t)
        return t

    # ── the account ──────────────────────────────────────────────────────────
    def equity(self, account: str, marks: dict) -> Optional[float]:
        """Cash + Σ position × mark × contract size; None while a held
        symbol has no mark."""
        total = self.cash.get(account, 0.0)
        for (a, sym), p in self.positions.items():
            if a != account or abs(p.qty) < EPS:
                continue
            m = marks.get(sym)
            if m is None:
                return None
            total += p.qty * m * self.spec(sym)[0]
        return total

    def margin(self, account: str) -> float:
        """Futures: ``future_margin`` per contract; bought options: none."""
        return sum(abs(p.qty) * self.future_margin for (a, sym), p in self.positions.items()
                   if a == account and abs(p.qty) > EPS and self.spec(sym)[1] == "future")

    # ── persistence ──────────────────────────────────────────────────────────
    def state(self) -> dict:
        return {"cash": self.cash, "realized": self.realized, "fees_paid": self.fees_paid,
                "positions": [{"account": a, "symbol": s, **asdict(p)}
                              for (a, s), p in self.positions.items() if abs(p.qty) > EPS],
                "next_id": self.next_id, "next_fill": self.next_fill}

    def restore(self, d: dict) -> None:
        """A saved state (open orders are NOT restored: a restart cancels them,
        as a real gateway's would be reaped)."""
        self.cash.update({k: float(v) for k, v in (d.get("cash") or {}).items()})
        self.realized.update(d.get("realized") or {})
        self.fees_paid.update(d.get("fees_paid") or {})
        for row in d.get("positions") or []:
            self.positions[(row["account"], row["symbol"])] = Position(float(row["qty"]),
                                                                       float(row["avg"]))
        self.next_id = max(self.next_id, int(d.get("next_id") or 1))
        self.next_fill = max(self.next_fill, int(d.get("next_fill") or 1))
