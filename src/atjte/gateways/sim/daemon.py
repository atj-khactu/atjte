"""``atjte-gateway NAME`` for a PAPER gateway (``gateways/sim/NAME``): the
IBKR gateway's machinery over a simulated venue that fills against a
Databento gateway's live quotes (:mod:`.upstream`, :mod:`.book`). No broker,
no account, no TWS: the positions and cash are this folder's
``sim_state.json``, the fills ``sim_fills.jsonl``."""
from __future__ import annotations

import os
import signal
import sys
import threading
import time

from atjte.gateways.hyperliquid.daemon import stop_requested, write_state

from .. import shutdown as SD
from . import config as C


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def main(argv=None) -> int:
    args = [a for a in (sys.argv[1:] if argv is None else argv) if not a.startswith("-")]
    if not args:
        print("usage: atjte-gateway NAME   (a folder under gateways/sim/)")
        return 2
    try:
        cfg = C.load(args[0])
    except C.ConfigError as e:
        print(f"paper gateway: {e}")
        return 2
    from atjte.gateways.databento import config as DC
    from atjte.gateways.exante.quotes import DatabentoQuotes
    from atjte.gateways.hyperliquid import cloid as CL
    from atjte.gateways.ibkr.gateway import IbkrGateway

    from .book import SimBook
    from .upstream import SimUpstream, build_markets

    quotes = None
    if cfg.quote_gateway:
        try:
            port, dataset = DC.listen_port_of(cfg.quote_gateway), DC.dataset_of(cfg.quote_gateway)
        except DC.ConfigError as e:
            print(f"{cfg.name}: quote_source: {e}")
            return 2
        quotes = DatabentoQuotes(port=port, token=cfg.quote_token, client=f"sim:{cfg.name}",
                                 gateway=cfg.quote_gateway, dataset=dataset, log=log)
    markets, db_of = build_markets(cfg.markets)
    book_holder = {}

    def spec(symbol):
        return book_holder["up"].spec(symbol)

    def fee(symbol):
        return cfg.fee_option if markets[symbol].get("option") else cfg.fee_future

    book = SimBook(spec=spec, fee=fee,
                   start_cash={a: cfg.start_cash_usd for a in cfg.accounts},
                   future_margin=cfg.future_margin_usd)
    up = SimUpstream(accounts=cfg.accounts, markets=markets, db_of=db_of, quotes=quotes,
                     book=book, state_dir=cfg.dir, log=log)
    book_holder["up"] = up
    stop = threading.Event()
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, lambda *_a: stop.set())
            except (ValueError, OSError):
                pass
    log(f"{cfg.name}: PAPER (simulated) — {len(markets)} markets, quotes from "
        f"{cfg.quote_gateway or 'nowhere'}, cash {', '.join(f'{a} {book.cash[a]:,.0f} USD' for a in cfg.accounts)}, "
        f"{len(book.fills)} fill(s) on file; fills: a crossing order at the touch (taker), "
        f"a resting one at its price once the other side reaches it (maker)")
    up.start()
    from atjte.gateways.ibkr.daemon import write_markets
    write_markets(cfg.dir, "paper", up)
    gw = IbkrGateway(up, port=cfg.listen_port, token=cfg.token,
                     slots=CL.SlotRegistry(cfg.dir / "slots.json"),
                     allowed_clients=set(cfg.clients), msgs_per_min=cfg.msgs_per_min,
                     network="paper", log=log)
    gw.start()
    from atjte.gateways.accounts import AccountPublisher
    accounts = AccountPublisher(cfg.dir, gw.account_snapshot, name=cfg.name, venue="sim",
                                every_s=cfg.accounts_every_s, enabled=cfg.publish_accounts,
                                log=log)
    accounts.start()
    if not cfg.token:
        log(f"WARNING: no {C.TOKEN_NAME} in {C.ENV_NAME} — any process on this machine can "
            f"attach")
    hedge_gw = None
    if cfg.hedge is not None:
        from atjte.clients.gateway import MT5GatewayClient
        from atjte.gateways.mt5.gateway import MT5Gateway
        from .hedge import SimHedgeBackend
        h = cfg.hedge
        ref = MT5GatewayClient(magic=h["price_magic"], gateway_port=h["price_gateway_port"],
                               gateway_token=cfg.mt5_token, client_name=f"sim_{cfg.name}_prices",
                               readonly=True, log=log)
        backend = SimHedgeBackend(ref, start_cash_usd=h["start_cash_usd"],
                                  margin_pct=h["margin_pct"],
                                  commission_per_lot=h["commission_per_lot"],
                                  state_dir=cfg.dir, log=log)
        try:
            backend.connect()
        except Exception as e:                          # noqa: BLE001
            log(f"{cfg.name}: simulated hedge NOT started — its price source (MT5 gateway "
                f"on {h['price_gateway_port']}) is not reachable: {e}")
        else:
            hedge_gw = MT5Gateway(backend, port=h["listen_port"], token=cfg.mt5_token, log=log)
            hedge_gw.label = "sim hedge"
            hedge_gw.start()
            log(f"{cfg.name}: simulated HEDGE account on 127.0.0.1:{h['listen_port']} (MT5 "
                f"wire), priced read-only from the MT5 gateway on {h['price_gateway_port']}; "
                f"cash {backend.cash:,.0f} USD, {len(backend.tickets)} ticket(s), margin "
                f"{h['margin_pct']:g}%")
            if not cfg.mt5_token:
                log(f"WARNING: no {C.MT5_TOKEN_NAME} in {C.ENV_NAME} — the hedge listener "
                    f"takes any client, and the price lease may be refused")
    state = cfg.dir / "gateway_state.json"
    stop_requested(cfg.dir)
    SD.discard_stale_request(cfg.dir)
    lease = SD.PanelLease(SD.GATEWAY_LEASE_S)
    try:
        while not stop.wait(1.0):
            s = gw.status()
            ready = bool(s["upstream"]["public_ok"]) or not s["upstream"]["symbols"]
            write_state(state, {"name": cfg.name, "pid": os.getpid(), "t": time.time(),
                                "dialect": "sim", "venue": "sim", "network": "paper",
                                "listen_port": gw.port, "token_set": bool(cfg.token),
                                "accounts": list(cfg.accounts),
                                "session": {"ready": ready,
                                            "state": "ready" if ready else "degraded",
                                            "reason": "" if ready else
                                            "a symbol's Databento quotes are down or stale"},
                                **s,
                                "hedge": (None if hedge_gw is None else
                                          {"listen_port": hedge_gw.port,
                                           "session": hedge_gw.session()})})
            if SD.daemon_tick(cfg.dir, gw.cancel_bot_orders, lease, log):
                break
            if stop_requested(cfg.dir):
                log(f"{cfg.name}: stop signal — shutting down cleanly")
                break
    finally:
        stop.set()
        accounts.stop()
        if hedge_gw is not None:
            hedge_gw.stop()
            hedge_gw.backend.disconnect()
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
