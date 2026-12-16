"""``python -m atjte …`` / the ``atjte`` console script.

    atjte bot <strategy_dir> [--type T] [--check]   run one strategy (see atjte.runtime)
    atjte migrate <project_dir> [--dry-run]         convert an old-layout project
    atjte workspace                                 how the workspace resolves
    atjte version
    atjte mt5-probe                                 the MT5 probe (credentials in ATJ_MT5_* env vars)
    atjte fixcheck <gateway|strategy_dir> [--md] [--send]
                                                    prove a Kraken FIX session (atjte.fix.check):
                                                    TLS, logon, heartbeats, the encode path — no
                                                    ccxt, no MT5, no state files touched
    atjte report <strategy_dir> [--days N] [--json] what the bot reported (atjte.reporting): account,
                                                    position, MT5 book, realized PnL by day — no venue call
    atjte spread-history --exchange X --symbol S --gateway-port P --mt5-symbol M
                         --mt5-port Q --timeframe 1h --since YYYY-MM-DD --out FILE
                                                    the historical spread of ANY venue symbol vs
                                                    ANY MT5 symbol, through their gateways
                                                    (read-only; atjte.spread_history)
    atjte account-ledger fetch <gateway> | import-hyperliquid <gateway> --file F | status
                                                    the ACCOUNT ledger: every trade, funding,
                                                    deal, deposit / withdrawal of a gateway's
                                                    account, kept forever (atjte.account_ledger)
    atjte gateway NAME | --new NAME --venue V | …   exactly ``atjte-gateway`` — here so a frozen
                                                    application can run its gateways by
                                                    relaunching itself, as it does its bots
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

COMMANDS = ("bot", "migrate", "workspace", "version", "mt5-probe", "report",
            "backfill", "fixcheck", "gateway", "reporter", "spread-history",
            "account-ledger", "panel", "simulator", "backtester", "backtest", "gateway-host",
            "remote-gateway")

#: what each gateway kind speaks to its platform with — most are imported
#: lazily, so a missing one shows only when that gateway starts
#: (``atjte version --libs`` imports them all; a release build's smoke test
#: requires it to pass)
GATEWAY_LIBS = (("ccxt", "ccxt.pro"), ("kraken FIX", "simplefix"),
                ("mt5", "MetaTrader5"), ("ctrader", "google.protobuf"),
                ("ibkr", "ib_async"), ("databento", "databento"), ("atjfeed", "websockets"))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="atjte", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("bot", help="run one strategy folder")
    b.add_argument("strategy_dir", type=Path)
    b.add_argument("--type", dest="type_name", default=None,
                   help="library type to run (default: the folder's name / STRATEGY_TYPE)")
    b.add_argument("--check", action="store_true",
                   help="bind and print what resolved (identity, mode, credential sources) without running")

    m = sub.add_parser("migrate", help="convert an old-layout project to the library layout")
    m.add_argument("project_dir", type=Path)
    m.add_argument("--dry-run", action="store_true")

    sub.add_parser("workspace", help="show how the workspace resolves")
    ty = sub.add_parser("types", help="the workspace's IMPORTED strategy types "
                                      "(list / check / install / new)")
    ty.add_argument("action", choices=("list", "check", "install", "new"))
    ty.add_argument("source", nargs="?",
                    help="check / install: a strategy type package (folder or .zip); "
                         "new: the new type's name")
    ty.add_argument("--base", default="single_exchange",
                    choices=("single_exchange", "cross_exchange"), help="new: what it subclasses")
    ty.add_argument("--label", default="", help="new: its display name")
    ty.add_argument("--author", default="", help="new: the metadata's author")
    ty.add_argument("--dir", type=Path, default=Path("."),
                    help="new: the folder to create it in (default: here)")
    ty.add_argument("--replace", action="store_true",
                    help="install: replace an installed type of the same name")
    v = sub.add_parser("version", help="print the library version")
    v.add_argument("--libs", action="store_true",
                   help="also import every gateway's platform library and say which "
                        "fail (exit 1 if any)")
    sub.add_parser("mt5-probe", help="attach to MT5 and report the account (ATJ_MT5_* env vars)")
    sub.add_parser("reporter", add_help=False,
                   help="the reporting database: run | rebuild [--strategy KEY] | status")
    sub.add_parser("account-ledger", add_help=False,
                   help="the account ledger: fetch <gateway> | import-hyperliquid | status")
    sub.add_parser("gateway", add_help=False,
                   help="run or create a gateway (the arguments of atjte-gateway)")

    fx = sub.add_parser("fixcheck", help="prove a Kraken FIX session end to end "
                                         "(no orders unless --send)")
    fx.add_argument("strategy_dir", type=Path, metavar="gateway_or_strategy_dir",
                    help="a Kraken FIX gateway (name or folder) or a strategy folder")
    fx.add_argument("--md", action="store_true",
                    help="probe the MARKET DATA session (no credentials) instead")
    fx.add_argument("--send", action="store_true",
                    help="place, amend, cancel and mass-cancel for real "
                         "(a sandbox host needs nothing else; LIVE_TRADING is "
                         "not involved)")
    fx.add_argument("--live", dest="fix_live", action="store_true",
                    help="allow --send against a NON-sandbox gateway")
    fx.add_argument("--json", dest="fix_json", action="store_true",
                    help="only the JSON object, nothing on stderr")

    gh = sub.add_parser("gateway-host", help="run this machine as a GATEWAY HOST: gateways "
                                             "(MT5, Databento) for bots on other machines, "
                                             "over Tailscale, with a page to run them")
    gh.add_argument("--dir", type=Path, default=None,
                    help="its folder (default ~/atjte-gateway-host): a workspace of gateways")
    gh.add_argument("--port", type=int, default=None,
                    help="the page and status port (default 8790)")
    gh.add_argument("--show-key", action="store_true",
                    help="print the page's admin key and exit")
    rg = sub.add_parser("remote-gateway", help="this workspace's gateways on OTHER machines "
                                               "(a gateway host's connection strings)")
    rg_sub = rg.add_subparsers(dest="rg_command", required=True)
    rga = rg_sub.add_parser("add", help="register a gateway from its connection string")
    rga.add_argument("connection", nargs="?", default=None,
                     help="atjgw://… (omit it to paste it at a prompt, unechoed)")
    rga.add_argument("--name", default="", help="its name here (default: its own)")
    rga.add_argument("--replace", action="store_true", help="update an entry of that name")
    rg_sub.add_parser("list", help="list the registered remote gateways")
    rgr = rg_sub.add_parser("remove", help="unregister one (it runs on, on its host)")
    rgr.add_argument("name")

    pn = sub.add_parser("panel", help="the Strategy Panel: the workspace's Single-Exchange "
                                      "strategies in the terminal, or --web in the browser "
                                      "(pip install atjte[panel])")
    pn.add_argument("--web", action="store_true",
                    help="serve it in the browser, on loopback only")
    pn.add_argument("--port", type=int, default=None,
                    help="--web: the local port (default 8069, or ATJTE_PANEL_PORT)")
    pn.add_argument("--open", action="store_true", help="--web: open it in the browser")
    ts = pn.add_mutually_exclusive_group()
    ts.add_argument("--tailscale", action="store_true",
                    help="--web: also serve the tailnet (the name from `tailscale status`); "
                         "then run `tailscale serve --bg <port + 1>` once")
    ts.add_argument("--tailscale-name", metavar="NAME",
                    help="--web: also serve the tailnet at https://NAME (host.tailnet.ts.net)")
    pn.add_argument("--workspace", metavar="NAME",
                    help="open this workspace: its name (or a folder) (default: the one "
                         "chosen last on the panel's Settings tab, else ATJTE_HOME / the "
                         "folder's own)")
    pn.add_argument("--tailscale-port", type=int, metavar="Q",
                    help="--web: the port `tailscale serve` forwards to (default: --port + 1)")
    pn.add_argument("--allow-user", action="append", default=[], metavar="LOGIN",
                    help="--web: a Tailscale login allowed in over the tailnet (repeatable; "
                         "none = every device on the tailnet)")
    pa = pn.add_argument_group("sign-in (--web; atjte.panel.auth)")
    pa.add_argument("--google-login", action="store_true",
                    help="sign in with Google first (needs --allow-email and the OAuth client)")
    pa.add_argument("--allow-email", action="append", default=[], metavar="ADDRESS",
                    help="a Google account allowed to sign in (repeatable)")
    pa.add_argument("--google-client", type=Path, metavar="FILE",
                    help="the OAuth client's JSON from Google Cloud (default: "
                         "ATJTE_PANEL_GOOGLE_CLIENT_ID / _SECRET)")
    pa.add_argument("--2fa", dest="totp", action="store_true",
                    help="after Google, an authenticator-app code (set up at the first sign-in)")
    pa.add_argument("--pin", action="store_true",
                    help="ask for a PIN first: ATJTE_PANEL_PIN from the environment, else the "
                         "workspace's env/.env (6+ digits)")
    pa.add_argument("--session-hours", type=float, default=None, metavar="H",
                    help="sign in again after H hours (default 12)")
    pa.add_argument("--allow-ip", action="append", default=[], metavar="ADDR/NET",
                    help="only these addresses or networks, e.g. 100.101.102.103 or "
                         "100.64.0.0/10 (repeatable; over Tailscale: the device's tailnet "
                         "address)")
    pa.add_argument("--reset-2fa", metavar="ADDRESS",
                    help="delete ADDRESS's 2FA setup (it sets up again at its next sign-in), "
                         "then exit")
    pa.add_argument("--sign-out-everyone", action="store_true",
                    help="end every session (a new signing key), then exit")

    sm = sub.add_parser("simulator", help="the Simulator: a strategy on the Strategy Panel "
                                         "replayed over its market's history — in the "
                                         "terminal, or --web in the browser (the panel's "
                                         "server, its /simulator page)")
    sm.add_argument("--web", action="store_true", help="serve it in the browser, loopback only")
    sm.add_argument("--port", type=int, default=None,
                    help="--web: the local port (the Strategy Panel's: default 8069, or "
                         "ATJTE_PANEL_PORT)")
    sm.add_argument("--open", action="store_true", help="--web: open it in the browser")
    sm.add_argument("--workspace", metavar="NAME", help="open this workspace (as atjte panel)")

    bt = sub.add_parser("backtester", help="the Backtester: the Strategy Panel's templates "
                                          "backtested on bars, with Lambda (an AI assistant) — "
                                          "in the terminal, or --web in the browser "
                                          "(pip install atjte[backtester])")
    bt.add_argument("--web", action="store_true", help="serve it in the browser, loopback only")
    bt.add_argument("--port", type=int, default=None,
                    help="--web: the local port (the Strategy Panel's: default 8069, or "
                         "ATJTE_PANEL_PORT; the Backtester is its /backtester page)")
    bt.add_argument("--open", action="store_true", help="--web: open it in the browser")
    bt.add_argument("--workspace", metavar="NAME", help="open this workspace (as atjte panel)")
    bk = sub.add_parser("backtest", help="backtest one template on a bar set and print the "
                                         "figures (JSON; no AI, no app)")
    bk.add_argument("template", help="a template's name (atjte backtest --list)", nargs="?")
    bk.add_argument("--bars", help="a bar set id (python -m atjte.backtester.bars list)")
    bk.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="an input (repeatable); values are Python literals")
    bk.add_argument("--sweep", action="append", default=[], metavar="NAME=V1,V2",
                    help="sweep an input (repeatable, at most 3, 60 runs)")
    bk.add_argument("--sim", action="append", default=[], metavar="NAME=VALUE",
                    help="a simulator setting: half_spread_bps, maker_fee_bps, taker_fee_bps, "
                         "fill (through|touch), capital, ...")
    bk.add_argument("--list", action="store_true", help="list the templates and bar sets")

    r = sub.add_parser("report", help="print a strategy folder's report (no venue connection)")
    r.add_argument("strategy_dir", type=Path)
    r.add_argument("--days", type=int, default=None,
                   help="daily PnL for the last N local days (default: the whole history)")
    r.add_argument("--json", action="store_true", help="the summary as JSON")

    bf = sub.add_parser("backfill", help="rebuild a strategy's report history from the venues "
                                          "(the exchange's own trades + the MT5 deal history)")
    bf.add_argument("strategy_dir", type=Path)
    bf.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                    help="start of the window, UTC (default: as far back as the venue serves)")
    bf.add_argument("--no-venue", action="store_true", help="skip the quote exchange's fills")
    bf.add_argument("--refresh", action="store_true",
                    help="also REPLACE fills already on file with the freshly "
                         "fetched copy (picks up fields the stored rows predate, "
                         "such as the venue's own realized PnL)")
    bf.add_argument("--no-mt5", action="store_true", help="skip the MT5 deal history")
    bf.add_argument("--mt5-offset-h", type=float, default=None,
                    help="the broker clock's offset from UTC in hours (needed when the market "
                         "is closed and no fresh tick can tell)")
    bf.add_argument("--keep-seed", action="store_true",
                    help="never rewrite seed.json (default: flat at the earliest fill when the "
                         "backfill reaches further back than the seed)")
    bf.add_argument("--dry-run", action="store_true", help="fetch and count, write nothing")
    bf.add_argument("--json", action="store_true", help="the summary as JSON")

    sh = sub.add_parser("spread-history", help="fetch the historical spread of a venue symbol "
                                               "vs an MT5 symbol through their gateways")
    sh.add_argument("--exchange", required=True, help="the venue's exchange id (ibkr, "
                                                      "hyperliquid, coinbase, krakenfutures, …)")
    sh.add_argument("--symbol", required=True, help="the venue market (CCXT symbol)")
    sh.add_argument("--gateway-port", type=int, required=True,
                    help="the venue gateway's listen_port")
    sh.add_argument("--account", default="main", help="the gateway account (default main)")
    sh.add_argument("--network", default="", help="mainnet / testnet, live / paper")
    sh.add_argument("--fix", action="store_true", help="the gateway is a Kraken FIX gateway")
    sh.add_argument("--mt5-symbol", required=True)
    sh.add_argument("--mt5-port", type=int, required=True,
                    help="the hedge gateway's listen_port (MT5, cTrader, or an IBKR "
                         "gateway's hedge port)")
    sh.add_argument("--mt5-kind", default=None, choices=["mt5", "ctrader", "ibkr"],
                    help="the hedge gateway's kind (default: the instance on --mt5-port)")
    sh.add_argument("--timeframe", default="1h", help="1m 5m 15m 30m 1h 4h 1d")
    sh.add_argument("--since", required=True, metavar="YYYY-MM-DD", help="UTC")
    sh.add_argument("--until", default=None, metavar="YYYY-MM-DD", help="UTC (default now)")
    sh.add_argument("--mt5-offset-h", type=float, default=None,
                    help="the broker clock's offset from UTC (needed when the MT5 market "
                         "is closed)")
    sh.add_argument("--label", default="", help="a name for the series (the page shows it)")
    sh.add_argument("--price", default="trades", choices=["trades", "mid"],
                    help="a data gateway's price basis: trade bars, or the bid/offer mid")
    sh.add_argument("--quote-only", action="store_true",
                    help="only ask what the fetch costs (a billed data gateway: "
                         "Databento) and print it as a QUOTE line; fetch nothing")
    sh.add_argument("--max-cost", type=float, default=None, metavar="USD",
                    help="the cost the operator confirmed: a billed fetch quoted above "
                         "it is refused (required for Databento)")
    sh.add_argument("--append", action="store_true",
                    help="extend the series already in --out (same pair and timeframe) "
                         "from its last bar instead of fetching the whole window")
    sh.add_argument("--out", type=Path, default=None, help="the JSON file to write")
    return p


def _remote_gateway(args) -> int:
    from atjte import workspace
    from atjte.gateways import remote
    ws = workspace.current()
    try:
        if args.rg_command == "add":
            text = args.connection
            if not text:
                import getpass
                text = getpass.getpass("connection string (atjgw://…): ")
            r = remote.add(ws, text, args.name, replace=args.replace)
            print(f"added {r.name}: {r.kind} at {r.host}:{r.port} (status :{r.status_port}); "
                  f"its token is {r.token_name} in {ws.env_file}")
        elif args.rg_command == "list":
            rows = remote.entries(ws)
            if not rows:
                print("no remote gateway in this workspace")
            for r in rows:
                print(f"{r.name:<20} {r.kind:<10} {r.host}:{r.port}  status :{r.status_port}"
                      + (f"  (there: {r.source})" if r.source and r.source != r.name else ""))
        elif args.rg_command == "remove":
            remote.remove(ws, args.name)
            print(f"removed {args.name} (it runs on, on its host)")
    except remote.RemoteError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


def _console_safe() -> None:
    """A Windows console may still be cp1252: never let a non-ASCII character
    in a message (the engines log with dashes and arrows) crash a command."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _types_cmd(args) -> int:
    """``atjte types list | check <pkg> | install <pkg> [--replace] | new NAME``."""
    from . import custom_types as ct
    if args.action == "new":
        if not args.source:
            print("atjte types new: name the type (lower_case)", file=sys.stderr)
            return 2
        try:
            folder = ct.new_package(args.dir, str(args.source), args.base,
                                    label=args.label, author=args.author)
        except ct.ManifestError as e:
            print(f"atjte types new: {e}", file=sys.stderr)
            return 2
        print(f"created {folder}: fill in its description, metadata (tags, requirements), "
              f"legs and inputs in {ct.MANIFEST}, the logic in {folder.name}.py")
        return 0
    if args.action == "list":
        rows = [{"name": t.name, "label": t.manifest.label, "base": t.manifest.base,
                 "legs": t.manifest.legs, "path": str(t.path), "code_hash": t.code_hash}
                for t in ct.installed().values()]
        print(json.dumps(rows, indent=2))
        return 0
    if args.source is None:
        print(f"atjte types {args.action}: name the package (folder or .zip)", file=sys.stderr)
        return 2
    try:
        if args.action == "check":
            m, digest, _root, tmp = ct.inspect_package(args.source)
            if tmp is not None:
                tmp.cleanup()
            meta = m.metadata
            print(json.dumps({"name": m.name, "label": m.label, "base": m.base,
                              "metadata": {"author": meta.author, "version": meta.version,
                                           "created": meta.created, "tags": list(meta.tags),
                                           "requirements": list(meta.requirements)},
                              "legs": m.legs, "code_hash": digest,
                              "inputs": [i.name for i in m.inputs],
                              "exposed": [i.name for i in m.exposed]}, indent=2))
            return 0
        t = ct.install(Path(args.source), replace=args.replace)
    except ct.ManifestError as e:
        print(f"atjte types: {e}", file=sys.stderr)
        return 2
    print(f"installed {t.name} at {t.path} (code {t.code_hash[:16]})")
    return 0


def _panel_cmd(args) -> int:
    """``atjte panel [--web ...]``: the Strategy Panel (:mod:`atjte.panel`)."""
    import os
    from . import workspace
    from .panel import workspaces
    try:
        ws = workspaces.resolve(args.workspace)
    except workspace.WorkspaceNotFound as e:
        print(f"atjte panel: {e}", file=sys.stderr)
        return 2
    try:
        workspaces.remember(ws)          # on the Settings tab's list, and the current one
    except OSError as e:
        print(f"atjte panel: could not save the workspace list ({e})", file=sys.stderr)
    workspaces.activate(ws)
    if args.reset_2fa or args.sign_out_everyone:
        from .panel import auth
        store = auth.Store(ws.root)
        if args.reset_2fa:
            done = store.reset(args.reset_2fa)
            print(f"2FA of {args.reset_2fa}: " + ("deleted; it sets up again at its next "
                                                  "sign-in" if done else "none was set up"))
        if args.sign_out_everyone:
            store.new_key()
            print("every session ended: restart the panel, then sign in again")
        return 0
    signin = (args.google_login or args.allow_email or args.google_client or args.totp
              or args.allow_ip or args.session_hours or args.pin)
    web_only = (args.open or args.tailscale or args.tailscale_name or args.allow_user
                or args.tailscale_port or args.port or signin)
    if not args.web:
        if web_only:
            print("atjte panel: --port / --open / --tailscale* / --allow-user and the "
                  "sign-in flags need --web",
                  file=sys.stderr)
            return 2
        try:
            from .panel.app import main as panel_main
        except ImportError as e:
            print(f"atjte panel: {e} (pip install atjte[panel])", file=sys.stderr)
            return 2
        panel_main(ws)
        return 0
    try:
        from .panel import web
    except ImportError as e:
        print(f"atjte panel: {e}", file=sys.stderr)
        return 2
    ts_name = args.tailscale_name
    if args.tailscale:
        try:
            ts_name = web.tailscale_name()
        except web.TailscaleError as e:
            print(f"atjte panel --tailscale: {e}", file=sys.stderr)
            return 2
    if (args.allow_user or args.tailscale_port) and not ts_name:
        print("atjte panel: --allow-user / --tailscale-port need --tailscale or "
              "--tailscale-name", file=sys.stderr)
        return 2
    port = args.port or int(os.environ.get("ATJTE_PANEL_PORT") or web.DEFAULT_PORT)
    from .panel import auth
    try:
        cfg = auth.make_config(google=args.google_login, emails=args.allow_email,
                               totp=args.totp, allow_ips=args.allow_ip,
                               session_h=args.session_hours or auth.SESSION_H,
                               client_file=args.google_client, pin=args.pin,
                               env_file=getattr(ws, "env_file", None))
    except auth.AuthConfigError as e:
        print(f"atjte panel: {e}", file=sys.stderr)
        return 2
    server = web.make_server(ws, port, ts_name=ts_name, ts_port=args.tailscale_port,
                             allow_users=args.allow_user, auth_cfg=cfg)
    if args.open:
        import webbrowser
        webbrowser.open(f"http://{web.HOST}:{port}")
    server.serve()
    return 0


def _backtester_off(cmd: str) -> bool:
    """The Backtester is switched off for now (atjte.panel.apps): its code
    is kept; ATJTE_BACKTESTER=1 switches it on."""
    from .panel import apps
    if apps.backtester_enabled():
        return False
    print(f"{cmd}: the Backtester is switched off for now (its code is kept); "
          f"set {apps.ENABLE_ENV}=1 to switch it on", file=sys.stderr)
    return True


def _backtester_cmd(args) -> int:
    """``atjte backtester [--web]``: the Backtester (:mod:`atjte.backtester`)."""
    if _backtester_off(f"atjte {args.command}"):
        return 2
    import os
    from . import workspace
    try:
        from .panel import workspaces
        ws = workspaces.resolve(args.workspace)
    except ImportError as e:
        print(f"atjte backtester: {e} (pip install atjte[backtester])", file=sys.stderr)
        return 2
    except workspace.WorkspaceNotFound as e:
        print(f"atjte backtester: {e}", file=sys.stderr)
        return 2
    workspaces.activate(ws)
    if not args.web:
        if args.open or args.port:
            print("atjte backtester: --port / --open need --web", file=sys.stderr)
            return 2
        try:
            from .backtester.app import main as app_main
        except ImportError as e:
            print(f"atjte backtester: {e} (pip install atjte[backtester])", file=sys.stderr)
            return 2
        app_main(ws)
        return 0
    try:
        from .backtester import web
    except ImportError as e:
        print(f"atjte backtester: {e} (pip install atjte[backtester])", file=sys.stderr)
        return 2
    # the Strategy Panel's server: both apps on one port, the Backtester at /backtester
    port = args.port or int(os.environ.get("ATJTE_PANEL_PORT") or web.DEFAULT_PORT)
    server = web.make_server(ws, port)
    if args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}{web.PATH}")
    server.serve()
    return 0


def _simulator_cmd(args) -> int:
    """``atjte simulator [--web]``: the Simulator (:mod:`atjte.simulator`)."""
    import os
    from . import workspace
    try:
        from .panel import workspaces
        ws = workspaces.resolve(args.workspace)
    except ImportError as e:
        print(f"atjte simulator: {e} (pip install atjte[panel])", file=sys.stderr)
        return 2
    except workspace.WorkspaceNotFound as e:
        print(f"atjte simulator: {e}", file=sys.stderr)
        return 2
    workspaces.activate(ws)
    if not args.web:
        if args.open or args.port:
            print("atjte simulator: --port / --open need --web", file=sys.stderr)
            return 2
        from .simulator.app import main as app_main
        app_main(ws)
        return 0
    try:
        from .panel import apps, web
    except ImportError as e:
        print(f"atjte simulator: {e} (pip install atjte[panel])", file=sys.stderr)
        return 2
    # the Strategy Panel's server: every app on one port, the Simulator at /simulator
    port = args.port or int(os.environ.get("ATJTE_PANEL_PORT") or web.DEFAULT_PORT)
    server = web.make_server(ws, port)
    if args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}{apps.APPS['simulator'][1]}")
    server.serve()
    return 0


def _pairs(items, what: str) -> dict:
    import ast
    out = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise ValueError(f"{what} {item!r}: NAME=VALUE")
        try:
            out[name.strip()] = ast.literal_eval(value.strip())
        except (ValueError, SyntaxError):
            out[name.strip()] = value.strip()
    return out


def _backtest_cmd(args) -> int:
    """``atjte backtest TEMPLATE --bars ID``: one run, its figures as JSON."""
    if _backtester_off(f"atjte {args.command}"):
        return 2
    from . import workspace
    from .backtester import bars, harness, library
    try:
        ws = workspace.current()
    except workspace.WorkspaceNotFound:
        ws = None
    if args.list or not args.template:
        for t in library.templates(ws):
            print(json.dumps(t.summary()))
        for s in bars.bar_sets(ws) if ws else []:
            print(json.dumps(s.summary()))
        return 0
    t = library.find(ws, args.template)
    if t is None or not t.runnable:
        print(f"atjte backtest: {args.template}: "
              f"{t.why_not if t else 'no such template (--list)'}", file=sys.stderr)
        return 2
    s = bars.find(ws, args.bars or "") if ws and args.bars else None
    if s is None:
        print("atjte backtest: --bars ID (--list shows them)", file=sys.stderr)
        return 2
    try:
        inputs = _pairs(args.set, "--set")
        sim = _pairs(args.sim, "--sim")
        sweep = {k: list(v) if isinstance(v, tuple) else [v]
                 for k, v in _pairs(args.sweep, "--sweep").items()}
    except ValueError as e:
        print(f"atjte backtest: {e}", file=sys.stderr)
        return 2
    res = harness.run({"template_dir": str(t.path), "inputs": inputs, "bars_file": str(s.path),
                       "exchange": s.exchange, "symbol": s.symbol, "timeframe": s.timeframe,
                       "sim": sim, "sweep": sweep})
    if not res.get("ok"):
        print(f"atjte backtest: {res.get('error')}", file=sys.stderr)
        return 1
    print(json.dumps({"template": t.name, "bars": s.id, "inputs": res["inputs"],
                      "metrics": res["metrics"], "sweep": res["sweep"],
                      "notes": res["notes"]}, indent=2, default=str))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    _console_safe()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["gateway"]:
        # its own parser, and every venue's dispatch, live in the entry point
        from .gateways.fix.gateway import main as gateway_main
        return gateway_main(argv[1:])
    if argv[:1] == ["account-ledger"]:
        # its own parser: fetch / import-hyperliquid / status
        from .account_ledger import main as ledger_main
        return ledger_main(argv[1:])
    if argv[:1] == ["reporter"]:
        # its own parser: run / rebuild / status (atjte.reportdb.daemon)
        from .reportdb.daemon import main as reporter_main
        return reporter_main(argv[1:])
    args = _parser().parse_args(argv)
    if args.command == "version":
        from . import __version__
        print(f"atjte {__version__} (python {sys.version.split()[0]})")
        if not args.libs:
            return 0
        failed = 0
        for kind, module in GATEWAY_LIBS:
            try:
                __import__(module)
                print(f"  {kind}: {module} ok")
            except Exception as e:              # noqa: BLE001 — named, not raised
                failed += 1
                print(f"  {kind}: {module} FAILED ({type(e).__name__}: {e})")
        return 1 if failed else 0
    if args.command == "workspace":
        from . import workspace
        try:
            ws = workspace.find()
        except workspace.WorkspaceNotFound as e:
            print(json.dumps({"error": str(e), "frozen": workspace.is_frozen(),
                              "default_home": str(workspace.default_home())}, indent=2))
            return 1
        print(json.dumps(ws.as_dict(), indent=2))
        return 0
    if args.command == "types":
        return _types_cmd(args)
    if args.command == "gateway-host":
        from atjte import gateway_host
        return gateway_host.main(args.dir, args.port or gateway_host.DEFAULT_PORT,
                                 show_key=args.show_key)
    if args.command == "remote-gateway":
        return _remote_gateway(args)
    if args.command == "panel":
        return _panel_cmd(args)
    if args.command == "simulator":
        return _simulator_cmd(args)
    if args.command == "backtester":
        return _backtester_cmd(args)
    if args.command == "backtest":
        return _backtest_cmd(args)
    if args.command == "fixcheck":
        from .fix import check as fix_check
        out = fix_check.run(args.strategy_dir, market_data=args.md,
                            send=args.send, allow_live=args.fix_live,
                            quiet=args.fix_json)
        print(json.dumps(out, indent=2))
        return 0 if out.get("ok") else 1
    if args.command == "mt5-probe":
        from . import mt5_probe
        return mt5_probe.main()
    if args.command == "migrate":
        from . import projects
        try:
            actions = projects.migrate_project(args.project_dir, dry_run=args.dry_run)
        except RuntimeError as e:
            print(f"atjte migrate: {e}", file=sys.stderr)
            return 2
        prefix = "would " if args.dry_run else ""
        for a in actions:
            print(f"- {prefix}{a}")
        return 0
    if args.command == "report":
        from . import reporting
        rep = reporting.Report(args.strategy_dir)
        summary = rep.summary(args.days)
        if args.json:
            print(json.dumps(summary, indent=2, default=str))
        else:
            print(reporting.format_summary(summary))
        return 0 if rep.exists() else 1
    if args.command == "backfill":
        from . import backfill
        try:
            since = backfill.parse_since(args.since)
        except ValueError:
            print(f"atjte backfill: --since must be YYYY-MM-DD, not {args.since!r}", file=sys.stderr)
            return 2
        try:
            summary = backfill.run(
                args.strategy_dir, since_ts=since, venue=not args.no_venue, mt5=not args.no_mt5,
                dry_run=args.dry_run, keep_seed=args.keep_seed, refresh=args.refresh,
                mt5_offset_s=None if args.mt5_offset_h is None else args.mt5_offset_h * 3600.0,
                log=lambda m: print(m, flush=True))
        except Exception as e:
            print(f"atjte backfill: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(summary, indent=2, default=str))
        else:
            print(backfill.format_summary(summary))
        return 1 if summary.get("errors") else 0
    if args.command == "spread-history":
        from . import spread_history as sh
        if args.quote_only:
            try:
                q = sh.quote(exchange_id=args.exchange, symbol=args.symbol,
                             gateway_port=args.gateway_port, timeframe=args.timeframe,
                             since_ts=sh.parse_day(args.since),
                             until_ts=sh.parse_day(args.until), price=args.price,
                             out=args.out, mt5_symbol=args.mt5_symbol, append=args.append,
                             log=lambda m: print(m, flush=True))
            except Exception as e:
                print(f"atjte spread-history: {type(e).__name__}: {e}", file=sys.stderr,
                      flush=True)
                return 2
            print("QUOTE " + json.dumps(q), flush=True)
            return 0
        if args.out is None:
            print("atjte spread-history: --out is required (or --quote-only)",
                  file=sys.stderr)
            return 2
        try:
            meta = sh.run(
                exchange_id=args.exchange, symbol=args.symbol, gateway_port=args.gateway_port,
                account=args.account, network=args.network, fix=args.fix,
                mt5_symbol=args.mt5_symbol, mt5_port=args.mt5_port, mt5_kind=args.mt5_kind,
                timeframe=args.timeframe,
                since_ts=sh.parse_day(args.since), until_ts=sh.parse_day(args.until),
                mt5_offset_s=None if args.mt5_offset_h is None else args.mt5_offset_h * 3600.0,
                out=args.out, label=args.label, price=args.price, max_cost=args.max_cost,
                append=args.append,
                log=lambda m: print(m, flush=True))
        except Exception as e:
            print(f"atjte spread-history: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return 2
        return 0 if meta.get("bars") else 1
    if args.command == "bot":
        from . import runtime
        return runtime.run_strategy(args.strategy_dir, args.type_name, check=args.check)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
