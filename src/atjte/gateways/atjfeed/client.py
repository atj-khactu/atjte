"""A bot's read-only lease on an ATJ Feed gateway: one symbol's aggregate as
a FAIR VALUE.

    from atjte.gateways.atjfeed.client import FeedReference

    ref = FeedReference("BTC/USDC", port=5680, on_quote=wake)
    ref.connect()
    ...
    px = ref.price(max_age_s=2.0)     # None while it is down, stale or unknown

The only credential read is the gateway's loopback token, by name
(``atjfeed_gateway_token`` in the workspace's ``env/.env``). A gateway that
is not up yet is waited for: the lease reconnects and re-subscribes.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from .config import DEFAULT_LISTEN_PORT, TOKEN_NAME

#: the lease's dead man's switch (a read-only lease holds no orders)
LEASE_DMS_S = 60.0


class FeedReference:
    def __init__(self, symbol: str, *, port: int = DEFAULT_LISTEN_PORT, token: str = "",
                 client: str = "", host: str = "127.0.0.1",
                 on_quote: Optional[Callable[[], None]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time, lease=None) -> None:
        self.symbol = str(symbol).strip()
        self.port = int(port)
        self._wake = on_quote or (lambda: None)
        self._clock = clock
        self._lock = threading.Lock()
        self._quote: Optional[dict] = None
        self._recv_t = 0.0
        self.counters = {"quotes": 0}
        if lease is None:
            from atjte.clients.gateway.base import gateway_token_for
            from atjte.gateways.hyperliquid.client import HlGatewayClient
            lease = HlGatewayClient(client or "feed_ref", "", "", host=host, port=self.port,
                                    token=token or gateway_token_for(host, self.port, TOKEN_NAME),
                                    dms_s=LEASE_DMS_S, on_ticker=self._on, log=log,
                                    readonly=True, request_timeout_s=10.0)
        self.lease = lease

    # ── lifecycle ────────────────────────────────────────────────────────────
    def connect(self) -> None:
        self.lease.start(wait_s=0.0)
        try:
            self.lease.subscribe(self.symbol)
        except Exception:                                   # noqa: BLE001  (not connected yet)
            pass                    # remembered: sent again once the lease connects

    def disconnect(self) -> None:
        try:
            self.lease.stop()
        except Exception:                                   # noqa: BLE001
            pass

    # ── the push ─────────────────────────────────────────────────────────────
    def _on(self, t: dict) -> None:
        if str(t.get("symbol") or "") != self.symbol:
            return
        try:
            px = float(t["last"])
        except (KeyError, TypeError, ValueError):
            return
        if not px > 0:
            return
        with self._lock:
            self._quote = t
            self._recv_t = self._clock()
            self.counters["quotes"] += 1
        self._wake()

    # ── what a strategy reads ────────────────────────────────────────────────
    def age_s(self) -> Optional[float]:
        """Seconds since the last quote arrived (None = none yet)."""
        with self._lock:
            return None if self._quote is None else self._clock() - self._recv_t

    def quote(self) -> Optional[dict]:
        with self._lock:
            return None if self._quote is None else dict(self._quote)

    def problem(self, max_age_s: float = 2.0) -> str:
        """Why the fair value cannot be priced against now, or ""."""
        lease = self.lease
        if not lease.connected:
            return (f"not attached to the ATJ Feed gateway on port {self.port} "
                    f"({lease.reason or 'connecting'})")
        err = ((lease.session or {}).get("quote_errors") or {}).get(self.symbol)
        if err:
            return f"the feed refused {self.symbol}: {err}"
        age = self.age_s()
        if age is None:
            return f"no {self.symbol} quote from the feed yet"
        if age > max_age_s:
            return f"the feed's {self.symbol} quote is {age:.1f} s old (limit {max_age_s:g} s)"
        return ""

    def price(self, max_age_s: float = 2.0) -> Optional[float]:
        """The fair value, or None while :meth:`problem` names a reason."""
        if self.problem(max_age_s):
            return None
        q = self.quote()
        return float(q["last"]) if q else None

    def status(self) -> dict:
        q = self.quote() or {}
        return {"source": "atjfeed", "symbol": self.symbol, "port": self.port,
                "connected": bool(self.lease.connected), "problem": self.problem(),
                "price": q.get("last"), "age_s": self.age_s(),
                "n_used": (q.get("info") or {}).get("n_used"),
                "counters": dict(self.counters)}
