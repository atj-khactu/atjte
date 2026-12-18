"""``atjte-gateway <name>`` for a CCXT gateway (``--venue ccxt``).

Loads the folder (:mod:`.config`), loads the exchange's markets, starts the
loopback server and runs until Ctrl+C / SIGTERM or a ``stop.signal`` dropped
into the folder by the control panel. Every second it writes
``gateway_state.json`` — the heartbeat the panel reads, names and counts
only. Shutdown reaps every client (its orders cancelled) before the streams
close.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time

from atjte.gateways.hyperliquid.daemon import stop_requested as _stop_requested
from atjte.gateways.hyperliquid.daemon import write_state

from .. import shutdown as SD
from . import config as C



def market_rows(up) -> list[dict]:
    """The active markets the gateway loaded: symbol, kind (spot / swap /
    future / option), base, quote and settle."""
    markets = getattr(getattr(up, "_public", None), "exchange", None)
    markets = getattr(markets, "markets", None) or {}
    out = []
    for sym, m in sorted(markets.items()):
        m = m or {}
        if m.get("active") is False:
            continue
        out.append({"symbol": sym, "kind": str(m.get("type") or ""),
                    "base": m.get("base"), "quote": m.get("quote"), "settle": m.get("settle")})
    return out

def key_hint(exchange: str, text: str) -> str:
    """What to change for OKX's two usual refusals at the start ("" else)."""
    if exchange != "okx":
        return ""
    if '"50119"' in text:
        return (" — OKX knows the key on another entity's host: set this gateway's "
                "region (global / eea / us) to the OKX site the key was made on")
    if '"50110"' in text:
        return (" — add this machine's public IP to the key's IP whitelist on OKX "
                "(or make a key without one)")
    return ""


def stop_requested(folder) -> bool:
    return _stop_requested(folder)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="atjte-gateway (ccxt)")
    ap.add_argument("gateway", nargs="?", help="the gateway, by name or path")
    ap.add_argument("--list", action="store_true", help="list the CCXT gateways")
    ap.add_argument("--new", metavar="NAME", default=None,
                    help="create a gateway folder from the template")
    ap.add_argument("--venue", default="ccxt", choices=["ccxt", "okx"],
                    help="okx = a CCXT gateway on OKX (--exchange okx)")
    ap.add_argument("--exchange", default=None,
                    help="with --new: the CCXT exchange id (coinbase, binance, kraken, "
                         "krakenfutures, ...)")
    ap.add_argument("--check", action="store_true",
                    help="resolve and print the config, connect to nothing")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--env-file", default=None, metavar="PATH")
    ap.add_argument("--json", action="store_true", help="log as JSON lines")
    args = ap.parse_args(argv)

    def log(msg: str) -> None:
        if args.json:
            print(json.dumps({"t": time.time(), "msg": msg}), flush=True)
        else:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    if args.list:
        for d in C.discover():
            try:
                s = C.load(str(d)).status()
                print(f"{d.name:<20} {s['exchange']:<14} accounts={','.join(s['accounts'])} "
                      f"port={s['listen_port']} "
                      f"{'ready' if s['complete'] else 'MISSING ' + ', '.join(s['missing'])}")
            except C.ConfigError as e:
                print(f"{d.name:<20} ERROR {e}")
        return 0
    if args.venue == "okx":
        args.exchange = "okx"
    if args.new:
        if not args.exchange:
            print("--new needs --exchange (the CCXT id: coinbase, binance, kraken, ...)")
            return 2
        try:
            d = C.scaffold(args.new, args.exchange)
        except C.ConfigError as e:
            print(f"cannot create {args.new}: {e}")
            return 2
        print(f"created {d}\n  1. put the API key(s) in {d / C.ENV_NAME} (copy "
              f"gateway.env.example)\n  2. list the accounts in {d / C.CONFIG_NAME}")
        return 0
    if not args.gateway:
        ap.error("name a gateway (or --list / --new NAME --exchange ID)")
    try:
        cfg = C.load(args.gateway, env_file=args.env_file)
    except C.ConfigError as e:
        print(f"cannot load {args.gateway}: {e}")
        return 2
    if args.port:
        cfg.listen_port = args.port
    if args.check:
        print(json.dumps(cfg.status(), indent=1))
        return 0 if cfg.complete else 2
    if not cfg.complete:
        print(f"{cfg.name} is not ready — missing {', '.join(cfg.missing)} in "
              f"{cfg.dir / C.ENV_NAME} (variable names; values are never printed)")
        return 2

    from .gateway import CcxtGateway
    import ccxt

    from .upstream import AccountSetupError, CcxtUpstream

    stop = threading.Event()
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, lambda *_a: stop.set())
            except (ValueError, OSError):
                pass
    up = CcxtUpstream(cfg.exchange, cfg.account_creds(), default_type=cfg.default_type,
                      order_transport=cfg.order_transport, hostname=cfg.hostname, log=log)
    log(f"{cfg.name}: loading {cfg.exchange} markets for account(s) "
        f"{', '.join(cfg.accounts)}")
    try:
        up.start()
    except AccountSetupError as e:
        log(f"{cfg.name}: cannot start — {e}")
        up.stop()
        return 2
    except ccxt.ExchangeError as e:
        # the venue refused the account (wrong key, secret or passphrase, a
        # key of another OKX entity, an IP not whitelisted, a missing
        # permission) — one line, never a value
        text = str(e)
        for creds in cfg.account_creds().values():
            for v in creds.values():
                if v:
                    text = text.replace(str(v), "***")
        log(f"{cfg.name}: cannot start — {cfg.exchange}"
            f"{f' ({cfg.hostname})' if cfg.hostname else ''} refused the account: "
            f"{type(e).__name__}: {text[:300]}{key_hint(cfg.exchange, text)}")
        up.stop()
        return 2
    try:
        write_state(cfg.dir / C.MARKETS_NAME, {"t": time.time(), "exchange": cfg.exchange,
                                               "markets": market_rows(up)})
    except Exception as e:                                   # noqa: BLE001 (only the panel's)
        log(f"{cfg.name}: cannot write {C.MARKETS_NAME}: {e}")
    # the gateway's own risk limits (atjte.gateways.risk): built before the
    # gateway, whose gate and fills it serves; it cancels through the gateway
    from atjte.gateways import risk as R
    from .gateway import GatewayRefusal
    holder: dict = {}
    nav = None

    def _usd_per(account: str) -> dict:
        d = (nav.days.get(account) or {}) if nav is not None else {}
        return d.get("usd_per") or {}

    def _alert(level: str, title: str, text: str, key: str = "", resolve: bool = False):
        from atjte import notify
        notify.send(level, title, text, key=key, resolve=resolve,
                    source=f"gateway {cfg.name}", start=cfg.dir, log=log)

    risk = R.GatewayRisk(cfg.dir, cfg.risk, name=cfg.name,
                         cancel=lambda a: holder["gw"].cancel_account_orders(a),
                         notify=_alert, rates=_usd_per,
                         refusal=lambda t: GatewayRefusal(t, R.ERROR_TYPE), log=log)
    if cfg.risk.any:
        log(f"{cfg.name}: risk limits — " + ", ".join(
            f"{k} {v}" for k, v in cfg.risk.as_dict().items() if v is not None))
    for a, st in risk.accounts.items():
        if st.get("halted"):
            log(f"{cfg.name}: risk: {a} is HALTED since {st.get('halted_t')}: {st['halted']}")
    gw = CcxtGateway(up, port=cfg.listen_port, token=cfg.token,
                     owners_file=cfg.dir / C.OWNERS_NAME,
                     allowed_clients=set(cfg.clients), msgs_per_min=cfg.msgs_per_min,
                     max_inflight=cfg.max_inflight, account_dms_s=cfg.account_dms_s,
                     log=log, risk=risk)
    holder["gw"] = gw
    gw.start()
    from atjte.gateways.accounts import AccountPublisher
    build = gw.account_snapshot
    if up.exchange_id == "okx":
        # each account's NAV over the UTC day, net of transfers (nav_day.json)
        from atjte.gateways import nav_day as ND

        def _read(account: str, what: str, args: dict):
            return gw._reads.get(account, what, args, lambda: up.read(account, what, args))
        nav = ND.NavDay(cfg.dir, ND.okx_ledger(lambda a, w, x: up.read(a, w, x)),
                        rates=lambda a: ND.usd_rates((_read(a, "fetch_balance", {}) or {}).get("info")),
                        log=log)
        if cfg.risk.drawdown is not None:
            # every snapshot reads the transfers too: a deposit is netted out
            # before the drawdown can see it (risk's confirmation covers the rest)
            nav.flows_every_s = cfg.accounts_every_s
        build = lambda: risk.on_snapshot(nav.annotate(gw.account_snapshot()))  # noqa: E731
    accounts = AccountPublisher(cfg.dir, build, name=cfg.name, venue="ccxt",
                                every_s=cfg.accounts_every_s,
                                enabled=cfg.publish_accounts, log=log)
    accounts.start()
    if not cfg.token:
        log(f"WARNING: no {C.TOKEN_NAME} — any process on this machine can attach")
    state = cfg.dir / C.STATE_NAME
    stop_requested(cfg.dir)                 # a stale signal must not stop this start
    # closing ACP: its shutdown sweep (cancel.request) and its heartbeat as a
    # lease, so a panel killed outright cannot leave this gateway running
    SD.discard_stale_request(cfg.dir)
    lease = SD.PanelLease(SD.GATEWAY_LEASE_S)
    try:
        while not stop.wait(1.0):
            s = gw.status()
            ups = s["upstream"]
            ready = bool(ups["public_ok"]) and all(ups["accounts"].values())
            write_state(state, {"name": cfg.name, "pid": os.getpid(), "t": time.time(),
                                "dialect": "ccxt", "venue": "ccxt",
                                "exchange": cfg.exchange,
                                "listen_port": gw.port, "clients_allowed": list(cfg.clients),
                                "token_set": bool(cfg.token),
                                "publish_accounts": cfg.publish_accounts, "accounts": list(cfg.accounts),
                                "session": {"ready": ready,
                                            "state": "ready" if ready else "degraded",
                                            "reason": "" if ready else "a stream is down",
                                            "last_error": ups.get("last_error", "")},
                                **s})
            risk.check_reset_signal()
            risk.check_stale()
            if SD.daemon_tick(cfg.dir, gw.cancel_bot_orders, lease, log):
                break
            if stop_requested(cfg.dir):
                log(f"{cfg.name}: stop signal — shutting down cleanly")
                break
    finally:
        accounts.stop()
        gw.stop()
        up.stop()
        try:
            state.unlink()
        except OSError:
            pass
        log(f"{cfg.name}: stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
