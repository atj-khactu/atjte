"""The gateway's own risk limits: a second line of safety behind each bot's.

A bot keeps its own daily limits (``MAX_DAILY_DRAWDOWN_USD``, the daily
volume cap) from its own book. The gateway holds the account's keys and
every order of every bot on the account passes through it, so it can keep
limits of its own, from figures the bots never compute:

- **max daily drawdown**: the ACCOUNT's PnL of the day (:mod:`.nav_day`:
  the venue's own NAV now − the NAV at the day's start − the money moved in
  or out) this far below the day's high. USD, or ``'1%'`` of the day's
  opening NAV. Read from the account snapshots (every ``accounts_every_s``);
- **max daily volume** and **max hourly volume**: the notional of the
  account's fills (USD), from the fills the gateway routes to its bots —
  the day's, and the last 60 minutes'.

A limit reached HALTS the account: every order this gateway's bots own on
it is cancelled, and every place and amend is refused with a
:data:`MARKER` refusal (``error_type`` ``risk_halt``) — cancels always pass.
The bots read that refusal and stop trading themselves
(:func:`atjte.gateways.fix.client.risk_halt`). The halt is saved
(``risk_state.json``), so a gateway restart keeps it; it lifts at the next
day (the workspace's timezone, as :mod:`.nav_day`) or when the operator
resets it on the panel (``risk_reset.signal`` in the gateway's folder).

The drawdown is confirmed, never taken from one read: the day's high counts
a PnL only when :data:`CONFIRM_SAMPLES` snapshots in a row were all at least
that (the lowest of them), and a breach must hold as long (the highest of
them). A deposit read in the NAV a snapshot before its transfer is read
(or the other way around) is one odd sample, so it neither raises the high
nor trips the limit. The transfers are read at every snapshot while a
drawdown limit is set (:attr:`atjte.gateways.nav_day.NavDay.flows_every_s`).

``gateway.json`` keys (all optional; empty = that limit off)::

    "risk_max_daily_drawdown": "1%",      # or a USD amount
    "risk_max_daily_volume_usd": 75000000,
    "risk_max_hourly_volume_usd": 10000000

Pure apart from the state file and the callbacks (unit-tested).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

STATE_NAME = "risk_state.json"
RESET_NAME = "risk_reset.signal"
#: the gateway.json keys this module owns
KEYS = frozenset({"risk_max_daily_drawdown", "risk_max_daily_volume_usd",
                  "risk_max_hourly_volume_usd"})
#: a refusal carries this, so a bot (and a person reading its log) knows it
#: is the gateway's risk limit and not the venue's
MARKER = "GATEWAY RISK HALT"
ERROR_TYPE = "risk_halt"
#: snapshots in a row a drawdown figure must hold (see the module's doc)
CONFIRM_SAMPLES = 3
HOUR_S = 3600.0
#: a fill id is remembered this long (a fill re-sent after a reconnect is
#: counted once)
SEEN_KEPT = 5000
#: the share of a limit that sends a warning (once a day per limit)
WARN_AT = 0.8
#: no NAV for this long while a drawdown limit is set: a warning
NAV_STALE_S = 300.0
#: quote currencies counted at par with the USD when no rate is known
PAR = frozenset({"USD", "USDT", "USDC"})


class RiskConfigError(ValueError):
    pass


def _parse_drawdown(v: Any) -> Optional[str | float]:
    if v is None or v == "" or v is False:
        return None
    text = str(v).strip()
    if text.endswith("%"):
        try:
            pct = float(text[:-1])
        except ValueError:
            raise RiskConfigError("risk_max_daily_drawdown: a USD amount or a % "
                                  "such as 1%") from None
        if not 0 < pct < 100:
            raise RiskConfigError("risk_max_daily_drawdown: a % between 0 and 100")
        return f"{pct:g}%"
    try:
        x = float(text)
    except ValueError:
        raise RiskConfigError("risk_max_daily_drawdown: a USD amount or a % "
                              "such as 1%") from None
    if x <= 0:
        raise RiskConfigError("risk_max_daily_drawdown: more than 0")
    return x


def _parse_usd(key: str, v: Any) -> Optional[float]:
    if v is None or v == "" or v is False:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise RiskConfigError(f"{key}: a USD amount") from None
    if x <= 0:
        raise RiskConfigError(f"{key}: more than 0")
    return x


@dataclass(frozen=True)
class RiskLimits:
    drawdown: Optional[str | float] = None       # USD, or "1%" of the day's opening NAV
    daily_volume: Optional[float] = None         # USD
    hourly_volume: Optional[float] = None        # USD

    @property
    def any(self) -> bool:
        return any(x is not None for x in (self.drawdown, self.daily_volume,
                                           self.hourly_volume))

    def drawdown_usd(self, nav0: Optional[float]) -> Optional[float]:
        """The drawdown limit in USD: None while off, or while a % has no
        opening NAV to be a share of."""
        d = self.drawdown
        if d is None:
            return None
        if isinstance(d, str):
            pct = float(d[:-1])
            return nav0 * pct / 100.0 if nav0 and nav0 > 0 else None
        return float(d)

    def as_dict(self) -> dict:
        return {"max_daily_drawdown": self.drawdown,
                "max_daily_volume_usd": self.daily_volume,
                "max_hourly_volume_usd": self.hourly_volume}


def settings(raw: dict, error: Callable[[str], Exception] = RiskConfigError) -> RiskLimits:
    """The limits a gateway.json dict sets; ``error`` builds the config
    module's own exception for a bad value."""
    try:
        return RiskLimits(
            drawdown=_parse_drawdown(raw.get("risk_max_daily_drawdown")),
            daily_volume=_parse_usd("risk_max_daily_volume_usd",
                                    raw.get("risk_max_daily_volume_usd")),
            hourly_volume=_parse_usd("risk_max_hourly_volume_usd",
                                     raw.get("risk_max_hourly_volume_usd")))
    except RiskConfigError as e:
        raise error(str(e)) from None


def quote_of(symbol: str) -> str:
    """``USDC/EUR`` -> ``EUR``; ``BTC/USDT:USDT`` -> ``USDT``."""
    s = str(symbol or "")
    if "/" not in s:
        return ""
    return s.split("/", 1)[1].split(":", 1)[0].upper()


def fill_notional(trade: dict) -> Optional[float]:
    """A CCXT trade's notional in its quote currency (``cost``, else
    amount × price), None when it has neither."""
    for k in ("cost",):
        try:
            v = trade.get(k)
            if v not in (None, ""):
                return abs(float(v))
        except (TypeError, ValueError):
            pass
    try:
        return abs(float(trade["amount"]) * float(trade["price"]))
    except (KeyError, TypeError, ValueError):
        return None


def day_of(t: float, tz=None) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz or timezone.utc).strftime("%Y-%m-%d")


def _new_day(day: str) -> dict:
    return {"day": day, "volume": 0.0, "hour": [], "peak": 0.0, "pnl": None,
            "drawdown": None, "nav0": None, "nav_t": None, "samples": [],
            "halted": None, "halted_t": None, "warned": [], "unpriced": []}


class GatewayRisk:
    """One gateway's limits over its accounts.

    - :meth:`gate` before every place and amend (raises the refusal);
    - :meth:`on_fill` for every fill the gateway routes;
    - :meth:`on_snapshot` with each account snapshot :mod:`.nav_day`
      annotated (the drawdown);
    - :meth:`reset` from the panel's reset signal.

    ``cancel(account)`` takes every bot order on the account down;
    ``notify(level, title, text, key)`` sends an alert
    (:func:`atjte.notify.send`); ``rates(account)`` the USD rate of each
    coin (``{"EUR": 1.17}``); ``refusal(text)`` builds the exception
    :meth:`gate` raises (the gateway's own ``GatewayRefusal``).
    """

    def __init__(self, folder: Optional[Path], limits: RiskLimits, *,
                 name: str = "gateway",
                 cancel: Callable[[str], Any] = lambda _a: None,
                 notify: Optional[Callable[..., Any]] = None,
                 rates: Callable[[str], dict] = lambda _a: {},
                 refusal: Callable[[str], Exception] = RuntimeError,
                 log: Optional[Callable[[str], None]] = None,
                 clock: Callable[[], float] = time.time, tz=...,
                 confirm_samples: int = CONFIRM_SAMPLES,
                 cancel_async: bool = True) -> None:
        self.limits = limits
        self.name = name
        self.path = Path(folder) / STATE_NAME if folder else None
        self.reset_path = Path(folder) / RESET_NAME if folder else None
        if tz is ...:
            from .nav_day import workspace_zone
            tz = workspace_zone(folder) if folder else None
        self.tz = tz
        self._cancel = cancel
        self._notify = notify or (lambda *_a, **_k: None)
        self._rates = rates
        self._refusal = refusal
        self._log = log or (lambda _m: None)
        self._clock = clock
        self.confirm_samples = max(1, int(confirm_samples))
        self._cancel_async = cancel_async
        self._lock = threading.RLock()
        self._seen: deque = deque(maxlen=SEEN_KEPT)
        self._seen_set: set = set()
        self._saved_t = 0.0
        self.accounts: dict[str, dict] = {}
        self._load()

    # ── state ────────────────────────────────────────────────────────────────
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for name, d in (doc.get("accounts") or {}).items():
            if isinstance(d, dict) and d.get("day"):
                self.accounts[str(name)] = {**_new_day(str(d["day"])), **d}

    def _save(self, force: bool = True) -> None:
        if self.path is None:
            return
        now = self._clock()
        if not force and now - self._saved_t < 10.0:
            return
        self._saved_t = now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".risk_state.")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"limits": self.limits.as_dict(), "accounts": self.accounts},
                          fh, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            self._log(f"risk: {STATE_NAME} not saved ({e})")

    def _day(self, account: str, now: float) -> dict:
        """The account's day, rolled at the workspace's midnight: a new day
        lifts a halt (and says so)."""
        today = day_of(now, self.tz)
        d = self.accounts.get(account)
        if d is None or d.get("day") != today:
            if d is not None and d.get("halted"):
                self._log(f"risk: {account}: a new day ({today}) — the halt of "
                          f"{d['day']} is lifted")
                self._notify("info", f"{self.name}: risk halt lifted",
                             f"{account}: a new day ({today}); orders are accepted again",
                             key=self._key(account), resolve=True)
            d = self.accounts[account] = _new_day(today)
            self._save()
        return d

    def _key(self, account: str) -> str:
        return f"gateway-risk:{self.name}:{account}"

    # ── the gate ─────────────────────────────────────────────────────────────
    def halted(self, account: str) -> Optional[str]:
        if not self.limits.any and not (self.accounts.get(account) or {}).get("halted"):
            return None
        with self._lock:
            return self._day(account, self._clock()).get("halted")

    def gate(self, account: str) -> None:
        """Raises the refusal while *account* is halted."""
        why = self.halted(account)
        if why:
            raise self._refusal(f"{MARKER}: {why} — the gateway refuses new orders on "
                                f"{account} until the next day or a reset on the panel")

    def halt(self, account: str, why: str) -> None:
        with self._lock:
            d = self._day(account, self._clock())
            if d.get("halted"):
                return
            d["halted"], d["halted_t"] = why, self._clock()
            self._save()
        self._log(f"CRITICAL: risk: {account}: {why} — HALTED: every bot order on the "
                  f"account cancelled, new orders refused until the next day or a reset")
        self._notify("critical", f"{self.name}: RISK HALT on {account}",
                     f"{why}. Every bot order on {account} is being cancelled and new "
                     f"orders are refused until the next day or a reset on the panel. "
                     f"Open positions are left as they are.", key=self._key(account))
        if self._cancel_async:
            threading.Thread(target=self._cancel_logged, args=(account,),
                             name="risk-cancel", daemon=True).start()
        else:
            self._cancel_logged(account)

    def _cancel_logged(self, account: str) -> None:
        try:
            self._cancel(account)
        except Exception as e:                               # noqa: BLE001
            self._log(f"risk: {account}: cancelling its orders failed ({e}) — the "
                      f"gate still refuses new ones")

    def reset(self, account: Optional[str] = None) -> list[str]:
        """The operator's reset: the halt lifted and the day's counts kept
        (so a limit still reached halts again at once). Returns the
        accounts lifted."""
        out = []
        with self._lock:
            for name, d in self.accounts.items():
                if (account in (None, "", name)) and d.get("halted"):
                    d["halted"] = d["halted_t"] = None
                    # the drawdown re-confirms from fresh samples, the high stays
                    d["samples"] = []
                    out.append(name)
            if out:
                self._save()
        for name in out:
            self._log(f"risk: {name}: the halt was reset on the panel — orders accepted")
            self._notify("info", f"{self.name}: risk halt reset",
                         f"{name}: reset on the panel; orders are accepted again",
                         key=self._key(name), resolve=True)
        return out

    def check_reset_signal(self) -> list[str]:
        """The panel's ``risk_reset.signal`` (its text: the account, or
        empty for all): acted on and removed."""
        p = self.reset_path
        if p is None or not p.is_file():
            return []
        try:
            account = p.read_text(encoding="utf-8").strip()
        except OSError:
            account = ""
        try:
            p.unlink()
        except OSError:
            pass
        return self.reset(account or None)

    # ── volume ───────────────────────────────────────────────────────────────
    def _usd(self, account: str, ccy: str, amount: float, d: dict) -> float:
        if not ccy or ccy in PAR:
            return amount
        try:
            rate = (self._rates(account) or {}).get(ccy)
        except Exception:                                    # noqa: BLE001
            rate = None
        if rate:
            return amount * float(rate)
        if ccy not in d["unpriced"]:
            d["unpriced"].append(ccy)
            self._log(f"risk: {account}: no USD rate for {ccy} — its fills are counted "
                      f"at par with the USD")
        return amount

    def on_fill(self, account: str, trade: dict) -> None:
        if self.limits.daily_volume is None and self.limits.hourly_volume is None:
            return
        tid = str(trade.get("id") or "")
        now = self._clock()
        with self._lock:
            if tid:
                key = (account, tid)
                if key in self._seen_set:
                    return
                if len(self._seen) == self._seen.maxlen:
                    self._seen_set.discard(self._seen[0])
                self._seen.append(key)
                self._seen_set.add(key)
            notional = fill_notional(trade)
            if notional is None:
                return
            d = self._day(account, now)
            usd = self._usd(account, quote_of(trade.get("symbol") or ""), notional, d)
            d["volume"] = float(d.get("volume") or 0.0) + usd
            hour = [x for x in d.get("hour") or [] if x[0] > now - HOUR_S]
            hour.append([now, usd])
            d["hour"] = hour
            hourly = sum(x[1] for x in hour)
            self._save(force=False)
        lim = self.limits
        if lim.daily_volume is not None:
            self._check(account, d, "daily_volume", d["volume"], lim.daily_volume,
                        f"daily volume {d['volume']:,.0f} USD reached the gateway's max "
                        f"daily volume {lim.daily_volume:,.0f} USD")
        if lim.hourly_volume is not None:
            self._check(account, d, "hourly_volume", hourly, lim.hourly_volume,
                        f"volume of the last hour {hourly:,.0f} USD reached the "
                        f"gateway's max hourly volume {lim.hourly_volume:,.0f} USD")

    def _check(self, account: str, d: dict, what: str, value: float, limit: float,
               why: str) -> None:
        if value >= limit:
            self.halt(account, why)
            return
        if value >= WARN_AT * limit and what not in d["warned"] and not d.get("halted"):
            with self._lock:
                d["warned"].append(what)
                self._save()
            label = what.replace("_", " ")
            self._log(f"risk: {account}: {label} at {value / limit:.0%} of its limit")
            self._notify("warning", f"{self.name}: {label} at {value / limit:.0%}",
                         f"{account}: {value:,.0f} of {limit:,.0f} USD", key=f"{self._key(account)}:{what}")

    # ── drawdown ─────────────────────────────────────────────────────────────
    def on_snapshot(self, body: dict) -> dict:
        """An account snapshot annotated by :mod:`.nav_day`: each account's
        day PnL feeds its drawdown. Returns *body* with ``risk`` added to
        each account (what the panel shows)."""
        now = self._clock()
        for acc in body.get("accounts") or []:
            name = str(acc.get("account") or "")
            if not name:
                continue
            nd = acc.get("nav_day") or {}
            try:
                self.on_pnl(name, nd.get("pnl"), nd.get("nav0"), now,
                            unpriced=bool(nd.get("unpriced")))
            except Exception as e:                           # noqa: BLE001
                self._log(f"risk: {name}: drawdown not checked ({type(e).__name__}: {e})")
            acc["risk"] = self.status_of(name, now)
        return body

    def on_pnl(self, account: str, pnl: Optional[float], nav0: Optional[float],
               now: Optional[float] = None, *, unpriced: bool = False) -> None:
        now = self._clock() if now is None else now
        with self._lock:
            d = self._day(account, now)
            if pnl is None or self.limits.drawdown is None:
                return
            if unpriced:
                # a transfer of a coin without a USD rate: the PnL is not
                # net of it, so it is no figure to halt on
                d["samples"] = []
                return
            d["nav0"], d["nav_t"], d["pnl"] = nav0, now, float(pnl)
            s = (d.get("samples") or []) + [float(pnl)]
            d["samples"] = s[-self.confirm_samples:]
            if len(d["samples"]) < self.confirm_samples:
                self._save(force=False)
                return
            held_low, held_high = min(d["samples"]), max(d["samples"])
            if held_low > float(d.get("peak") or 0.0):
                d["peak"] = held_low
            dd = float(d["peak"]) - held_high
            d["drawdown"] = dd
            limit = self.limits.drawdown_usd(nav0)
            self._save(force=False)
        if limit is None:
            return
        self._check(account, d, "drawdown", dd, limit,
                    f"daily drawdown {dd:,.2f} USD from the day's high {d['peak']:,.2f} "
                    f"reached the gateway's max daily drawdown {self.limits.drawdown} "
                    f"({limit:,.2f} USD)")

    def check_stale(self) -> None:
        """A drawdown limit with no NAV read for :data:`NAV_STALE_S`: a
        warning (the limit is not being checked)."""
        if self.limits.drawdown is None:
            return
        now = self._clock()
        for name, d in list(self.accounts.items()):
            t = d.get("nav_t")
            if t and now - t > NAV_STALE_S and "nav_stale" not in d["warned"]:
                d["warned"].append("nav_stale")
                self._log(f"risk: {name}: no NAV for {now - t:.0f} s — the drawdown "
                          f"limit is not being checked")
                self._notify("warning", f"{self.name}: drawdown not checked",
                             f"{name}: no account NAV for {(now - t) / 60:.0f} min",
                             key=f"{self._key(name)}:nav_stale")
            elif t and now - t <= NAV_STALE_S and "nav_stale" in d["warned"]:
                d["warned"].remove("nav_stale")

    # ── what the panel shows ─────────────────────────────────────────────────
    def status_of(self, account: str, now: Optional[float] = None) -> dict:
        now = self._clock() if now is None else now
        with self._lock:
            d = self._day(account, now)
            hourly = sum(x[1] for x in d.get("hour") or [] if x[0] > now - HOUR_S)
            return {"day": d["day"], "halted": d.get("halted"), "halted_t": d.get("halted_t"),
                    "volume_usd": d.get("volume") or 0.0, "hour_volume_usd": hourly,
                    "pnl": d.get("pnl"), "peak": d.get("peak"),
                    "drawdown": d.get("drawdown"),
                    "drawdown_limit_usd": self.limits.drawdown_usd(d.get("nav0")),
                    "nav_age_s": (now - d["nav_t"]) if d.get("nav_t") else None,
                    "unpriced": list(d.get("unpriced") or []),
                    **self.limits.as_dict()}

    def status(self, accounts: Optional[list] = None) -> dict:
        names = list(accounts or []) or list(self.accounts)
        return {"limits": self.limits.as_dict(), "on": self.limits.any,
                "accounts": {a: self.status_of(a) for a in names}}
