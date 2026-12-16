"""The GATEWAY HOST: ``atjte gateway-host`` — a machine that runs gateways
for bots on other machines (a Databento feed, the ATJ Feed, an MT5
terminal on a Windows VM), with a page of its own to set them up, start and stop them.

Its folder is a workspace that holds gateways only (``gateways/``,
``env/.env``); the gateways are set up, started and stopped by the very
code the Strategy Panel uses (:mod:`atjte.panel.gateway_ctl`). A gateway
that serves other machines listens on this machine's TAILSCALE address
(``"listen_host": "tailscale"``, :mod:`atjte.gateways.remote`); never a
public one.

The page and its API answer on loopback and on the Tailscale address, port
:data:`DEFAULT_PORT`:

- the PAGE and everything that changes a gateway take the ADMIN key
  (``gateway_host_admin_key`` in ``env/.env``, generated at the first start
  and printed once; ``--show-key`` prints it again): a sign-in sets a
  session cookie (HttpOnly, SameSite=Strict), and every change is a POST
  carrying the ``X-ATJ`` header, from this page's own origin;
- ``GET /api/status`` takes the read-only STATUS key
  (``gateway_host_status_key``, as a Bearer token): what each gateway is
  doing, for the Strategy Panels that use them
  (:mod:`atjte.panel.remote_mirror`). No secret is ever in it.

A gateway's CONNECTION STRING (the page's Connect button) carries its
handshake token and the status key: it is what a Strategy Panel pastes to
use that gateway (:func:`atjte.gateways.remote.add`).

The gateways it starts hold no lease on it: closing the page or this
process leaves them running (each client's dead man's switch still cancels
that client's orders when the client goes quiet).
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import time
from pathlib import Path
from typing import Optional

from .. import credentials, workspace
from ..gateways import remote
from ..panel import data, gateway_ctl

DEFAULT_PORT = remote.DEFAULT_STATUS_PORT
#: what the page sets up (other kinds in the folder are listed, started and
#: stopped, and set up by hand)
SETUP_KINDS = ("databento", "atjfeed", "mt5")
ADMIN_KEY = "gateway_host_admin_key"
STATUS_KEY = "gateway_host_status_key"
COOKIE = "atjgh"
SESSION_S = 12 * 3600.0
LOG_LINES = 60
PAGE = Path(__file__).with_name("page.html")


def default_root() -> Path:
    return Path.home() / "atjte-gateway-host"


def keys(ws, *, create: bool = True) -> tuple[str, str, bool]:
    """``(admin, status, made)``: the two keys from the workspace's
    ``env/.env`` (made now when missing)."""
    env = {}
    if Path(ws.env_file).is_file():
        env = credentials.parse_env_text(Path(ws.env_file).read_text(encoding="utf-8"))
    admin, status = env.get(ADMIN_KEY, ""), env.get(STATUS_KEY, "")
    made = False
    if create and (not admin or not status):
        admin = admin or secrets.token_urlsafe(24)
        status = status or secrets.token_urlsafe(24)
        Path(ws.env_file).parent.mkdir(parents=True, exist_ok=True)
        gateway_ctl.set_env(Path(ws.env_file), {ADMIN_KEY: admin, STATUS_KEY: status})
        made = True
    return admin, status, made


def _gateway_env(g: data.Gateway) -> dict:
    try:
        return credentials.parse_env_text((g.dir / gateway_ctl.ENV).read_text(encoding="utf-8"))
    except OSError:
        return {}


def _markets(g: data.Gateway) -> Optional[dict]:
    name = data.MT5_SYMBOLS_NAME if g.kind == "mt5" else data.MARKETS_NAME
    try:
        doc = json.loads((g.dir / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _row(g: data.Gateway) -> dict:
    """A gateway as the page lists it (names and figures; no secret)."""
    return {"kind": g.kind, "name": g.dir.name, "port": g.port,
            "listen_host": str(g.config.get("listen_host") or "127.0.0.1"),
            "address": g.state.get("listen_host") if g.running else None,
            "state": gateway_ctl.state(g), "pid": g.state.get("pid") if g.running else None,
            "clients": g.clients, "age_s": g.state_age_s, "error": g.error,
            "missing": gateway_ctl.missing(g) if not g.running else [],
            "setup": g.kind in SETUP_KINDS}


def status_doc(ws, now: Optional[float] = None) -> dict:
    """``GET /api/status``: every gateway, for the Strategy Panels."""
    out = []
    for g in data.gateways(ws):
        # only what serves the tailnet: nothing else is of use elsewhere, and
        # nothing else (another gateway's balances) is shown
        if g.remote is not None or g.error or \
                str(g.config.get("listen_host") or "127.0.0.1") == "127.0.0.1":
            continue
        out.append({"kind": g.kind, "name": g.dir.name, "port": g.port,
                    "listen_host": str(g.config.get("listen_host") or "127.0.0.1"),
                    "config": {k: v for k, v in g.config.items() if not k.startswith("_")},
                    "heartbeat": g.state if g.running else None,
                    "age_s": g.state_age_s if g.running else None,
                    "accounts": g.accounts_doc, "markets": _markets(g),
                    "log": g.log_tail(LOG_LINES)})
    return {"host": socket.gethostname(), "t": time.time() if now is None else now,
            "gateways": out}


def connection(ws, g: data.Gateway, status_key: str, status_port: int) -> str:
    """The connection string for *g*; refused unless it serves the tailnet."""
    if str(g.config.get("listen_host") or "") != remote.TAILSCALE and \
            not remote.is_tailnet(str(g.config.get("listen_host") or "")):
        raise gateway_ctl.SetupError(f"{g.name} listens on this machine only: set Listen on "
                                     f"to tailscale (and restart it) to serve other machines")
    ip = (g.state.get("listen_host") if g.running else None) or remote.tailscale_ipv4()
    if not ip or not remote.is_tailnet(ip):
        raise gateway_ctl.SetupError("this machine has no Tailscale address: is Tailscale "
                                     "signed in?")
    kind = gateway_ctl.KINDS.get(g.kind)
    token = _gateway_env(g).get(kind.token if kind else "", "")
    if not token:
        raise gateway_ctl.SetupError(f"{g.name} has no handshake token yet: save its settings "
                                     f"once")
    return remote.connection_string(host=ip, port=int(g.port or 0), kind=g.kind,
                                    name=g.dir.name, token=token, status_port=status_port,
                                    status_key=status_key)


def kinds_doc() -> list[dict]:
    out = []
    for kid in SETUP_KINDS:
        k = gateway_ctl.KINDS[kid]
        out.append({"id": k.id, "label": k.label, "port": k.port, "fields": [
            {"key": f.key, "label": f.label, "where": f.where, "kind": f.kind,
             "required": f.required, "options": list(gateway_ctl.options(f)),
             "default": list(f.default) if isinstance(f.default, tuple) else f.default,
             "hint": f.hint} for f in k.fields]})
    return out


class Host:
    def __init__(self, ws, port: int = DEFAULT_PORT) -> None:
        self.ws = ws
        self.port = int(port)
        self.admin, self.status_key, _ = keys(ws)
        self._sessions: dict[str, float] = {}

    # ── access ───────────────────────────────────────────────────────────────
    def _bearer(self, request) -> str:
        h = request.headers.get("Authorization", "")
        return h[7:].strip() if h.lower().startswith("bearer ") else ""

    def is_admin(self, request) -> bool:
        if secrets.compare_digest(self._bearer(request) or "-", self.admin):
            return True
        sid = request.cookies.get(COOKIE, "")
        exp = self._sessions.get(sid)
        return bool(sid and exp and exp > time.time())

    def same_origin(self, request) -> bool:
        """A change comes from this page: the X-ATJ header (a cross-site form
        cannot send one) and an Origin, when sent, of this host."""
        if request.headers.get("X-ATJ") != "1":
            return False
        origin = request.headers.get("Origin")
        return not origin or origin.split("://", 1)[-1] == request.host

    # ── the app ──────────────────────────────────────────────────────────────
    def make_app(self):
        from aiohttp import web

        def admin(fn):
            async def wrapped(request):
                if not self.is_admin(request):
                    return web.json_response({"error": "sign in"}, status=401)
                if request.method == "POST" and not self.same_origin(request):
                    return web.json_response({"error": "refused: not from this page"},
                                             status=403)
                try:
                    return await fn(request)
                except (gateway_ctl.SetupError, OSError, ValueError, LookupError) as e:
                    return web.json_response({"error": str(e)}, status=400)
            return wrapped

        def find(request) -> data.Gateway:
            kind, name = request.match_info["kind"], request.match_info["name"]
            g = next((g for g in data.gateways(self.ws) if g.remote is None
                      and g.kind == kind and g.dir.name == name), None)
            if g is None:
                raise LookupError(f"no {kind} gateway named {name}")
            return g

        async def page(_request):
            return web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html",
                                headers={"Cache-Control": "no-store",
                                         "X-Frame-Options": "DENY",
                                         "Referrer-Policy": "no-referrer"})

        async def login(request):
            if not self.same_origin(request):
                return web.json_response({"error": "refused"}, status=403)
            body = await request.json()
            await asyncio.sleep(0.3)                         # a guess costs time
            if not secrets.compare_digest(str(body.get("key") or "-"), self.admin):
                return web.json_response({"error": "wrong key"}, status=401)
            sid = secrets.token_urlsafe(24)
            self._sessions[sid] = time.time() + SESSION_S
            resp = web.json_response({"ok": True})
            resp.set_cookie(COOKIE, sid, httponly=True, samesite="Strict", max_age=int(SESSION_S),
                            path="/")
            return resp

        async def logout(request):
            self._sessions.pop(request.cookies.get(COOKIE, ""), None)
            resp = web.json_response({"ok": True})
            resp.del_cookie(COOKIE, path="/")
            return resp

        async def status(request):
            if not secrets.compare_digest(self._bearer(request) or "-", self.status_key):
                return web.json_response({"error": "the status key"}, status=401)
            loop = asyncio.get_running_loop()
            return web.json_response(await loop.run_in_executor(None, status_doc, self.ws))

        @admin
        async def overview(_request):
            gws = [g for g in data.gateways(self.ws) if g.remote is None]
            return web.json_response({
                "host": socket.gethostname(), "tailscale": remote.tailscale_ipv4(),
                "port": self.port, "folder": str(self.ws.root),
                "gateways": [_row(g) for g in gws], "kinds": kinds_doc()})

        @admin
        async def detail(request):
            g = find(request)
            settings = gateway_ctl.current(g) if g.kind in gateway_ctl.KINDS else None
            return web.json_response({**_row(g), "settings": settings,
                                      "log": g.log_tail(LOG_LINES),
                                      "users_note": "bots elsewhere, by connection string"})

        @admin
        async def save(request):
            body = await request.json()
            kind = str(body.get("kind") or "")
            if kind not in SETUP_KINDS:
                raise gateway_ctl.SetupError(f"this page sets up {', '.join(SETUP_KINDS)} "
                                             f"gateways")
            values = dict(body.get("values") or {})
            folder, written = gateway_ctl.save(self.ws, kind, str(body.get("name") or ""),
                                               values, create=bool(body.get("create")))
            return web.json_response({"ok": True, "name": folder.name, "written": written})

        @admin
        async def act(request):
            g, what = find(request), request.match_info["what"]
            if what == "start":
                msg = gateway_ctl.start(self.ws, g)
            elif what == "stop":
                msg = gateway_ctl.stop(g)
            elif what == "delete":
                msg = f"deleted: moved to {gateway_ctl.delete(self.ws, g)}"
            else:
                raise LookupError(what)
            return web.json_response({"ok": True, "message": msg})

        @admin
        async def connect(request):
            return web.json_response({"connection": connection(self.ws, find(request),
                                                               self.status_key, self.port)})

        app = web.Application(client_max_size=64 * 1024)
        app.add_routes([
            web.get("/", page),
            web.post("/api/login", login),
            web.post("/api/logout", logout),
            web.get("/api/status", status),
            web.get("/api/overview", overview),
            web.post("/api/gateways", save),
            web.get("/api/gateways/{kind}/{name}", detail),
            web.post("/api/gateways/{kind}/{name}/connect", connect),
            web.post("/api/gateways/{kind}/{name}/{what}", act),
        ])
        return app

    # ── serving ──────────────────────────────────────────────────────────────
    def addresses(self) -> list[str]:
        out = ["127.0.0.1"]
        ip = remote.tailscale_ipv4()
        if ip:
            out.append(ip)
        return out

    async def _serve(self) -> None:
        from aiohttp import web
        runner = web.AppRunner(self.make_app(), access_log=None)
        await runner.setup()
        for addr in self.addresses():
            await web.TCPSite(runner, addr, self.port).start()
            print(f"gateway host: http://{addr}:{self.port}/", flush=True)
        while True:
            await asyncio.sleep(3600)

    def serve(self) -> None:
        try:
            asyncio.run(self._serve())
        except KeyboardInterrupt:
            pass


def main(root: Optional[Path] = None, port: int = DEFAULT_PORT, show_key: bool = False) -> int:
    # its gateways hold no lease on a panel: they outlive this process
    for k in ("ATJ_PANEL_HEARTBEAT", "ATJ_PANEL_LEASE_S"):
        os.environ.pop(k, None)
    ws = workspace.ensure(Path(root) if root else default_root())
    workspace.set_current(ws)
    os.environ["ATJTE_HOME"] = str(ws.root)
    Path(ws.gateways_dir).mkdir(parents=True, exist_ok=True)
    admin, _status, made = keys(ws)
    if made or show_key:
        print(f"gateway host: the admin key (sign in to the page with it; it is "
              f"{ADMIN_KEY} in {ws.env_file}):\n\n    {admin}\n", flush=True)
        if show_key:
            return 0
    if not remote.tailscale_ipv4():
        print("gateway host: no Tailscale address on this machine — serving loopback only, "
              "and no gateway can serve another machine until Tailscale is signed in",
              flush=True)
    print(f"gateway host: {ws.root}", flush=True)
    Host(ws, port).serve()
    return 0
