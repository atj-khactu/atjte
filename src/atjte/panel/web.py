"""The Strategy Panel's server (``atjte panel``): the web panel's page at
``/`` (``/web`` and ``/m`` are the same page), what it reads
(``/api/...``, :mod:`atjte.panel.webapp`) and what it changes
(``POST /api/action``, :mod:`atjte.panel.webactions`).

It listens on LOOPBACK only, and the page shows everything (balances,
positions, PnL) with no login of its own, so who may reach it is decided
per port:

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
    import jinja2
    from aiohttp import web
    from aiohttp.web_runner import GracefulExit
    from yarl import URL
except ImportError as e:                                     # pragma: no cover
    raise ImportError("the Strategy Panel needs aiohttp and aiohttp-jinja2: "
                      "pip install atjte[panel]") from e

from .. import workspace as _workspace
from . import auth, bars, brand, data, prefs, workspaces
from .brand import APP_NAME


def _finite(o):
    """*o* with every NaN / infinite float made None: JSON has no such
    numbers, and the browser's JSON.parse refuses the whole reply over one
    (Python's json writes them as NaN / Infinity)."""
    if isinstance(o, float):
        return o if o == o and o not in (float("inf"), float("-inf")) else None
    if isinstance(o, dict):
        return {k: _finite(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite(v) for v in o]
    return o


def json_dumps(o) -> str:
    """The panel's JSON replies: strict JSON (a non-finite number is null)."""
    try:
        return json.dumps(o, allow_nan=False)
    except ValueError:                       # a NaN / Infinity somewhere: rare
        return json.dumps(_finite(o), allow_nan=False)


def _json_response(data, **kw):
    return web.json_response(data, dumps=json_dumps, **kw)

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


def say(text: str) -> None:
    """A line on the server's console (a console that cannot print a
    character, cp1252, never stops the server)."""
    try:
        print(text, flush=True)
    except (UnicodeError, OSError):
        pass


class PanelServer:
    """The panel's aiohttp server, held to its own origins (see the module)."""

    def __init__(self, *, ws, host: str = HOST, port: int = DEFAULT_PORT,
                 ts_name: Optional[str] = None, ts_port: Optional[int] = None,
                 allow_users: Iterable[str] = (),
                 auth_cfg: Optional[auth.Config] = None) -> None:
        self.ws = ws
        self.host = host
        self.port = port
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
        #: the page's token: in the page, asked of every POST /api/action
        #: (another site's page can neither read the page nor send the
        #: header). New at every start of the server.
        self._action_token = secrets.token_urlsafe(32)
        self._loop: Optional[asyncio.AbstractEventLoop] = None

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

    # ── the page ─────────────────────────────────────────────────────────────
    @aiohttp_jinja2.template("web.html")
    async def handle_web_index(self, request: web.Request):
        """The panel's page (:mod:`atjte.panel.webapp`), on a desktop and on a
        phone: ``/``, and ``/web`` and ``/m`` for the links made before."""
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
                # the top bar's padlock: only when a PIN guards the page
                "lock": self.gate is not None and bool(self.auth_cfg.pin),
                # the Settings tab's font size (prefs)
                "font_size": prefs.font_size(workspaces.current() or self.ws)}

    @aiohttp_jinja2.template("mobile.html")
    async def handle_mobile(self, request: web.Request):
        """The read-only phone page (/mobile): Main's strategies and accounts
        from /api/overview. No action token on it: it can change nothing."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        try:
            v = int(max((PANEL_STATIC / f).stat().st_mtime
                        for f in ("panel_mobile.js", "panel_mobile.css", "atj.css")))
        except OSError:
            v = 0
        return {"favicon": brand.FAVICON_DATA_URI, "v": v, "title": APP_NAME,
                "lock": self.gate is not None and bool(self.auth_cfg.pin),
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
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        if self._webapp is None:
            self._webapp = webapp.Snapshots()
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, self._webapp.snapshot, ws)
        return _json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_strategy(self, request: web.Request):
        """One strategy's page: its state, its settings (secrets masked), its log."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import webapp
        ws = self._web_workspace(request)
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, webapp.strategy_detail, ws, key)
        if doc is None:
            return _json_response({"error": "no such strategy"}, status=404)
        return _json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_gateways(self, request: web.Request):
        """The Gateways page: the gateways, IB Gateway, and the chosen one's page
        (``?id=``): read-only, a secret never shown."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import webapp
        ws = self._web_workspace(request)
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        gid = request.query.get("id", "")
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, webapp.gateways_page, ws, gid)
        return _json_response(doc, headers={"Cache-Control": "no-store"})

    async def _web_read(self, request: web.Request, fn, *args):
        """A read of the web panel's: the page's own address only, its
        workspace, *fn* off the loop, None = 404."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        ws = self._web_workspace(request)
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        loop = asyncio.get_running_loop()
        doc = await loop.run_in_executor(None, fn, ws, *args)
        if doc is None:
            return _json_response({"error": "not found"}, status=404)
        return _json_response(doc, headers={"Cache-Control": "no-store"})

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
            return _json_response({"error": "not JSON"}, status=400)
        if not isinstance(body, dict):
            return _json_response({"error": "not an object"}, status=400)
        ws = self._workspace_named(str(body.get("ws") or "")) if body.get("ws") \
            else (workspaces.current() or self.ws)
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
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
        say(f"web panel: {who}: {what}{mode}: {'ok' if ok else 'refused'}: {msg}")
        return _json_response({"ok": ok, "message": msg} if ok else {"error": msg},
                                 status=status, headers={"Cache-Control": "no-store"})

    # ── the chart ────────────────────────────────────────────────────────────
    async def handle_chart(self, request: web.Request):
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        key = request.query.get("key", "")
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        tf = request.query.get("tf", bars.DEFAULT_TIMEFRAME)
        try:
            days = int(request.query.get("days", bars.DEFAULT_DAYS))
        except ValueError:
            days = -1
        if tf not in bars.TIMEFRAMES or days not in bars.DAYS:
            return _json_response({"error": "unknown timeframe or window"}, status=400)
        loop = asyncio.get_running_loop()
        # only a strategy of this workspace: the key is never a path
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return _json_response({"error": "no such strategy"}, status=404)
        state = await loop.run_in_executor(None, self._fetch_if_stale, ws, s, tf, days)
        doc = await loop.run_in_executor(None, bars.payload, ws, s, tf, days)
        doc["fetch"] = state
        return _json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_feed(self, request: web.Request):
        """The Overview's fair value charts (a strategy priced off the ATJ
        Feed): its market against the feed, from the feed gateway."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import feed
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        try:
            window = int(request.query.get("window", "300"))
        except ValueError:
            window = -1
        if window not in feed.WINDOWS:
            return _json_response({"error": "unknown window"}, status=400)
        try:
            tf = int(request.query.get("tf", "0"))
        except ValueError:
            tf = -1
        if tf not in feed.TIMEFRAMES:
            return _json_response({"error": "unknown timeframe"}, status=400)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return _json_response({"error": "no such strategy"}, status=404)
        doc = await loop.run_in_executor(None, feed.reader().history, ws, s, window, tf)
        return _json_response(doc, headers={"Cache-Control": "no-store"})

    async def handle_book(self, request: web.Request):
        """The Overview's order book (``what=book``) or time & sales
        (``what=trades``): the venue's, for the strategy's market, through
        its gateway (read-only), with the bot's own orders / fills."""
        if not self._own(request):
            raise web.HTTPForbidden(text=REFUSED)
        from . import book
        what = request.query.get("what", "book")
        if what not in ("book", "trades"):
            return _json_response({"error": "unknown view"}, status=400)
        ws = self._workspace_named(request.query.get("ws", ""))
        if ws is None:
            return _json_response({"error": "not a workspace of this panel"}, status=404)
        key = request.query.get("key", "")
        loop = asyncio.get_running_loop()
        s = await loop.run_in_executor(None, lambda: data.strategies(ws).get(key))
        if s is None:
            return _json_response({"error": "no such strategy"}, status=404)
        try:
            r = book.reader()
            doc = await loop.run_in_executor(None, r.book if what == "book" else r.trades, s)
        except Exception as e:                               # noqa: BLE001
            doc = {"bids": [], "asks": [], "ours": [], "error": f"{type(e).__name__}: {e}"[:200]}
        doc["panel"] = bars.panel_options(s)            # the type's own book options
        return _json_response(doc, headers={"Cache-Control": "no-store"})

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
        say(f"IB Gateway screen opened by {who}")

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
            say(f"IB Gateway screen closed ({who})")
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
        app = web.Application()
        aiohttp_jinja2.setup(app, loader=jinja2.FileSystemLoader(TEMPLATES))
        # the page: / (and /web, /m: its addresses before it was the only one)
        for path in ("/", "/web", "/m"):
            app.router.add_get(path, self.handle_web_index)
        app.router.add_get("/mobile", self.handle_mobile)
        app.router.add_get("/api/chart", self.handle_chart)
        app.router.add_get("/api/feed", self.handle_feed)
        app.router.add_get("/api/book", self.handle_book)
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
        app.router.add_static("/panel-static", PANEL_STATIC)
        if self.auth_cfg is not None:
            self.gate = auth.Gate(self.auth_cfg, auth.Store(self.ws.root),
                                  base_url=self._base_url, via_proxy=self._via_tailscale,
                                  own=self._own, log=say)
            app.middlewares.insert(0, self.gate.middleware)      # before any route
            self.gate.routes(app)
        app.on_startup.append(self.on_startup)
        return app

    #: how often a Start that waits for IB Gateway's login looks for it
    IB_WATCH_S = 5.0

    async def _ibkr_after_login(self) -> None:
        """An IBKR gateway whose Start waited for IB Gateway's login starts once
        its API is up (:func:`webapp.ibkr_after_login`), even after a restart of
        this panel (the wait is kept in IB Gateway's state file)."""
        from . import webapp
        while True:
            await asyncio.sleep(self.IB_WATCH_S)
            try:
                msg = await self._loop.run_in_executor(
                    None, webapp.ibkr_after_login, self._workspace_named)
            except Exception as e:                           # noqa: BLE001
                say(f"IBKR gateway after the login: {type(e).__name__}: {e}")
                continue
            if msg:
                say(msg)

    async def on_startup(self, app: web.Application) -> None:
        self._loop = asyncio.get_running_loop()
        from . import ibgw
        if ibgw.shown():
            self._ib_task = asyncio.create_task(self._ibkr_after_login())
        say(f"{APP_NAME} on http://{HOST}:{self.port}  (this machine, or an SSH tunnel to it)")
        say(f"workspace: {self.ws.root}")
        if self.ts_port is not None:
            say(f"Tailscale: https://{self.ts_name}  <- run once on this machine: "
                               f"tailscale serve --bg {self.ts_port}")
            if self.allow_users:
                say("  only for: " + ", ".join(sorted(self.allow_users)))
            else:
                say("  open to EVERY device on the tailnet: --allow-user LOGIN limits it")
        cfg = self.auth_cfg
        if cfg is not None and cfg.google:
            say("sign-in: Google, for " + ", ".join(sorted(cfg.emails))
                               + (" + authenticator code" if cfg.totp else "")
                               + f"; a session lasts {cfg.session_h:g} h")
            for base in ([self._ts_origin()] if self.ts_port is not None else []) + \
                    [f"http://{HOST}:{self.port}"]:
                say(f"  redirect URI (the Google client's): {base}/auth/callback")
        if cfg is not None and cfg.pin:
            say(f"sign-in: PIN ({auth.PIN_ENV}) first; a session lasts "
                               f"{cfg.session_h:g} h; {auth.MAX_FAILURES} wrong PINs in a row "
                               f"lock it until {auth.PIN_UNLOCK_ENV} changes (and a restart)")
        if cfg is not None and cfg.networks:
            say("only from: " + ", ".join(str(n) for n in cfg.networks)
                               + " (and this machine)")
        say("Ctrl+C stops it")

    @staticmethod
    def request_exit() -> None:
        raise GracefulExit()

    def serve(self) -> None:
        """Serve until Ctrl+C, on our sockets (the local port, and the
        Tailscale port as a second socket of the same app)."""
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
    os.environ.setdefault("PYTHONUTF8", "1")
    # NOT pinned to one workspace: the page opens the current one of the
    # Settings tab's list (a switch there reloads the page into the new one)
    os.environ.pop("ATJTE_HOME", None)
    workspaces.remember(ws)
    return PanelServer(ws=ws, host=HOST, port=port, ts_name=ts_name,
                       ts_port=(ts_port or port + 1) if ts_name else None,
                       allow_users=allow_users, auth_cfg=auth_cfg)
