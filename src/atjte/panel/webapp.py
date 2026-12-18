"""The Strategy Panel's page (``/``; ``/web`` and ``/m`` are the same page),
on a desktop and on a phone.

This module is what the page READS. :func:`Snapshots.snapshot` is the
Overview (``/api/overview``): the strategies by gateway, their state and
PnL, the accounts, their balances and margin, and the Reporting tab's days.
:func:`strategy_detail` is one strategy (``/api/strategy``): its state, its
settings, with secrets masked, and its log. The Gateways, Strategies,
System and Settings tabs have theirs below. All read through the
panel's readers (:mod:`.data` and the rest) and pick FIELDS, never a raw
heartbeat or settings file, and the readers write nothing. Month and year to
date replay every fill (:func:`data.period_pnl`), and the 30-day daily PnL
reads every report, so both are kept for :data:`SLOW_REFRESH_S`.

What the page CHANGES is :mod:`.webactions` (start and stop are here, below:
:func:`strategy_action`, :func:`gateway_action`).
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .. import clock as _clock
from . import brand, data, prefs

#: month / year to date and the daily PnL are read again after this (seconds)
SLOW_REFRESH_S = 60.0
#: the days of daily PnL the page charts
PNL_DAYS = 30
#: an account file older than this is stale (as on the Overview)
ACCOUNT_STALE_S = 120.0
#: the positions an account's card lists, at most
MAX_POSITIONS = 40


def quote_ccy(symbol) -> str:
    """A market's quote currency (``XYZ/USDC:USDC`` -> USDC); "" when none."""
    sym = str(symbol or "")
    if "/" not in sym:
        return ""
    return sym.split("/", 1)[1].split(":", 1)[0].split("-", 1)[0]


def _money_key(ccy: str) -> str:
    c = (ccy or "").upper()
    return "USD" if c in data.USD_LIKE else c or "?"


class Snapshots:
    """The snapshots of one server: the slow figures kept between calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slow: dict = {}            # workspace root -> {"t", "period", "daily"}

    def _slow_figures(self, ws, strats: dict) -> dict:
        with self._lock:
            got = self._slow.get(ws.root)
            if got is not None and time.time() - got["t"] < SLOW_REFRESH_S \
                    and set(strats) <= set(got["period"]):
                return got
        period = {}
        for k, s in strats.items():
            try:
                period[k] = data.period_pnl(s)
            except Exception:                                # noqa: BLE001
                period[k] = {"mtd": None, "ytd": None}
        by = {k: data.daily_pnl(s, PNL_DAYS) for k, s in strats.items()}
        # by currency: a EUR strategy's days are never added to a USD one's
        ccy = {k: _money_key(quote_ccy(s.symbol)) for k, s in strats.items()}
        by_ccy = {c: data.daily_total({k: rows for k, rows in by.items() if ccy[k] == c})
                  for c in sorted(set(ccy.values()))}
        got = {"t": time.time(), "period": period, "daily": data.daily_total(by),
               "daily_by_ccy": {c: rows for c, rows in by_ccy.items() if rows},
               "by_strategy": {k: {"net": sum(r["net"] for r in rows), "days": len(rows),
                                   "ccy": ccy[k]}
                               for k, rows in by.items() if rows}}
        with self._lock:
            self._slow[ws.root] = got
        return got

    def snapshot(self, ws, now: Optional[float] = None) -> dict:
        t0 = time.monotonic()
        now = time.time() if now is None else now
        strats = data.strategies(ws)
        status = {k: data.status(s) for k, s in strats.items()}
        gws = data.gateways(ws)
        sgw = data.strategy_gateways(strats, gws)
        data.attach_nav_today(strats, status, gws, sgw, now)
        tz = _clock.zone(ws)
        today = _clock.day_key(tz=tz)
        slow = self._slow_figures(ws, strats)
        marks = data.spot_marks(strats, status, sgw)
        accounts = data.account_rows(gws, marks)
        # every account's NAV in the Settings tab's base currency, and the total
        base = data.in_base(accounts, prefs.base_currency(ws), data.usd_rates(gws, marks))
        rows = [_strategy(s, status[k], sgw.get(k), slow["period"].get(k) or {}, today)
                for k, s in strats.items()]
        # ws_root: the chart's /api/chart names the same workspace (a known one)
        return {"t": now, "today": today, "workspace": ws.root.name, "ws_root": str(ws.root),
                "strategies": rows, "totals": pnl_totals(rows),
                "gateways": [_gateway(g) for g in gws],
                "accounts": [_account(r, now) for r in accounts],
                "base": base,
                "daily": slow["daily"][-PNL_DAYS:],
                "daily_by_ccy": {c: rows[-PNL_DAYS:] for c, rows in
                                 (slow.get("daily_by_ccy") or {}).items()},
                "by_strategy": slow.get("by_strategy") or {},
                "slow_age_s": now - slow["t"],
                # the top bar's clock, in the workspace's timezone
                "tz_offset_s": _tz_offset(tz), "tz_label": _clock.label(tz),
                "took_s": time.monotonic() - t0}


def _strategy(s: data.Strategy, st: dict, gateway: Optional[str], period: dict,
              today: str) -> dict:
    nav = st.get("nav_today")
    if nav is not None:
        day, ccy, day_src = nav["pnl"], nav["currency"], "account"
    else:
        # the bot's own risk day, only while that day is today
        day = st.get("day_pnl") if st.get("day") == today else None
        ccy, day_src = quote_ccy(s.symbol), "bot"
    return {"key": s.key, "label": s.label, "type": s.type_label,
            "market": s.market, "gateway": gateway or "",
            "assigned": s.assigned, "cross": bool(getattr(s, "cross", False)),
            "running": bool(st.get("running")),
            "state": strategy_state(s, st),
            "live": bool(st.get("live")), "quoting": st.get("quoting"),
            "message": str(st.get("message") or "")[:200],
            "halted": bool(st.get("halted")),
            "warnings": list(st.get("warnings") or []),
            "hb_age_s": st.get("hb_age_s"),
            "position": st.get("position"), "unit": s.unit_label,
            "today": day, "today_src": day_src, "ccy": ccy,
            "mtd": period.get("mtd"), "ytd": period.get("ytd")}


def _gateway(g: data.Gateway) -> dict:
    unreachable = g.remote is not None and not g.running and bool(g.remote.get("error"))
    return {"name": g.name, "kind": g.kind, "running": g.running and not g.error,
            "remote": g.remote is not None, "unreachable": unreachable,
            "error": g.error, "network": g.network}


def _account(r: dict, now: float) -> dict:
    if r.get("total"):
        return {"total": True, "ccy": r["ccy"], "equity": r.get("equity"),
                "upnl": r.get("upnl"), "unpriced": r.get("unpriced") or []}
    a = r.get("raw") or {}
    margin = a.get("margin") or {}
    t = r.get("t")
    positions = []
    for p in (a.get("positions") or [])[:MAX_POSITIONS]:
        positions.append({"symbol": str(p.get("symbol") or ""),
                          "side": str(p.get("side") or ""),
                          "size": data._num(p.get("size")), "entry": data._num(p.get("entry")),
                          "mark": data._num(p.get("mark")), "upnl": data._num(p.get("upnl")),
                          "liq": data._num(p.get("liq")), "bot": str(p.get("client") or "")})
    balances = [{"ccy": str(b.get("currency") or ""), "total": data._num(b.get("total")),
                 "free": data._num(b.get("free"))}
                for b in (a.get("balances") or []) if isinstance(b, dict)]
    return {"total": False, "name": r["name"], "gateway": r.get("gateway"),
            "key": str(r.get("key") or ""),
            "account": str(a.get("account") or ""), "kind": r.get("kind"),
            "ccy": r.get("ccy") or "", "equity": r.get("equity"), "spot": bool(r.get("spot")),
            "nav_base": r.get("nav_base"), "upnl_base": r.get("upnl_base"),
            "free": r.get("free"), "used": r.get("used"), "in_orders": r.get("in_orders"),
            "upnl": r.get("upnl"), "level": data._num(margin.get("level")),
            "leverage": data._num(margin.get("leverage")),
            "positions_n": r.get("positions"), "orders_n": r.get("orders"),
            "foreign_n": r.get("foreign"),
            "unpriced": r.get("unpriced") or [], "errors": r.get("errors") or [],
            "age_s": (now - float(t)) if t is not None else None,
            "stale": t is not None and now - float(t) > ACCOUNT_STALE_S,
            "balances": balances[:12], "positions": positions,
            "positions_read": a.get("positions") is not None}


def pnl_totals(rows: list[dict]) -> list[dict]:
    """Today / month / year to date over the strategies, per currency (the
    USD stable coins as USD; a strategy with no currency under "?")."""
    by: dict[str, dict] = {}
    for r in rows:
        t = by.setdefault(_money_key(r.get("ccy") or ""),
                          {"today": None, "mtd": None, "ytd": None})
        for f in ("today", "mtd", "ytd"):
            if r.get(f) is not None:
                t[f] = (t[f] or 0.0) + r[f]
    return [{"ccy": c, **v} for c, v in sorted(by.items())
            if any(x is not None for x in v.values())]


#: the log lines a strategy's page shows
LOG_LINES = 120


def strategy_detail(ws, key: str) -> Optional[dict]:
    """One strategy's page, or None when the workspace has no such strategy
    (the key is looked up, never used as a path)."""
    s = data.strategies(ws).get(key)
    if s is None:
        return None
    st = data.status(s)
    hb = st.get("hb") or {}
    venue = hb.get("venue") if isinstance(hb.get("venue"), dict) else {}
    risk = hb.get("risk") if isinstance(hb.get("risk"), dict) else {}
    sections = []
    for title, settings in data.settings_sections(s, ws):
        rows = [{"name": x.name, "label": x.label or x.name, "value": x.shown,
                 "source": x.source, "inherited": x.inherited, "missing": x.missing}
                for x in settings if x.kind != "secret"]
        if rows:
            sections.append({"title": title, "settings": rows})
    return {"key": s.key, "label": s.label, "type": s.type_label, "market": s.market,
            "project": s.project, "account": s.account or "main",
            "running": bool(st.get("running")), "live": bool(st.get("live")),
            "quoting": st.get("quoting"), "message": str(st.get("message") or "")[:300],
            "halted": bool(st.get("halted")), "warnings": list(st.get("warnings") or []),
            "hb_age_s": st.get("hb_age_s"), "pid": st.get("pid"),
            "position": st.get("position"), "unit": s.unit_label,
            "day_pnl": data._num(st.get("day_pnl")), "assigned": bool(s.assigned),
            # the bot's day PnL is in its market's quote currency (EUR on USDC/EUR)
            "day_ccy": str(risk.get("quote_ccy") or quote_ccy(s.symbol) or ""),
            "cross": bool(getattr(s, "cross", False)),
            "bid": data._num(venue.get("bid")), "ask": data._num(venue.get("ask")),
            "risk": {k: v for k, v in risk.items()
                     if isinstance(v, (int, float, bool, str)) and len(str(v)) < 80},
            "sections": sections, "log": data.log_tail(s, LOG_LINES)}


def _tz_offset(tz) -> int:
    """The timezone's offset from UTC now, in seconds (None: the machine's)."""
    off = _clock.now(tz).utcoffset()
    return int(off.total_seconds()) if off is not None else 0


#: the open orders an account's page lists, at most
MAX_ORDERS = 200
#: the days of NAV an account's page lists, at most
NAV_DAYS = 60


def account_page(ws, key: str) -> Optional[dict]:
    """One account on Main's right pane: its figures, positions, open orders
    and the daily NAV the panel recorded. None when no running gateway publishes it
    (the key is looked up, never used as a path)."""
    strats = data.strategies(ws)
    status = {k: data.status(s) for k, s in strats.items()}
    gws = data.gateways(ws)
    sgw = data.strategy_gateways(strats, gws)
    rows = data.account_rows(gws, data.spot_marks(strats, status, sgw))
    r = next((r for r in rows if not r.get("total") and str(r.get("key") or "") == key), None)
    if r is None:
        return None
    now = time.time()
    a = r.get("raw") or {}
    out = _account(r, now)
    margin = a.get("margin") or {}
    errs = a.get("errors") if isinstance(a.get("errors"), dict) else {}
    out.update({
        "credit": data._num(a.get("credit")),
        "margin_used": data._num(margin.get("used")), "margin_free": data._num(margin.get("free")),
        "has_margin": bool(margin),
        "read_errors": {str(k): str(v)[:200] for k, v in errs.items()},
        "positions_mt5": any(isinstance(p, dict) and "magic" in p
                             for p in (a.get("positions") or [])),
        "orders_read": a.get("orders") is not None,
        "positions_count": len(a["positions"]) if isinstance(a.get("positions"), list) else None,
        "orders_count": len(a["orders"]) if isinstance(a.get("orders"), list) else None,
        "orders": [{"symbol": str(o.get("symbol") or ""), "side": str(o.get("side") or ""),
                    "type": str(o.get("type") or ""), "price": data._num(o.get("price")),
                    "amount": data._num(o.get("amount")),
                    "remaining": data._num(o.get("remaining")),
                    "owner": str(o.get("owner") or ""), "client": str(o.get("client") or "")}
                   for o in (a.get("orders") or [])[:MAX_ORDERS] if isinstance(o, dict)],
        "nav": data.nav_history(ws, key)[-NAV_DAYS:]})
    for p, raw in zip(out["positions"], (a.get("positions") or [])[:MAX_POSITIONS]):
        p["swap"] = data._num(raw.get("swap"))
        p["magic"] = raw.get("magic")
    return out


# ── the Gateways page ────────────────────────────────────────────────────────
#: the log lines a gateway's page shows
GW_LOG_LINES = 120
#: the markets a gateway's page lists, at most (the page filters them)
MAX_MARKETS = 2000


def gateway_id(g: data.Gateway) -> str:
    """A gateway's id on the page: ``<kind>/<folder>``, ``remote/<name>``."""
    return f"remote/{g.name}" if g.remote is not None else f"{g.kind}/{g.dir.name}"


def gateway_state(g: data.Gateway) -> str:
    """running | stopping | starting | stopped | unreachable:
    :func:`gateway_ctl.state` WITHOUT its writes (it clears a stale stop
    request, this only reads; "starting" only for a start this server made)."""
    from . import procs
    if g.remote is not None:
        if g.running:
            return "running"
        return "unreachable" if g.remote.get("error") else "stopped"
    if g.running:
        return "stopping" if procs.stopping(g.dir) else "running"
    return "starting" if procs.starting(g.dir) else "stopped"


def _risk(g: data.Gateway) -> Optional[dict]:
    from . import gateway_ctl
    try:
        r = gateway_ctl.risk_of(g)
    except Exception:                                        # noqa: BLE001
        return None
    if not r or not r.get("on"):
        return None
    accounts = {}
    for name, st in (r.get("accounts") or {}).items():
        st = st if isinstance(st, dict) else {}
        accounts[str(name)] = {k: st.get(k) for k in (
            "halted", "drawdown", "drawdown_limit_usd", "max_daily_drawdown", "pnl", "peak",
            "nav_age_s", "volume_usd", "max_daily_volume_usd", "hour_volume_usd",
            "max_hourly_volume_usd", "unpriced")}
    lim = {k: v for k, v in (r.get("limits") or {}).items()
           if isinstance(v, (int, float, str, bool)) or v is None}
    return {"limits": lim, "accounts": accounts}


#: what a gateway is for, in the order the Gateways page lists them
GATEWAY_ROLES = ("execution", "feed")
#: gateway kinds that serve market data only: no account, no order
FEED_ONLY_KINDS = frozenset({"databento", "atjfeed"})


def gateway_roles(g: data.Gateway) -> list[str]:
    """``execution`` (orders on an account) and / or ``feed`` (market data to
    the bots). By its kind: databento and ATJ Feed feed only, a venue's gateway
    both (it trades, and its book is a bot's prices). gateway.json's
    ``"roles": ["execution"]`` (or ``["feed"]``) says otherwise."""
    raw = g.config.get("roles")
    if isinstance(raw, list):
        roles = [r for r in GATEWAY_ROLES if r in raw]
        if roles:
            return roles
    return ["feed"] if g.kind in FEED_ONLY_KINDS else list(GATEWAY_ROLES)


def _ib_of(g: data.Gateway) -> Optional[dict]:
    """An IBKR gateway on this machine's IB Gateway (shown as ONE gateway with
    it): ``{"mode": the API port's mode, "pending": its Start waits for the
    login}``; None for any other gateway."""
    if g.kind != "ibkr" or g.remote is not None:
        return None
    from . import ibgw
    if not ibgw.shown() or not ibgw.serves(g.config):
        return None
    p = ibgw.pending()
    return {"mode": ibgw.mode_of_port(g.config.get("port")),
            "pending": bool(p and Path(p["dir"]) == g.dir)}


def _gateway_row(g: data.Gateway) -> dict:
    risk = _risk(g) if g.running else None
    halted = [a for a, st in ((risk or {}).get("accounts") or {}).items() if st.get("halted")]
    return {"ib": _ib_of(g), "id": gateway_id(g), "name": g.name, "kind": g.kind,
            "remote_host": (g.remote or {}).get("host"),
            "venue": data.venue_label(g.exchange) if g.exchange else "",
            "port": g.port, "network": g.network, "state": gateway_state(g),
            "running": bool(g.running), "roles": gateway_roles(g),
            "error": g.error, "halted": halted,
            "pid": g.state.get("pid") if g.running else None,
            "clients": g.clients, "age_s": g.state_age_s}


def _config_shown(cfg: dict) -> list[list]:
    """gateway.json's plain settings, a secret's value never shown (secrets
    belong in gateway.env, which is never read here but for the public key)."""
    out = []
    for k, v in sorted((cfg or {}).items()):
        if k.startswith("_") or isinstance(v, (dict, list)):
            continue
        shown = "•••" if data.SECRET.search(k) and v not in (None, "") else v
        out.append([k, shown if isinstance(shown, (int, float, bool)) or shown is None
                    else str(shown)[:200]])
    return out


def gateways_page(ws, gid: str = "") -> dict:
    """The Gateways page: every gateway's row, IB Gateway's state where it is
    shown, and the chosen gateway's page (*gid*, :func:`gateway_id`)."""
    from . import gateway_ctl, ibgw
    gws = data.gateways(ws)
    out = {"gateways": [_gateway_row(g) for g in gws], "ibgw": None, "detail": None}
    if ibgw.shown():
        try:
            st = ibgw.status()
            out["ibgw"] = {k: st.get(k) for k in (
                "supported", "why", "installed", "installing", "mode", "version", "ibc",
                "service", "api_port", "mem_mb", "error", "api_up", "api_mode",
                "screen_up")}
            if gid == "ibgw":
                out["ibgw"]["log"] = str(st.get("log") or "")[-32 * 1024:]
        except Exception as e:                               # noqa: BLE001
            out["ibgw"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    g = next((g for g in gws if gateway_id(g) == gid), None)
    if g is None:
        return out
    kp = None
    try:
        k = gateway_ctl.keypair_of(g)          # the PUBLIC key only, never the private one
        if k is not None:
            kp = {"algorithm": k["algorithm"], "public": k["public"], "error": k["error"]}
    except Exception:                                        # noqa: BLE001
        kp = None
    accounts = []
    for a in (g.accounts_doc or {}).get("accounts") or []:
        if not isinstance(a, dict):
            continue
        accounts.append({
            "account": str(a.get("account") or "main"), "equity": data._num(a.get("equity")),
            "ccy": str(a.get("equity_ccy") or (a.get("margin") or {}).get("currency") or ""),
            "balances": [{"ccy": str(b.get("currency") or ""), "total": data._num(b.get("total"))}
                         for b in (a.get("balances") or [])[:8] if isinstance(b, dict)],
            "positions": [{"symbol": str(p.get("symbol") or ""), "side": str(p.get("side") or ""),
                           "size": data._num(p.get("size")), "entry": data._num(p.get("entry")),
                           "upnl": data._num(p.get("upnl"))}
                          for p in (a.get("positions") or [])[:20] if isinstance(p, dict)],
            "errors": sorted((a.get("errors") or {}).keys())})
    try:
        markets = g.markets()
    except Exception:                                        # noqa: BLE001
        markets = None
    remote = g.remote
    out["detail"] = {
        **_gateway_row(g), "folder": g.dir.name, "dir": str(g.dir), "host": g.host,
        "accounts_cfg": g.accounts,
        "remote": None if remote is None else {
            "host": remote.get("host"), "status_port": remote.get("status_port"),
            "source": remote.get("source"), "error": remote.get("error")},
        "config": _config_shown(g.config), "keypair": kp, "risk": _risk(g),
        "accounts": accounts,
        "markets_n": None if markets is None else len(markets),
        "markets": None if markets is None else [
            {"symbol": str(m.get("symbol")), "kind": str(m.get("kind") or m.get("type") or "")}
            for m in markets[:MAX_MARKETS]],
        "log": g.log_tail(GW_LOG_LINES)}
    return out


# ── start and stop (POST /api/action) ────────────────────────────────────────
# A bot is started as the Start button does
# (procs.spawn of ``atjte bot <folder>``, detached, so it outlives the panel),
# a gateway through gateway_ctl.start; a stop is always the process's own
# clean way out (its stop.signal: a bot cancels its orders, a gateway every
# client's). Nothing here kills a process. Two starts cannot make two bots:
# a bot takes its folder's OS lock (atjte.instance_lock), and a start is
# refused unless the heartbeat says stopped.
#: the actions there are
ACTIONS = ("start", "stop")
#: the audit trail of the web panel's actions, in the workspace's data folder
AUDIT_NAME = "panel_web_actions.jsonl"


class ActionError(RuntimeError):
    """An action refused: the message says why (shown on the page)."""


def strategy_state(s: data.Strategy, st: dict) -> str:
    """running | stopping | starting | stopped (:mod:`.procs`), without a
    write (a start it did not make is not "starting")."""
    from . import procs
    if st.get("running"):
        return "stopping" if procs.stopping(s.dir) else "running"
    return "starting" if procs.starting(s.dir) else "stopped"


def strategy_action(ws, key: str, action: str, mode: str = "") -> str:
    """Start or stop strategy *key*. A start names the *mode* the person
    confirmed (LIVE or DRY): refused when the strategy's setting says other."""
    from . import procs
    if action not in ACTIONS:
        raise ActionError(f"unknown action {action!r}")
    s = data.strategies(ws).get(key)
    if s is None:
        raise ActionError("no such strategy in this workspace")
    state = strategy_state(s, data.status(s))
    if action == "stop":
        if state not in ("running", "starting"):
            raise ActionError(f"{s.label} is {state}")
        procs.request_stop(s.dir)
        return f"Stopping {s.label}: the bot cancels its orders on the way out."
    if state != "stopped":
        raise ActionError(f"{s.label} is {state}")
    if not s.assigned:
        raise ActionError(f"{s.label} is unassigned: pick its "
                          f"{data.picks(bool(getattr(s, 'cross', False)))} in its Settings first")
    live = "LIVE" if s.live_setting else "DRY"
    if mode != live:
        raise ActionError(f"{s.label} is set to {live} now, not {mode or '—'}: reload and "
                          f"confirm again")
    try:
        pid = procs.spawn([procs.python(), "-m", "atjte", "bot", str(s.dir)], s.dir,
                          f"{s.project}_{s.dir.name}", ws.root)
    except OSError as e:
        raise ActionError(f"could not start {s.label}: {e}") from e
    return f"Started {s.label} (pid {pid}) in {'LIVE' if s.live_setting else 'DRY RUN'}."


def gateway_action(ws, gid: str, action: str) -> str:
    """Start or stop gateway *gid* (:func:`gateway_id`) through gateway_ctl,
    (a remote one: refused)."""
    from . import gateway_ctl
    if action not in ACTIONS:
        raise ActionError(f"unknown action {action!r}")
    g = next((g for g in data.gateways(ws) if gateway_id(g) == gid), None)
    if g is None:
        raise ActionError("no such gateway in this workspace")
    try:
        ib = _ib_of(g)
        if ib is not None:
            msg = _ibkr_action(ws, g, ib, action)
        else:
            msg = gateway_ctl.start(ws, g) if action == "start" else gateway_ctl.stop(g)
    except (gateway_ctl.SetupError, OSError, RuntimeError) as e:
        raise ActionError(str(e)) from e
    return msg[:1].upper() + msg[1:] + "."


def _ibkr_action(ws, g: data.Gateway, ib: dict, action: str) -> str:
    """An IBKR gateway on this machine's IB Gateway, the two as one. Start: at
    once when IB Gateway is logged in to its mode; else IB Gateway is started
    (if stopped) and this gateway waits for the login (:func:`ibkr_after_login`
    starts it). Stop: this gateway only; IB Gateway stays logged in."""
    from . import gateway_ctl, ibgw
    if action == "stop":
        waited = ib["pending"]
        if waited:
            ibgw.clear_pending()
        if gateway_ctl.state(g) in ("running", "starting"):
            return gateway_ctl.stop(g) + " (IB Gateway stays logged in)"
        if waited:
            return f"{g.name} will not start at the login"
        return gateway_ctl.stop(g)
    st = ibgw.status()
    if not st.get("installed"):
        raise gateway_ctl.SetupError("IB Gateway is not installed on this server: Install it below")
    if ib["mode"] != st.get("mode"):
        raise gateway_ctl.SetupError(
            f"{g.name} uses IB Gateway's {ib['mode']} port, but IB Gateway is set to "
            f"{st.get('mode')}: switch it to {ib['mode']} below first")
    if st.get("api_up"):
        return gateway_ctl.start(ws, g)
    if gateway_ctl.state(g) != "stopped":
        return gateway_ctl.start(ws, g)        # its own refusal: running, starting …
    gaps = gateway_ctl.missing(g)
    if gaps:
        raise gateway_ctl.SetupError(f"{g.name} is not ready — missing {', '.join(gaps)} "
                                     f"(Setup sets them)")
    started = ""
    if st.get("service") not in ("active", "activating"):
        ibgw.control("start")
        started = "IB Gateway started; "
    ibgw.set_pending(g.dir, ws.root)
    return (f"{started}log in on IB Gateway's screen below: {g.name} starts as soon as "
            f"you are logged in")


def ibkr_after_login(ws_of: Callable[[str], Any]) -> Optional[str]:
    """The Start that waited for the login (:func:`_ibkr_action`): once IB
    Gateway's API is up, its IBKR gateway is started and the wait cleared.
    *ws_of*: a workspace by its root. Returns what was done (None: nothing)."""
    from . import gateway_ctl, ibgw
    p = ibgw.pending()
    if p is None or not ibgw.status().get("api_up"):
        return None
    ibgw.clear_pending()
    ws = ws_of(p.get("ws") or "")
    g = next((g for g in data.gateways(ws) if g.dir == Path(p["dir"])), None) if ws else None
    if g is None:
        return f"IB Gateway logged in; the gateway to start ({p['dir']}) is gone"
    try:
        return f"IB Gateway logged in: {gateway_ctl.start(ws, g)}"
    except (gateway_ctl.SetupError, OSError) as e:
        return f"IB Gateway logged in; {g.name} did not start: {e}"


def audit(ws, entry: dict) -> None:
    """One line per action, refused ones too: when, who, what, the answer."""
    path = ws.data_dir / AUDIT_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}) + "\n")
    except OSError:
        pass                         # the console line (the server's) is still written


# ── the other tabs: Docs, System, Settings, Strategies, About ───────────────
def strategy_docs(ws, key: str) -> Optional[str]:
    """The Docs view (Markdown): :func:`data.strategy_docs`."""
    s = data.strategies(ws).get(key)
    if s is None:
        return None
    try:
        return data.strategy_docs(s, ws)
    except Exception as e:                                   # noqa: BLE001
        return f"The documentation could not be read: {e}"


class System:
    """The System tab: one sampler per server (its CPU figures are the
    change since the previous read)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sampler = None
        self._paths = None

    def snapshot(self, ws) -> dict:
        from . import system
        with self._lock:
            paths = (ws.root, "/")
            if self._sampler is None or self._paths != paths:
                self._sampler, self._paths = system.Sampler(paths), paths
            snap = self._sampler.sample()
        return {"region": snap.host, "os": snap.os, "cores": snap.cores,
                "uptime_s": snap.uptime_s, "cpu_pct": snap.cpu_pct,
                "load": list(snap.load) if snap.load else None,
                "mem_total": snap.mem_total, "mem_avail": snap.mem_avail,
                "mem_used": snap.mem_used, "swap_total": snap.swap_total,
                "swap_free": snap.swap_free,
                "disks": [{"path": str(p), "used": u, "total": t} for p, u, t in snap.disks],
                "procs": [{"pid": p.pid, "role": p.role, "name": p.name, "cpu_pct": p.cpu_pct,
                           "rss": p.rss, "age_s": p.age_s} for p in snap.procs]}


def settings_page(ws) -> dict:
    """The Settings tab: the workspaces, the timezone, the notifications
    (each channel's state; a key only as set / not set)."""
    from .. import clock, settings_io
    from . import prefs, workspaces
    roots = workspaces.known()
    if ws.root not in roots:
        roots.insert(0, ws.root)
    home = workspaces.root_dir()
    out = {"workspace": str(ws.root), "home": str(home),
           "workspaces": [{"root": str(r), "name": r.name,
                           "where": "" if r.parent == home else str(r.parent),
                           "ok": workspaces.is_workspace(r)} for r in roots],
           "timezone": clock.zone_name(ws), "tz_text": clock.describe(ws),
           "tz_local": clock.label(None),
           "timezones": list(settings_io.available_timezones()),
           "font_size": prefs.font_size(ws), "font_sizes": list(prefs.FONT_SIZES),
           "base_ccy": prefs.base_currency(ws), "base_ccys": list(prefs.BASE_CURRENCIES),
           "notify": None}
    try:
        from .. import notify
    except ImportError:
        return out
    try:
        st = notify.channel_state(ws)
        out["notify"] = {
            "levels": list(notify.LEVELS),
            "channels": [{"id": c, "label": notify.LABELS[c], "on": bool(ch["on"]),
                          "level": ch["level"], "missing": list(ch["missing"]),
                          "set": list(ch["set"]),
                          "secrets": [{"name": n, "optional": n in notify.OPTIONAL}
                                      for n in notify.SECRETS[c]]}
                         for c, ch in st.items()],
            "recent": [{"t": a.get("t"), "level": a.get("level"),
                        "title": str(a.get("title") or "")[:120],
                        "result": {k: str(v)[:80] for k, v in (a.get("result") or {}).items()}}
                       for a in notify.recent(ws, 5)]}
    except Exception as e:                                   # noqa: BLE001
        out["notify"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    return out


def strategies_page(ws, path: str = "", template: str = "", name: str = "") -> dict:
    """The Strategies tab: the templates (this workspace's packages/) and the
    saved strategies, and the one chosen: a template's check (what it is,
    where it runs, what it needs, its code hash for the import) or a saved
    strategy's settings."""
    from .. import custom_types as ct
    from .. import presets
    from . import importer, packages, prefs
    entries = packages.entries(ws)
    favs = set(prefs.favorites(ws))
    rows = [{"path": str(e.path), "label": e.label, "name": e.package.name if e.package else "",
             "single": e.package is not None and e.package.base == importer.SINGLE,
             "cross": e.package is not None and e.package.base == importer.CROSS,
             "state": e.state, "users": e.users, "broken": e.broken,
             "fav": packages.is_fav(e, favs)}
            for e in packages.favorites_first(entries, favs)]
    saved = [{"template": p.template, "name": p.name, "market": p.market_text,
              "created": p.created} for p in presets.list_presets(ws)]
    out = {"root": str(packages.packages_root(ws)), "templates": rows, "presets": saved,
           "detail": None}
    if path:
        e = next((e for e in entries if str(e.path) == path), None)
        if e is None:
            return out
        try:
            chk = importer.check(ws, e.path)
        except Exception as x:                               # noqa: BLE001
            out["detail"] = {"kind": "template", "path": path, "error": str(x)[:400]}
            return out
        m = chk.manifest
        meta = m.metadata
        leg = m.legs.get("venue") or {}
        market, gateway = ct.supported_text(leg) if chk.importable else ("", "")
        hl = m.legs.get("hedge") or {}
        hedge = (f"{hl.get('symbol') or 'a hedge symbol'} on "
                 f"{({'ibkr': 'an IBKR gateway (its hedge side)', 'ctrader': 'a cTrader gateway'}).get(str(hl.get('platform') or 'mt5'), 'an MT5 gateway')}"
                 if chk.cross else "")
        active = []
        for s in importer.active_strategies(ws, m.name):
            st = data.status(s)
            active.append({"key": s.key, "running": bool(st["running"]),
                           "live": bool(st["live"])})
        req = [i.label or i.name for i in m.inputs if i.required]
        out["detail"] = {
            "kind": "template", "path": path, "label": m.label, "name": m.name,
            "version": meta.version, "author": meta.author, "created": meta.created,
            "tags": list(meta.tags or []), "description": m.description or "",
            "single": chk.single, "cross": chk.cross, "hedge": hedge,
            "update": chk.is_update, "digest": chk.code_hash,
            "market": market, "gateway": gateway, "want": chk.want, "required": req,
            "optional_n": max(0, len(m.exposed) - len([i for i in m.inputs
                                                       if i.required and i in m.exposed])),
            "requirements": list(meta.requirements or []), "active": active,
            "suggest": importer.unique_name(ws, m.name), "folder": e.path.is_dir(),
            "fav": prefs.is_favorite(ws, m.name)}
    elif template and name:
        p = presets.find(ws, template, name)
        if p is None:
            return out
        e = next((e for e in entries if e.package is not None
                  and e.package.name == p.template), None)
        m, h = None, ""
        if e is not None:
            try:
                m, h = ct.load_manifest(e.path), ct.code_hash(e.path)
            except Exception:                                # noqa: BLE001
                m, h = None, ""
        specs = (presets.specs_of(m, data.engine_specs("arb" if m.base == "cross_exchange"
                                                       else "single")) if m else {})
        out["detail"] = {
            "kind": "preset", "template": p.template, "name": p.name,
            "template_label": m.label if m else p.template, "has_template": m is not None,
            "created": p.created, "source": p.source, "notes": p.notes,
            "code_note": presets.code_note(p, h), "market": p.market_text,
            "inputs": [[specs[k].text_label if k in specs else k,
                        v if isinstance(v, str) else repr(v), k in specs]
                       for k, v in p.inputs.items()]}
    return out


#: the About tab
APP_NAME, CREDIT, ATJTE_URL = brand.APP_NAME, "ATJ Research", "https://github.com/atj-khactu/atjte"


def about() -> dict:
    try:
        from .. import __version__ as v
    except Exception:                                        # noqa: BLE001
        v = "?"
    return {"name": APP_NAME, "version": v, "credit": CREDIT, "url": ATJTE_URL}
