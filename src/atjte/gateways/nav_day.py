"""The account's NAV over the day, net of the money moved in or out.

The day is the WORKSPACE's (:mod:`atjte.clock`: the timezone set on the
panel's Settings page, the bots' risk day too), read when the gateway
starts; UTC when it has none (``tz`` given: that one).

Beside each account in ``account_state.json`` (:mod:`.accounts`) a gateway
can publish ``nav_day``:

- ``nav0``: the account's NAV at the day's first snapshot (taken within
  ``accounts_every_s`` of 00:00 UTC while the gateway runs; a gateway started
  later in the day takes it at its start, and ``since`` says when);
- ``flows``: the transfers in and out of the account since then, each
  valued in the NAV's currency at the coin's rate now;
- ``pnl`` = NAV now − ``nav0`` − the net of the flows (a deposit is not a
  gain, a withdrawal not a loss).

The NAV is the venue's own whole-account figure where it states one (OKX's
``totalEq``, USD: every coin at its USD value). The flows are the venue's
ledger entries of type transfer / deposit / withdrawal — on OKX the trading
account's bills of type 1, which is how money reaches or leaves it (a
deposit lands in the FUNDING account and is then transferred). ``nav0`` and
the flows are kept in ``nav_day.json`` in the gateway's folder, so a restart
keeps the day's opening figure.

``usd_per``: the USD rate of each coin held (OKX's own, read with the
transfers), so a page can show the figures in another currency.

Each CLOSED day is kept too (``history``, published as ``nav_history``): its
``nav0``, ``nav_close`` (the next day's first snapshot: the NAV at midnight),
its flows' net and ``pnl`` = nav_close − nav0 − flows. A day the gateway was
not running across its midnight has no close: it is not kept.

Pure apart from the file and the injected ledger read (unit-tested).
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

NAME = "nav_day.json"
#: how often the ledger is read for new transfers
FLOWS_EVERY_S = 60.0
#: ledger entry types that move money in or out of the account
FLOW_TYPES = frozenset({"transfer", "deposit", "withdrawal"})
#: closed days kept per account
HISTORY_KEPT = 400
#: coins taken at par with the USD when the venue states no rate for them
PAR = frozenset({"USD", "USDT", "USDC"})


def day_of(t: float, tz=None) -> str:
    """The date of *t* in *tz* (None: UTC)."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz or timezone.utc).strftime("%Y-%m-%d")


def day_start(t: float, tz=None) -> float:
    """The midnight in *tz* (None: UTC) that starts *t*'s day."""
    from datetime import datetime, timezone
    d = datetime.fromtimestamp(t, tz or timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def workspace_zone(folder: Path):
    """The workspace timezone of the gateway in *folder* (None: UTC)."""
    try:
        from atjte import clock
        from atjte import workspace as W
        return clock.zone(W.current(Path(folder)))
    except Exception:                                        # noqa: BLE001
        return None


def _num(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def usd_rates(raw_balance_info: Any) -> dict[str, float]:
    """USD per unit of each coin, from OKX's balance details (``eqUsd / eq``)."""
    out: dict[str, float] = {}
    data = raw_balance_info.get("data") if isinstance(raw_balance_info, dict) else None
    d = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
    for row in d.get("details") or []:
        eq, usd = _num(row.get("eq")), _num(row.get("eqUsd"))
        if eq and usd is not None:
            out[str(row.get("ccy") or "").upper()] = usd / eq
    return out


def flow_of(entry: dict, rates: dict[str, float]) -> Optional[dict]:
    """A ledger entry as a flow (signed: + into the account), or None when
    it moves no money in or out."""
    if str(entry.get("type") or "").lower() not in FLOW_TYPES:
        return None
    amt, t = _num(entry.get("amount")), _num(entry.get("timestamp"))
    if amt is None or t is None:
        return None
    direction = str(entry.get("direction") or "").lower()
    if direction == "out":
        amt = -abs(amt)
    elif direction == "in":
        amt = abs(amt)
    ccy = str(entry.get("currency") or "").upper()
    rate = rates.get(ccy, 1.0 if ccy in PAR else None)
    return {"id": str(entry.get("id") or f"{t}|{ccy}|{amt}"), "t": t / 1000.0, "ccy": ccy,
            "amount": amt, "usd": amt * rate if rate is not None else None,
            "type": str(entry.get("type") or "").lower()}


class NavDay:
    """Keeps each account's day: ``annotate(body)`` adds ``nav_day`` to every
    account of a :mod:`.accounts` snapshot. ``ledger(account, since_ms)``
    returns the venue's ledger entries (CCXT's ``fetch_ledger`` shape);
    ``rates(account)`` the USD rate of each coin (:func:`usd_rates`)."""

    def __init__(self, folder: Path, ledger: Callable[[str, int], list], *,
                 rates: Callable[[str], dict] = lambda _a: {},
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time, tz=...) -> None:
        self.path = Path(folder) / NAME
        #: the day's timezone: the workspace's (None: UTC)
        self.tz = workspace_zone(folder) if tz is ... else tz
        self.ledger = ledger
        self.rates = rates
        #: how often the transfers are read (a gateway risk drawdown limit
        #: reads them at every snapshot: :mod:`.risk`)
        self.flows_every_s = FLOWS_EVERY_S
        self._log = log or (lambda _m: None)
        self._clock = clock
        self._flows_t: dict[str, float] = {}
        self._last_err: dict[str, str] = {}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            self.days: dict[str, dict] = (doc.get("accounts") or {}) if isinstance(doc, dict) else {}
            self.history: dict[str, list] = ((doc.get("history") or {})
                                             if isinstance(doc, dict) else {})
        except (OSError, ValueError):
            self.days = {}
            self.history = {}

    def annotate(self, body: dict) -> dict:
        now = self._clock()
        changed = False
        for acc in body.get("accounts") or []:
            name = str(acc.get("account") or "")
            nav = _num(acc.get("equity"))
            if not name or nav is None:
                continue
            d = self.days.get(name)
            if d is not None and d.get("day") != day_of(now, self.tz):
                self._close_day(name, d, nav, now)
            if d is None or d.get("day") != day_of(now, self.tz):
                d = self.days[name] = {"day": day_of(now, self.tz), "since": now, "nav0": nav,
                                       "currency": acc.get("equity_ccy") or "USD",
                                       "flows": {}}
                self._flows_t.pop(name, None)
                changed = True
            if now - self._flows_t.get(name, 0.0) >= self.flows_every_s:
                self._flows_t[name] = now
                changed |= self._read_flows(name, d, acc, now)
            flows = [f for f in d["flows"].values() if f["t"] >= d["since"]]
            net = sum(f["usd"] for f in flows if f["usd"] is not None)
            acc["nav_day"] = {
                "day": d["day"], "since": d["since"], "currency": d["currency"],
                "tz": self.tz_name(),
                "midnight": d["since"] - day_start(d["since"], self.tz) <= 120,
                "nav0": d["nav0"], "nav": nav, "flows_net": net,
                "flows": sorted(flows, key=lambda f: f["t"]),
                "unpriced": sorted({f["ccy"] for f in flows if f["usd"] is None}),
                "pnl": nav - d["nav0"] - net,
                "usd_per": d.get("usd_per") or {},
                "flows_error": self._last_err.get(name) or None}
            acc["nav_history"] = self.history.get(name) or []
        if changed:
            self._save()
        return body

    def tz_name(self) -> str:
        return str(getattr(self.tz, "key", None) or self.tz or "UTC")

    def _close_day(self, name: str, d: dict, nav: float, now: float) -> None:
        """The day *d* is over: its last transfers read, then kept with this
        first snapshot of the new day as its close (only when that is the
        very next day: a gap has no midnight NAV)."""
        start = float(d.get("since") or now)
        self._read_flows(name, d, {}, now, since=day_start(start, self.tz), until=day_start(now, self.tz))
        if day_of(day_start(now, self.tz) - 1, self.tz) != d.get("day"):
            return                                   # the gateway was off across a midnight
        flows = [f for f in (d.get("flows") or {}).values() if f["t"] >= start]
        net = sum(f["usd"] for f in flows if f["usd"] is not None)
        row = {"day": d["day"], "since": start, "currency": d.get("currency") or "USD",
               "midnight": start - day_start(start, self.tz) <= 120,
               "nav0": d["nav0"], "nav_close": nav, "close_t": now,
               "flows_net": net, "flows": len(flows),
               "unpriced": sorted({f["ccy"] for f in flows if f["usd"] is None}),
               "pnl": nav - d["nav0"] - net,
               # the rates at the close: the figures in another currency
               "usd_per": d.get("usd_per") or {}}
        hist = [r for r in self.history.get(name) or [] if r.get("day") != row["day"]]
        self.history[name] = (hist + [row])[-HISTORY_KEPT:]
        self._log(f"nav day: {name}: {row['day']} closed: NAV {row['nav0']:,.2f} -> "
                  f"{nav:,.2f}, transfers {net:+,.2f}, PnL {row['pnl']:+,.2f} {row['currency']}")

    def _read_flows(self, name: str, d: dict, acc: dict, now: float,
                    since: Optional[float] = None, until: Optional[float] = None) -> bool:
        since = day_start(now, self.tz) if since is None else since
        try:
            rows = self.ledger(name, int(since * 1000)) or []
        except Exception as e:                               # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:200]
            if msg != self._last_err.get(name):
                self._log(f"nav day: {name}: transfers not read ({msg})")
            self._last_err[name] = msg
            return False
        self._last_err.pop(name, None)
        try:
            rates = self.rates(name) or {}
        except Exception:                                    # noqa: BLE001
            rates = {}
        changed = False
        if rates and until is None:                           # today's: kept for the close
            d["usd_per"] = {k: round(v, 8) for k, v in rates.items()}
        for e in rows:
            f = flow_of(e, rates) if isinstance(e, dict) else None
            if f is None or f["t"] < since or f["id"] in d["flows"] \
                    or (until is not None and f["t"] >= until):
                continue
            d["flows"][f["id"]] = f
            changed = True
            self._log(f"nav day: {name}: {f['type']} {f['amount']:+,.2f} {f['ccy']}"
                      + (f" ({f['usd']:+,.2f} {d['currency']})" if f["usd"] is not None else ""))
        return changed

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".nav_day.")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"accounts": self.days, "history": self.history}, fh, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            self._log(f"nav day: {NAME} not saved ({e})")


def okx_bill(row: dict) -> Optional[dict]:
    """An OKX bill (``/api/v5/account/bills``) as a CCXT ledger entry."""
    chg, t = _num(row.get("balChg")), _num(row.get("ts"))
    if chg is None or t is None or not chg:
        return None
    return {"id": str(row.get("billId") or ""), "type": "transfer" if str(row.get("type")) == "1"
            else str(row.get("type") or ""), "direction": "in" if chg > 0 else "out",
            "amount": abs(chg), "currency": str(row.get("ccy") or ""), "timestamp": int(t)}


def okx_ledger(read: Callable[[str, str, dict], Any]) -> Callable[[str, int], list]:
    """The trading account's transfer bills (type 1) since *since_ms*, read
    from OKX's bills endpoint itself, paged back by bill id (newest first)."""
    def ledger(account: str, since_ms: int) -> list:
        out: list = []
        req = {"type": "1", "begin": str(since_ms), "limit": "100"}
        for _ in range(10):
            raw = read(account, "private_get_account_bills", {"a": [req]}) or {}
            rows = raw.get("data") if isinstance(raw, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError(f"OKX bills: unexpected answer {str(raw)[:120]}")
            out += [e for e in (okx_bill(r) for r in rows if isinstance(r, dict)) if e]
            if len(rows) < 100:
                break
            req = {**req, "after": str(rows[-1].get("billId") or "")}
        return out
    return ledger
