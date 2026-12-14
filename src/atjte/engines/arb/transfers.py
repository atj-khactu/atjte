"""Deposits and withdrawals on a SPOT Quote exchange account (2026-12-02).

A spot account's balances move for two reasons: the bot's fills, and money
moved in or out (a deposit, a withdrawal, a transfer between sub-accounts).
The fill record only knows the first, so every replay built on it - the
report's daily PnL, the panel's today's realized - went wrong the moment
money moved: USDC/EUR's two USDC deposits on 2026-12-01/02 put the replay
77,000 USDC away from what OKX held, and the day read +19 and +66 USD where
the bot's own book said +89.

:class:`TransferWatch` compares each balance read with the last one and the
fills booked in between. What the fills do not explain, if it is big enough
and still there on the next read (a fill booked on the other side of a read
undoes itself), is a TRANSFER: the engine writes it to the report beside the
fills (``kind: "transfer"``), and the replays move the position by it at the
market price with no profit or loss.

The reference balances are kept in a small file, so a deposit made while the
bot is stopped is found at the next start (the fills the bot missed while
stopped are booked by its catch-up, and the watch waits for a second read
before it decides)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Iterable, Optional

#: a residual counts as a transfer only from this size (USD) ...
MIN_USD = 100.0
#: ... or this share of the account, whichever is larger
MIN_SHARE = 0.002
#: ... and only once it has stood this long (s): a fill the bot books a few
#: seconds after the balance read shows it is NOT a transfer (2026-12-02:
#: USDC/EUR wrote three 10,000 USDC buy / sell pairs ~5 s apart)
CONFIRM_S = 60.0


def transfer_record(venue: str, symbol: str, *, ts: float, asset: str, amount: float,
                    price: Optional[float], usd: Optional[float],
                    source: str = "balances") -> dict:
    """One deposit (+) or withdrawal (-) of ``amount`` of ``asset`` as a
    report record. ``price`` = the pair's mid (quote per base) when it was
    found: a BASE transfer moves the replays' position at that price."""
    rec = {"kind": "transfer", "venue": venue, "symbol": symbol, "ts": float(ts),
           "asset": str(asset), "amount": float(amount), "source": source}
    if price:
        rec["price"] = float(price)
    if usd is not None:
        rec["usd"] = float(usd)
    return rec


def transfers_as_fills(records: Iterable[dict], symbol: str) -> list[dict]:
    """The BASE-asset transfers of ``symbol`` as fill-shaped dicts for an
    average-cost replay (``transfer: True``: the position moves, nothing is
    realized). A quote-currency transfer moves no position: left out."""
    base = str(symbol or "").split(":")[0].split("/")[0]
    out = []
    for r in records or ():
        if r.get("kind") != "transfer" or str(r.get("asset")) != base:
            continue
        if r.get("symbol") not in (None, "", symbol):
            continue
        amt, px = float(r.get("amount") or 0.0), float(r.get("price") or 0.0)
        if not amt or px <= 0:
            continue
        out.append({"ts": float(r["ts"]), "side": "buy" if amt > 0 else "sell",
                    "amount": abs(amt), "price": px, "fee_usd": 0.0,
                    "transfer": True, "symbol": symbol})
    return out


class TransferWatch:
    """See the module docstring. Pure apart from its state file; the
    engine feeds it fills (:meth:`on_fill`) and balance reads
    (:meth:`on_balances`) and writes what :meth:`on_balances` returns."""

    def __init__(self, base: str, quote: str, state_file: Optional[Path] = None,
                 min_usd: float = MIN_USD, min_share: float = MIN_SHARE,
                 confirm_s: float = CONFIRM_S,
                 log: Callable[[str], None] = lambda _m: None) -> None:
        self.base, self.quote = str(base), str(quote)
        self.state_file = Path(state_file) if state_file else None
        self.min_usd, self.min_share = float(min_usd), float(min_share)
        self.confirm_s = float(confirm_s)
        self._log = log
        self.ref: Optional[dict] = self._load()
        self.fills: list[tuple[float, float, float]] = []   # (ts, d base, d quote)
        self.pending: Optional[dict] = None

    # ── state ────────────────────────────────────────────────────────────────
    def _load(self) -> Optional[dict]:
        if not self.state_file:
            return None
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            if d.get("base_ccy") == self.base and d.get("quote_ccy") == self.quote:
                return {"ts": float(d["ts"]), "base": float(d["base"]),
                        "quote": float(d["quote"])}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _save(self) -> None:
        if not self.state_file or not self.ref:
            return
        try:
            tmp = self.state_file.with_name(self.state_file.name + ".tmp")
            tmp.write_text(json.dumps({**self.ref, "base_ccy": self.base,
                                       "quote_ccy": self.quote}), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    # ── inputs ───────────────────────────────────────────────────────────────
    def seed_fills(self, fills: Iterable[dict]) -> None:
        """The fills already on file since the reference read (a start):
        what the bot traded while it was not watching."""
        since = self.ref["ts"] if self.ref else None
        for f in fills or ():
            ts = float(f.get("ts") or 0.0)
            if since is not None and ts > since:
                self.on_fill(ts, str(f.get("side")), float(f.get("amount") or 0.0),
                             float(f.get("price") or 0.0))

    def on_fill(self, ts: float, side: str, amount: float, price: float) -> None:
        s = 1.0 if side == "buy" else -1.0
        self.fills.append((float(ts), s * float(amount), -s * float(amount) * float(price)))

    def on_quote_adjust(self, ts: float, d_quote: float) -> None:
        """A booked fill's price corrected afterwards (an inferred fill's
        venue trade): only the quote side moves."""
        self.fills.append((float(ts), 0.0, float(d_quote)))

    def on_balances(self, ts: float, base_total: float, quote_total: float, *,
                    base_usd: float, quote_usd: float, nav_usd: Optional[float],
                    mid: Optional[float], venue: str = "", symbol: str = "") -> list[dict]:
        """One balance read; returns the transfer records it confirms (empty
        almost always)."""
        cur = {"ts": float(ts), "base": float(base_total), "quote": float(quote_total)}
        if self.ref is None:
            self._advance(cur)
            return []
        db = sum(b for t, b, _q in self.fills if self.ref["ts"] < t <= ts)
        dq = sum(q for t, _b, q in self.fills if self.ref["ts"] < t <= ts)
        rb = cur["base"] - self.ref["base"] - db
        rq = cur["quote"] - self.ref["quote"] - dq
        floor = max(self.min_usd, self.min_share * float(nav_usd or 0.0))
        usd = abs(rb) * float(base_usd or 0.0) + abs(rq) * float(quote_usd or 0.0)
        if usd < floor:
            self.pending = None
            self._advance(cur)
            return []
        p = self.pending
        same = (p is not None
                and abs(rb - p["rb"]) * float(base_usd or 0.0)
                + abs(rq - p["rq"]) * float(quote_usd or 0.0) < 0.5 * floor)
        if not same:
            self.pending = {"ts": float(ts), "rb": rb, "rq": rq}
            return []
        if float(ts) - p["ts"] < self.confirm_s:
            return []                   # still there, not for long enough yet
        out = []
        for code, amt, px_usd in ((self.base, rb, base_usd), (self.quote, rq, quote_usd)):
            if abs(amt) * float(px_usd or 0.0) >= 0.5 * floor:
                out.append(transfer_record(
                    venue, symbol, ts=p["ts"], asset=code, amount=round(amt, 8),
                    price=mid if code == self.base else None,
                    usd=round(amt * float(px_usd or 0.0), 4)))
        self.pending = None
        self._advance(cur)
        return out

    def _advance(self, cur: dict) -> None:
        self.ref = cur
        self.fills = [f for f in self.fills if f[0] > cur["ts"]]
        self._save()
