"""The Strategy Panel in the browser (``atjte panel --web``): the Textual app
itself, served by ``textual-serve`` — one app process per browser tab, its
screen streamed over a websocket and drawn in the page.

It listens on LOOPBACK only, and the websocket carries the whole screen
(balances, positions, PnL) with no login of its own, so who may reach it is
decided per port:

- **The local port** (``--port``, 8069): a loopback ``Host`` (127.0.0.1 /
  localhost / [::1], any port — an SSH tunnel's from any local port works:
  ``ssh -L 9000:127.0.0.1:8069 host`` → http://127.0.0.1:9000) and no
  ``Origin`` or that same address. A DNS-rebinding name, or another site open
  in the same browser reaching for 127.0.0.1, is refused. The page's own URLs
  are built from the address the browser used.

- **The Tailscale port** (``--tailscale-port``, the local port + 1), only
  with ``--tailscale`` / ``--tailscale-name``: the port that
  ``tailscale serve --bg <port>`` publishes at
  ``https://<machine>.<tailnet>.ts.net`` to the devices of the tailnet, with
  Tailscale's certificate. Only that address is answered there: an ``Origin``
  other than it is refused, the page connects back over ``wss://`` to it, and
  with ``--allow-user`` only those Tailscale logins get in — Tailscale's proxy
  names the user in ``Tailscale-User-Login`` (and drops the header a browser
  sent itself); a request without it (a tagged device, anything that did not
  come through ``tailscale serve``) is refused. A port of its own because
  Tailscale's proxy connects from 127.0.0.1 like a tunnel: on one port a
  tailnet visitor could pass for a local one by the Host it sends. Never
  ``tailscale funnel``: that publishes to the internet.

The page also draws the highlighted strategy's CHART over the Overview's
right half (``web_static/panel_chart.js``, TradingView Lightweight Charts
vendored in ``web_static/lightweight-charts/``, Apache-2.0). Its data is
``/api/chart?key=&tf=&days=`` (the same origin rules), built from files by
:func:`atjte.panel.bars.payload`; when the strategy's candle cache is stale
the server runs ``python -m atjte.panel.bars`` — the fetch through the
strategy's own gateway, read-only — in a process of its own, one per cache
at a time, a failed one not retried for :data:`FETCH_RETRY_S`.
On top of all this, switched on at deployment: a Google sign-in, an
authenticator-app code and an IP allowlist (:mod:`atjte.panel.auth`).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

try:
    import aiohttp_jinja2
    from aiohttp import web
    from textual_serve.app_service import AppService
    from textual_serve.server import Server
    from textual_serve.server import to_int as _to_int
    from yarl import URL
except ImportError as e:                                     # pragma: no cover
    raise ImportError("the Strategy Panel's browser version needs textual-serve: "
                      "pip install atjte[panel]") from e

from .. import workspace as _workspace
from . import apps, auth, bars, brand, data, prefs, workspaces
from .app import APP_NAME, URL_ENV

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "web_templates"
#: the panel's own page assets: the chart script and Lightweight Charts
PANEL_STATIC = HERE / "web_static"
#: a failed candle fetch is not started again before this (seconds)
FETCH_RETRY_S = 60.0
HOST = "127.0.0.1"
DEFAULT_PORT = 8069
#: the host names a request on the LOCAL port may carry (any port)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
#: the header Tailscale's proxy names the tailnet user in
TS_USER_HEADER = "Tailscale-User-Login"
REFUSED = "the Strategy Panel answers only its own address"


class TailscaleError(RuntimeError):
    """The machine's tailnet name could not be read."""


def tailscale_name() -> str:
    """This machine's MagicDNS name (``host.tailnet.ts.net``) from
    ``tailscale status --json``."""
    exe = shutil.which("tailscale")
    if exe is None:
        raise TailscaleError("the tailscale command is not installed here "
                             "(or give the name with --tailscale-name)")
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True,
                             text=True, timeout=10, check=True).stdout
        name = (json.loads(out).get("Self") or {}).get("DNSName") or ""
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise TailscaleError(f"tailscale status failed: {e}") from e
    name = name.rstrip(".")
    if not name:
        raise TailscaleError("tailscale reports no name for this machine: is it logged in "
                             "and is MagicDNS on?")
    return name


class PanelServer(Server):
    """textual-serve's server, held to its own origins (see the module)."""

    def __init__(self, *args, ws, ts_name: Optional[str] = None,
                 ts_port: Optional[int] = None, allow_users: Iterable[str] = (),
                 auth_cfg: Optional[auth.Config] = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.ws = ws
        #: the sign-in / 2FA / IP allowlist (none: the panel as before)
        self.auth_cfg = auth_cfg if auth_cfg is not None and auth_cfg.any else None
        self.gate: Optional[auth.Gate] = None
        self.ts_name = (ts_name or "").strip().rstrip(".").lower() or None
        self.ts_port = ts_port if self.ts_name else None
        self.allow_users = frozenset(u.strip().lower() for u in allow_users if u.strip())
        #: the candle fetches: cache file -> {"task", "error", "t"}
        self._fetches: dict[str, dict] = {}
        self._fetch_lock = threading.Lock()
        #: the web panel's snapshots (atjte.panel.webapp), made at first use
        self._webapp = None
        self._websys = None
        #: the web panel's start / stop token: in its page, asked of every
        #: POST /api/action (another site's page can neither read the page
        #: nor send the header). New at every start of the server.
        self._action_token = secrets.token_urlsafe(32)

    # ── who may in ───────────────────────────────────────────────────────────
    @staticmethod
    def _local_port(request: web.Request) -> Optional[int]:
        transport = request.transport
        sock = transport.get_extra_info("sockname") if transport is not None else None
        return sock[1] if isinstance(sock, tuple) and len(sock) >= 2 else None

    def _via_tailscale(self, request: web.Request) -> bool:
        return self.ts_port is not None and self._local_port(request) == self.ts_port

    def _ts_origin(self) -> str:
        return f"https://{self.ts_name}"

    def _base_url(self, request: web.Request) -> str:
        """The address the browser used: the tailnet's, else the local one."""
        return self._ts_origin() if self._via_tailscale(request) else f"http://{request.host}"

    def _own(self, request: web.Request) -> bool:
        if self._via_tailscale(request):
            return self._tailnet_ok(request)
        if self._local_port(request) != self.port:
            return False
        try:
            name = URL(f"http://{request.host}").host
        except ValueError:
            return False
        if name not in LOOPBACK:
            return False
        origin = request.headers.get("Origin")
        return origin is None or origin == f"http://{request.host}"

    def _tailnet_ok(self, request: web.Request) -> bool:
        """The Tailscale port: the tailnet address only, and an allowed user.
        The Host is NOT trusted to say which (the proxy is local); the Origin
        must be the tailnet address, and the page's URLs are built from it."""
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() != self._ts_origin():
            return False
        if self.allow_users:
            user = (request.headers.get(TS_USER_HEADER) or "").strip().lower()
            if user not in self.allow_users:
                return False
        return True

    # ── the routes ───────────────────────────────────────────────────────────
    @aiohttp_jinja2.template("app_index.html")
    async def handle_index(self, request: web.Request):
        return await self._index_context(request, "panel")

    @aiohttp_jinja2.template("app_index.html")
    async def handle_backtester_index(self, request: web.Request):
        """The Backtester's page (:mod:`atjte.panel.apps`): the same page,
        its own title and websocket."""
        return await self._index_context(request, "backtester")

    @aiohttp_jinja2.template("app_index.html")
    async def handle_simulator_index(self, request: web.Request):
        """The Simulator's page: the same page, its own title and websocket."""
        return await self._index_context(request, "simulator")

    async def _index_context(self, request: web.Request, key: str) -> dict:
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        # textual-serve's page context, with ONE font size: the Settings
        # screen's, read at every load (its ?fontsize= query is ignored)
        context = await Server.handle_index.__wrapped__(self, request)
        context["font_size"] = prefs.font_size(workspaces.current() or self.ws)
        context["favicon"] = brand.FAVICON_DATA_URI          # the ATJ mark, inline
        # the chart script's version in its URL: a reload after an update
        # never runs a cached copy (its mtime changes with every edit)
        try:
            context["chart_v"] = int(max((PANEL_STATIC / f).stat().st_mtime
                                         for f in ("panel_chart.js", "panel_chart.css", "panel_feed.js",
                                                   "panel_book.js")))
        except OSError:
            context["chart_v"] = 0
        if self._via_tailscale(request):
            ws_url, http = f"wss://{self.ts_name}", self._ts_origin()
        else:
            ws_url, http = f"ws://{request.host}", f"http://{request.host}"
        context["app_websocket_url"] = f"{ws_url}/ws" + ("" if key == "panel" else f"/{key}")
        context["config"]["static"]["url"] = f"{http}/static/"
        context["application"]["name"] = apps.APPS[key][0]
        return context

    async def handle_websocket(self, request: web.Request):
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        return await super().handle_websocket(request)

    async def handle_backtester_websocket(self, request: web.Request):
        return await self._app_session(request, "backtester")

    async def handle_simulator_websocket(self, request: web.Request):
        return await self._app_session(request, "simulator")

    async def _app_session(self, request: web.Request, key: str):
        """textual-serve's websocket session (its ``handle_websocket``),
        running app *key*'s module (:mod:`atjte.panel.apps`) instead of the
        server's command."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        command = f'"{sys.executable}" -m {apps.APPS[key][2]}'
        websocket = web.WebSocketResponse(heartbeat=15)
        width = _to_int(request.query.get("width", "80"), 80)
        height = _to_int(request.query.get("height", "24"), 24)
        app_service = None
        try:
            await websocket.prepare(request)
            app_service = AppService(command, write_bytes=websocket.send_bytes,
                                     write_str=websocket.send_str, close=websocket.close,
                                     download_manager=self.download_manager, debug=self.debug)
            await app_service.start(width, height)
            try:
                await self._process_messages(websocket, app_service)
            finally:
                await app_service.stop()
        except asyncio.CancelledError:
            await websocket.close()
        except Exception as error:                          # noqa: BLE001 (as textual-serve)
            self.console.print(f"{key} session: {error!r}")
        finally:
            if app_service is not None:
                await app_service.stop()
        return websocket

    # ── the web panel (read-only, so far) ────────────────────────────────────
    @aiohttp_jinja2.template("web.html")
    async def handle_web_index(self, request: web.Request):
        """The panel as a web page (:mod:`atjte.panel.webapp`): on a phone and
        on a desktop; figures only, no controls yet. ``/m`` is the same page."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        try:
            v = int(max((PANEL_STATIC / f).stat().st_mtime
                        for f in ("panel_web.js", "panel_web.css", "atj.css", "panel_chart.js",
                                  "panel_chart.css", "panel_feed.js", "panel_book.js")))
        except OSError:
            v = 0
        return {"favicon": brand.FAVICON_DATA_URI, "v": v, "title": APP_NAME,
                "token": self._action_token,
                # the Settings tab's font size, the Textual page's too (prefs)
                "font_size": prefs.font_size(workspaces.current() or self.ws)}

    def _web_workspace(self, request: web.Request):
        """The page's workspace: the one it names, else the Settings tab's."""
        raw = request.query.get("ws", "")
        return self._workspace_named(raw) if raw else (workspaces.current() or self.ws)

    async def handle_overview(self, request: web.Request):
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import webapp
        ws = self._web_workspace(request)
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        if self._webapp is None:
            self._webapp = webapp.Snapshots()
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, self._webapp.snapshot, ws)
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_strategy(self, request: web.Request):
        """One strategy's page: its state, its settings (secrets masked), its log."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import webapp
        ws = self._web_workspace(request)
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, webapp.strategy_detail, ws, key)
        if doc is None:
            return web.json_response({"error": "no such strategy"}, status=404)
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_gateways(self, request: web.Request):
        """The Gateways page: the gateways, IB Gateway, and the chosen one's page
        (``?id=``): read-only, a secret never shown."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import webapp
        ws = self._web_workspace(request)
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        gid = request.query.get("id", "")
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, webapp.gateways_page, ws, gid)
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def _web_read(self, request: web.Request, fn, *args):
        """A read of the web panel's: the page's own address only, its
        workspace, *fn* off the loop, None = 404."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        ws = self._web_workspace(request)
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, fn, ws, *args)
        if doc is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_web_form(self, request: web.Request):
        """A strategy's settings form (:func:`webactions.strategy_form`)."""
        from . import webactions
        return await self._web_read(request, webactions.strategy_form,
                                    request.query.get("key", ""))

    async def handle_web_docs(self, request: web.Request):
        from . import webapp
        return await self._web_read(request, lambda ws, k: (
            None if (md := webapp.strategy_docs(ws, k)) is None else {"markdown": md}),
            request.query.get("key", ""))

    async def handle_web_gwform(self, request: web.Request):
        """A gateway's settings form, or a new one's (``?kind=``)."""
        from . import webactions
        q = request.query
        return await self._web_read(request, webactions.gateway_form, q.get("id", ""),
                                    q.get("kind", ""), q.get("exchange", ""))

    async def handle_web_system(self, request: web.Request):
        from . import webapp
        if self._websys is None:
            self._websys = webapp.System()
        return await self._web_read(request, self._websys.snapshot)

    async def handle_web_settings(self, request: web.Request):
        from . import webapp
        return await self._web_read(request, lambda ws: {**webapp.settings_page(ws),
                                                         "about": webapp.about()})

    async def handle_web_account(self, request: web.Request):
        """An account as its gateway publishes it, with its daily NAV
        (:func:`webapp.account_page`): Main's right pane."""
        from . import webapp
        return await self._web_read(request, webapp.account_page, request.query.get("key", ""))

    async def handle_web_strategies(self, request: web.Request):
        from . import webapp
        q = request.query
        return await self._web_read(request, webapp.strategies_page, q.get("path", ""),
                                    q.get("template", ""), q.get("name", ""))

    def _who(self, request: web.Request) -> str:
        """Who asked, for the audit: the Tailscale login, the signed-in Google
        address, else this machine (a loopback page or an SSH tunnel)."""
        user = (request.headers.get(TS_USER_HEADER) or "").strip()
        if user:
            return user
        if self.gate is not None:
            try:
                sess = self.gate.session(request)
                if sess and sess.get("email"):
                    return str(sess["email"])
            except Exception:                                # noqa: BLE001
                pass
        return "this machine"

    async def handle_action(self, request: web.Request):
        """Every change the web panel makes (:mod:`atjte.panel.webactions`):
        start / stop, settings, strategies, gateways, the Settings tab. A POST
        from the web panel's own page only: its address (Origin, never absent
        here), the page's token in X-ATJ-Token, a JSON body. Every one is
        written to the audit, refused ones too, with the NAMES of what it
        changed, never a value."""
        from . import webactions, webapp
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        origin = (request.headers.get("Origin") or "").lower()
        if origin != self._base_url(request).lower():
            raise web.HTTPForbidden(text="a change comes from the panel's own page only")
        if not hmac.compare_digest(request.headers.get("X-ATJ-Token", ""), self._action_token):
            raise web.HTTPForbidden(text="the page is out of date: reload it")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON only")
        if (request.content_length or 0) > 512 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=512 * 1024,
                                                actual_size=request.content_length)
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "not JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "not an object"}, status=400)
        ws = self._workspace_named(str(body.get("ws") or "")) if body.get("ws") \
            else (workspaces.current() or self.ws)
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        who = self._who(request)
        loop = asyncio.get_running_loop()
        try:
            msg = await loop.run_in_executor(None, webactions.run, ws, body)
            ok, status = True, 200
        except webapp.ActionError as e:
            msg, ok, status = str(e), False, 409
        except Exception as e:                               # noqa: BLE001
            msg, ok, status = f"{type(e).__name__}: {e}"[:400], False, 500
        entry = {"who": who, **webactions.audit_entry(body), "ok": ok, "message": msg[:600]}
        await loop.run_in_executor(None, webapp.audit, ws, entry)
        what = " ".join(str(entry.get(k)) for k in ("action", "what", "id") if entry.get(k))
        mode = f" ({entry['mode']})" if entry.get("mode") else ""
        try:                                     # a console that cannot print "▸" (cp1252)
            self.console.print(f"web panel: {who}: {what}{mode}: "
                               f"{'ok' if ok else 'refused'}: {msg}")
        except (UnicodeError, OSError):
            pass                                 # the audit has it; the answer stands
        return web.json_response({"ok": ok, "message": msg} if ok else {"error": msg},
                                 status=status, headers={"Cache-Control": "no-store"})

    # ── the chart ────────────────────────────────────────────────────────────
    async def handle_chart(self, request: web.Request):
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        key = request.query.get("key", "")
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        tf = request.query.get("tf", bars.DEFAULT_TIMEFRAME)
        try:
            days = int(request.query.get("days", bars.DEFAULT_DAYS))
        except ValueError:
            days = -1
        if tf not in bars.TIMEFRAMES or days not in bars.DAYS:
            return web.json_response({"error": "unknown timeframe or window"}, status=400)
        loop = asyncio.get_running_loop()
        # only a strategy of this workspace: the key is never a path
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return web.json_response({"error": "no such strategy"}, status=404)
        state = await loop.run_in_executor(None, self._fetch_if_stale, ws, s, tf, days)
        doc = await loop.run_in_executor(None, bars.payload, ws, s, tf, days)
        doc["fetch"] = state
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_feed(self, request: web.Request):
        """The Overview's fair value charts (a strategy priced off the ATJ
        Feed): its market against the feed, from the feed gateway."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import feed
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        try:
            window = int(request.query.get("window", "300"))
        except ValueError:
            window = -1
        if window not in feed.WINDOWS:
            return web.json_response({"error": "unknown window"}, status=400)
        try:
            tf = int(request.query.get("tf", "0"))
        except ValueError:
            tf = -1
        if tf not in feed.TIMEFRAMES:
            return web.json_response({"error": "unknown timeframe"}, status=400)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return web.json_response({"error": "no such strategy"}, status=404)
        doc = await loop.run_in_executor(None, feed.reader().history, ws, s, window, tf)
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_book(self, request: web.Request):
        """The Overview's order book (``what=book``) or time & sales
        (``what=trades``): the venue's, for the strategy's market, through
        its gateway (read-only), with the bot's own orders / fills."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import book
        what = request.query.get("what", "book")
        if what not in ("book", "trades"):
            return web.json_response({"error": "unknown view"}, status=400)
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return web.json_response({"error": "not a workspace of this panel"}, status=404)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return web.json_response({"error": "no such strategy"}, status=404)
        try:
            r = book.reader()
            doc = await loop.run_in_executor(None, r.book if what == "book" else r.trades, s)
        except Exception as e:                               # noqa: BLE001
            doc = {"bids": [], "asks": [], "ours": [], "error": f"{type(e).__name__}: {e}"[:200]}
        doc["panel"] = bars.panel_options(s)            # the type's own book options
        return web.json_response(doc, headers={"Cache-Control": "no-store"})

    def _workspace_named(self, raw: str):
        """The workspace the page names, only if it is on the list (or the
        one the server started in): never an arbitrary folder."""
        if not raw:
            return self.ws
        roots = {self.ws.root, *workspaces.known()}
        root = Path(raw)
        if root not in roots or not workspaces.is_workspace(root):
            return None
        return self.ws if root == self.ws.root else _workspace.from_root(root, source="panel")

    def _fetch_if_stale(self, ws, s, tf: str, days: int) -> dict:
        """Start the candle fetch when the cache needs one (not while one
        runs, nor soon after one failed); the fetch's state for the page."""
        with self._fetch_lock:          # two tabs asking at once start ONE fetch
            return self._fetch_locked(ws, s, tf, days)

    def _fetch_locked(self, ws, s, tf: str, days: int) -> dict:
        k = str(bars.cache_file(ws, s, tf))
        st = self._fetches.setdefault(k, {"task": None, "error": None, "t": 0.0})
        task = st["task"]
        running = task is not None and not task.done()
        if not running:
            recent_error = st["error"] and time.time() - st["t"] < FETCH_RETRY_S
            if not recent_error and bars.needs_fetch(ws, s, tf, days):
                st["task"] = asyncio.run_coroutine_threadsafe(
                    self._run_fetch(st, ws.root, s.dir, tf, days), self._loop)
                running = True
        return {"running": running, "error": None if running else st["error"]}

    async def _run_fetch(self, st: dict, ws_root: Path, strategy_dir: Path, tf: str,
                         days: int) -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "atjte.panel.bars", str(strategy_dir), "--timeframe", tf,
            "--days", str(days), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=dict(os.environ, PYTHONUTF8="1", ATJTE_HOME=str(ws_root)))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), bars.FETCH_TIMEOUT_S)
            text = out.decode("utf-8", "replace").strip()
            rc = proc.returncode
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            text, rc = f"no answer in {bars.FETCH_TIMEOUT_S} s", 1
        lines = [ln for ln in text.splitlines() if ln.strip()]
        st["error"] = None if rc == 0 else (lines[-1][:240] if lines else f"exit {rc}")
        st["t"] = time.time()

    async def handle_ibgw_vnc(self, request: web.Request):
        """IB Gateway's screen: this websocket relays the VNC server on this
        machine's loopback (:data:`atjte.panel.ibgw.VNC_PORT`) to the page's
        viewer, byte for byte. Who opened it is written to the panel's log."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import ibgw
        if not ibgw.installed():
            raise web.HTTPNotFound(text="IB Gateway is not installed on this server")
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", ibgw.VNC_PORT)
        except OSError:
            raise web.HTTPServiceUnavailable(text="IB Gateway's screen is not up: start it")
        sock = web.WebSocketResponse(protocols=("binary",), max_msg_size=0, heartbeat=30)
        await sock.prepare(request)
        who = (request.headers.get(TS_USER_HEADER) or "").strip() or "this machine"
        self.console.print(f"IB Gateway screen opened by {who}")

        async def up() -> None:
            async for msg in sock:
                if msg.type == web.WSMsgType.BINARY:
                    writer.write(msg.data)
                elif msg.type == web.WSMsgType.TEXT:
                    writer.write(msg.data.encode("latin-1", "replace"))
                else:
                    break
                await writer.drain()

        async def down() -> None:
            while True:
                chunk = await reader.read(1 << 16)
                if not chunk:
                    break
                await sock.send_bytes(chunk)

        tasks = [asyncio.ensure_future(up()), asyncio.ensure_future(down())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            writer.close()
            await sock.close()
            self.console.print(f"IB Gateway screen closed ({who})")
        return sock

    async def handle_ibgw_novnc(self, request: web.Request):
        """The noVNC viewer's files, from the novnc package (never a path
        outside its folder)."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import ibgw
        base = ibgw.NOVNC_DIR.resolve()
        try:
            f = (base / request.match_info["path"]).resolve()
            f.relative_to(base)
        except (ValueError, OSError):
            raise web.HTTPNotFound()
        if not f.is_file():
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "max-age=3600"}
        if f.suffix == ".js":
            headers["Content-Type"] = "text/javascript"
        return web.FileResponse(f, headers=headers)

    async def handle_download(self, request: web.Request):
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        return await super().handle_download(request)

    # ── serving: one loopback socket per port ────────────────────────────────
    def _sockets(self) -> list[socket.socket]:
        socks = []
        for port in (self.port, self.ts_port):
            if port is None:
                continue
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):       # Windows: no port sharing
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                # POSIX: a restart binds again at once, though closed browser
                # connections still sit in TIME-WAIT (2026-12-13, the London
                # droplet: the panel could not restart while a tunnelled tab
                # kept reconnecting). It never lets two servers share the port.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((HOST, port))
            socks.append(s)
        return socks

    async def _make_app(self) -> web.Application:
        app = await super()._make_app()
        app.router.add_get("/api/chart", self.handle_chart)
        app.router.add_get("/api/feed", self.handle_feed)
        app.router.add_get("/api/book", self.handle_book)
        # the web panel: read-only figures (atjte.panel.webapp); /m on a phone
        app.router.add_get("/web", self.handle_web_index)
        app.router.add_get("/m", self.handle_web_index)
        app.router.add_get("/api/overview", self.handle_overview)
        app.router.add_get("/api/strategy", self.handle_strategy)
        app.router.add_get("/api/gateways", self.handle_gateways)
        app.router.add_post("/api/action", self.handle_action)
        app.router.add_get("/api/form", self.handle_web_form)
        app.router.add_get("/api/docs", self.handle_web_docs)
        app.router.add_get("/api/gwform", self.handle_web_gwform)
        app.router.add_get("/api/system", self.handle_web_system)
        app.router.add_get("/api/settings", self.handle_web_settings)
        app.router.add_get("/api/strategies", self.handle_web_strategies)
        app.router.add_get("/api/account", self.handle_web_account)
        # IB Gateway's screen on the Gateways page (atjte.panel.ibgw): the
        # VNC stream over this server's websocket, the viewer from the novnc
        # package; both behind the same sign-in as everything else
        app.router.add_get("/ibgw/vnc", self.handle_ibgw_vnc)
        app.router.add_get("/ibgw-novnc/{path:.*}", self.handle_ibgw_novnc)
        if apps.enabled("simulator"):             # off for now: atjte.panel.apps
            app.router.add_get(apps.APPS["simulator"][1], self.handle_simulator_index)
            app.router.add_get("/ws/simulator", self.handle_simulator_websocket)
        if apps.enabled("backtester"):            # off for now: atjte.panel.apps
            app.router.add_get(apps.APPS["backtester"][1], self.handle_backtester_index)
            app.router.add_get("/ws/backtester", self.handle_backtester_websocket)
        app.router.add_static("/panel-static", PANEL_STATIC)
        if self.auth_cfg is not None:
            self.gate = auth.Gate(self.auth_cfg, auth.Store(self.ws.root),
                                  base_url=self._base_url, via_proxy=self._via_tailscale,
                                  own=self._own, log=self.console.print)
            app.middlewares.insert(0, self.gate.middleware)      # before any route
            self.gate.routes(app)
        return app

    async def on_startup(self, app: web.Application) -> None:
        self._loop = asyncio.get_running_loop()
        self.console.print(f"{APP_NAME} on http://{HOST}:{self.port}  (this machine, "
                           "or an SSH tunnel to it)")
        self.console.print(f"workspace: {self.ws.root}")
        if self.ts_port is not None:
            self.console.print(f"Tailscale: https://{self.ts_name}  <- run once on this machine: "
                               f"tailscale serve --bg {self.ts_port}")
            if self.allow_users:
                self.console.print("  only for: " + ", ".join(sorted(self.allow_users)))
            else:
                self.console.print("  [yellow]open to EVERY device on the tailnet: "
                                   "--allow-user LOGIN limits it[/yellow]")
        cfg = self.auth_cfg
        if cfg is not None and cfg.google:
            self.console.print("sign-in: Google, for " + ", ".join(sorted(cfg.emails))
                               + (" + authenticator code" if cfg.totp else "")
                               + f"; a session lasts {cfg.session_h:g} h")
            for base in ([self._ts_origin()] if self.ts_port is not None else []) + \
                    [f"http://{HOST}:{self.port}"]:
                self.console.print(f"  redirect URI (the Google client's): {base}/auth/callback")
        if cfg is not None and cfg.pin:
            self.console.print(f"sign-in: PIN ({auth.PIN_ENV}) first; a session lasts "
                               f"{cfg.session_h:g} h; {auth.MAX_FAILURES} wrong PINs in a row "
                               f"lock it until {auth.PIN_UNLOCK_ENV} changes (and a restart)")
        if cfg is not None and cfg.networks:
            self.console.print("only from: " + ", ".join(str(n) for n in cfg.networks)
                               + " (and this machine)")
        self.console.print("Ctrl+C stops it")

    def serve(self, debug: bool = False) -> None:
        """textual-serve's ``serve``, on our sockets (it takes one host and
        port; the Tailscale port is a second socket of the same app)."""
        self.debug = debug
        self.initialize_logging()
        socks = self._sockets()
        try:
            loop = asyncio.get_event_loop()
        except Exception:                                    # noqa: BLE001
            loop = asyncio.new_event_loop()
        try:
            loop.add_signal_handler(signal.SIGINT, self.request_exit)
            loop.add_signal_handler(signal.SIGTERM, self.request_exit)
        except NotImplementedError:
            pass                                             # Windows: Ctrl+C raises
        web.run_app(self._make_app(), sock=socks, handle_signals=False, loop=loop,
                    print=lambda *args: None)


def make_server(ws, port: int = DEFAULT_PORT, *, ts_name: Optional[str] = None,
                ts_port: Optional[int] = None,
                allow_users: Iterable[str] = (),
                auth_cfg: Optional[auth.Config] = None) -> PanelServer:
    # each tab's app process inherits this environment: the same workspace
    # whatever its working folder, colour on (NO_COLOR would draw it grey),
    # and the relative URL a session reloads its page at
    os.environ.pop("NO_COLOR", None)
    os.environ.setdefault("PYTHONUTF8", "1")
    # NOT pinned to one workspace: a session opens the current one of the
    # Settings tab's list (a switch there reloads the page into the new one)
    os.environ.pop("ATJTE_HOME", None)
    workspaces.remember(ws)
    os.environ[URL_ENV] = "/"
    command = f'"{sys.executable}" -m atjte.panel.app'
    return PanelServer(command, host=HOST, port=port, title=APP_NAME,
                       templates_path=TEMPLATES, ws=ws, ts_name=ts_name,
                       ts_port=(ts_port or port + 1) if ts_name else None,
                       allow_users=allow_users, auth_cfg=auth_cfg)
