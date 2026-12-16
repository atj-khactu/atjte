"""The Databento price reference (PRICE_REFERENCE = 'databento', 2026-12-01).

A READ-ONLY lease on a Databento gateway streaming ONE contract
(``REF_SYMBOL``, e.g. ``6EH7``), shaped like the gateway feed the engine's
IBKR reference reads (``get_ticker`` / ``ticker_age_s`` / ``public_ok`` /
``public_reason`` / ``ticker_error`` / ``counters``). ``inverse`` presents
``1 / price`` with bid and ask swapped: CME's euro future is dollars per
euro, OKX's USDC/EUR (and its EURUSD hedge, through the inverse MT5 client)
euros per dollar. The engine puts it in hedge terms by its measured offset,
which also absorbs the future's carry.

The only credential read is the Databento gateway's loopback token, by name
(``db_gateway_token``); the bot opens no Databento connection of its own.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from atjte.clients.base import Ticker

TOKEN_NAME = "db_gateway_token"
DEFAULT_PORT = 5670


class DatabentoRefFeed:
    def __init__(self, symbol: str, *, port: int = DEFAULT_PORT, token: str = "",
                 host: str = "127.0.0.1", client: str = "", inverse: bool = False,
                 on_ticker: Optional[Callable[[], None]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 quotes: Any = None, clock: Callable[[], float] = time.time) -> None:
        self.symbol = str(symbol).strip()
        self.inverse = bool(inverse)
        self._wake = on_ticker or (lambda: None)
        self._clock = clock
        self._lock = threading.Lock()
        self._last: Optional[tuple[float, float]] = None
        self._ticker_t = 0.0
        self.counters = {"tickers": 0}
        self.ticker_error: Optional[str] = None
        if quotes is None:
            from atjte.clients.gateway.base import gateway_token_for
            from atjte.gateways.exante.quotes import DatabentoQuotes
            where = f"port {int(port)}" if host in ("", "127.0.0.1") else f"{host}:{int(port)}"
            quotes = DatabentoQuotes(port=int(port), host=host or "127.0.0.1",
                                     client=client or "ref",
                                     token=token or gateway_token_for(host, int(port), TOKEN_NAME),
                                     gateway=where, log=log)
        self.quotes = quotes
        self.quotes.set_handler(self._on)

    # ── lifecycle ────────────────────────────────────────────────────────────
    def connect(self) -> None:
        self.quotes.start()
        self.quotes.subscribe(self.symbol)

    def disconnect(self) -> None:
        self.quotes.stop()

    # ── the push ─────────────────────────────────────────────────────────────
    def _on(self, sym: str, t: dict) -> None:
        if sym != self.symbol:
            return
        try:
            bid, ask = float(t["bid"]), float(t["ask"])
        except (KeyError, TypeError, ValueError):
            return
        if bid <= 0 or ask <= 0:
            return
        with self._lock:
            if self._last != (bid, ask):
                # age = how long the QUOTE has been unchanged (REF_STALE_S)
                self._last = (bid, ask)
                self._ticker_t = self._clock()
            self.counters["tickers"] += 1
        self._wake()

    # ── what the engine reads ────────────────────────────────────────────────
    def get_ticker(self) -> Optional[Ticker]:
        with self._lock:
            q = self._last
        if q is None:
            return None
        bid, ask = q
        if self.inverse:
            bid, ask = 1.0 / ask, 1.0 / bid
        return Ticker("databento", self.symbol, bid, ask)

    @property
    def ticker_age_s(self) -> float:
        return float("inf") if not self._ticker_t else self._clock() - self._ticker_t

    @property
    def public_reason(self) -> str:
        return self.quotes.problem(self.symbol) or ""

    @property
    def public_ok(self) -> bool:
        return not self.public_reason
