"""``atjte-gateway <name>`` for an ATJ Feed gateway (``--venue atjfeed``).

Loads the folder (:mod:`.config`), connects the venues' public websockets,
writes the folder's ``markets.json``, then serves the aggregate over loopback until Ctrl+C / SIGTERM or a
``stop.signal`` dropped into the folder by the panel. Every second it writes
``gateway_state.json`` — the heartbeat the panel reads, names and counts
only.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time

from atjte.gateways.hyperliquid.daemon import stop_requested, write_state

from .. import shutdown as SD
from . import config as C


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="atjte-gateway (atjfeed)")
    ap.add_argument("gateway", nargs="?", help="the gateway, by name or path")
    ap.add_argument("--list", action="store_true", help="list the ATJ Feed gateways")
    ap.add_argument("--new", metavar="NAME", default=None,
                    help="create a gateway folder from the template")
    ap.add_argument("--venue", default="atjfeed", choices=["atjfeed"])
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
                print(f"{d.name:<20} bases={','.join(s['bases'])} "
                      f"venues={len(s['venues'])} port={s['listen_port']}")
            except C.ConfigError as e:
                print(f"{d.name:<20} ERROR {e}")
        return 0
    if args.new:
        try:
            d = C.scaffold(args.new)
        except C.ConfigError as e:
            print(f"cannot create {args.new}: {e}")
            return 2
        print(f"created {d}\n  1. pick the coins and venues in {d / C.CONFIG_NAME}\n"
              f"  2. start it from the Gateways page or atjte-gateway {args.new}")
        return 0
    if not args.gateway:
        ap.error("name a gateway (or --list / --new NAME)")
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
    from atjte.gateways.databento.gateway import DatabentoGateway
    from .upstream import DATASET, FeedUpstream

    stop = threading.Event()
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, lambda *_a: stop.set())
            except (ValueError, OSError):
                pass
    try:
        import websockets  # noqa: F401
    except ImportError:
        print(f"{cfg.name}: the ATJ Feed gateway needs the websockets package "
              f"(pip install \"atjte[atjfeed]\")")
        return 2
    from atjte.gateways.remote import RemoteError, resolve_listen_host
    try:
        host = resolve_listen_host(cfg.listen_host)
    except RemoteError as e:
        print(f"{cfg.name}: cannot start — {e}")
        return 2
    up = FeedUpstream(cfg.bases, cfg.venues, hz=cfg.hz, stale_s=cfg.stale_s,
                      outlier_bps=cfg.outlier_bps, min_vol_usd=cfg.min_vol_usd, log=log)
    minutes = cfg.dir / "history_1m.json"
    try:
        n = up.load_minutes(json.loads(minutes.read_text(encoding="utf-8")))
        log(f"{cfg.name}: {n} minute(s) of the 24 h history reloaded")
    except (OSError, ValueError):
        pass
    up.start()
    write_state(cfg.dir / C.MARKETS_NAME, {"t": time.time(), "dataset": DATASET,
                                            "markets": up.market_rows()})
    if host != "127.0.0.1":
        log(f"{cfg.name}: serving the TAILNET on {host}:{cfg.listen_port} (not loopback)")
    gw = DatabentoGateway(up, host=host, port=cfg.listen_port, token=cfg.token,
                          allowed_clients=set(cfg.clients), log=log,
                          label="atj feed gateway", source="ATJ Feed")
    gw.start()
    if not cfg.token:
        log(f"WARNING: no {C.TOKEN_NAME} — any process on this machine can attach")
    state = cfg.dir / C.STATE_NAME
    stop_requested(cfg.dir)                 # a stale signal must not stop this start
    # closing ACP: its shutdown sweep (cancel.request) and its heartbeat as a
    # lease, so a panel killed outright cannot leave this gateway running
    SD.discard_stale_request(cfg.dir)
    lease = SD.PanelLease(SD.GATEWAY_LEASE_S)
    saved_t = time.time()

    def save_minutes() -> None:
        try:
            write_state(minutes, up.dump_minutes())
        except Exception as e:                               # noqa: BLE001
            log(f"{cfg.name}: the 24 h history was not saved ({type(e).__name__}: {e})")

    def backfill() -> None:
        # the day's minutes this feed has no record of (it was not running,
        # every venue was down), from the venues' public 1 m candles: at
        # start, then every few minutes (beside the live feed: a slow REST
        # call holds nothing up)
        from . import backfill as BF
        tries: dict = {}
        first = True
        while first or not stop.wait(BF.EVERY_S):
            try:
                if BF.run(up, log, tries=tries, recent_s=0.0 if first else BF.RECENT_S):
                    save_minutes()
            except Exception as e:                           # noqa: BLE001
                log(f"{cfg.name}: today's history was not backfilled ({type(e).__name__}: {e})")
            first = False

    threading.Thread(target=backfill, name="atjfeed-backfill", daemon=True).start()

    try:
        while not stop.wait(1.0):
            if time.time() - saved_t >= 60.0:
                saved_t = time.time()
                save_minutes()
            s = gw.status()
            write_state(state, {"name": cfg.name, "pid": os.getpid(), "t": time.time(),
                                "dialect": "atjfeed", "venue": "atjfeed",
                                "listen_port": gw.port, "listen_host": host,
                                "clients_allowed": list(cfg.clients),
                                "token_set": bool(cfg.token), "dataset": DATASET,
                                "bases": list(cfg.bases), "venues": list(cfg.venues), **s})
            if SD.daemon_tick(cfg.dir, None, lease, log):
                break
            if stop_requested(cfg.dir):
                log(f"{cfg.name}: stop signal — shutting down cleanly")
                break
    finally:
        gw.stop()
        up.stop()
        save_minutes()
        try:
            state.unlink()
        except OSError:
            pass
        log(f"{cfg.name}: stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
