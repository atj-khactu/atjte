"""Who may open the Strategy Panel in the browser: a sign-in, a second
factor and an IP allowlist, each switched on at deployment (``atjte panel
--web`` flags; off, the panel answers exactly as before).

- **Google sign-in** (``--google-login`` with ``--allow-email``): OpenID
  Connect's authorization-code flow with PKCE, a ``state`` and a ``nonce``.
  The ID token comes straight from Google's token endpoint over TLS, which
  OpenID Connect Core 3.1.3.7 accepts in place of checking its signature;
  its issuer, audience, expiry, nonce and ``email_verified`` are checked,
  and only an address of the allowlist gets in (any other Google account is
  refused after a successful Google sign-in). The OAuth client is a Google
  Cloud "Web application" client; its redirect URI is
  ``https://<machine>.<tailnet>.ts.net/auth/callback`` (and, to sign in on
  this machine, ``http://127.0.0.1:<port>/auth/callback``). Its id and secret
  come from ``--google-client FILE`` (the JSON Google offers to download) or
  ``ATJTE_PANEL_GOOGLE_CLIENT_ID`` / ``ATJTE_PANEL_GOOGLE_CLIENT_SECRET``.
- **2FA** (``--2fa``): an authenticator-app code (TOTP, RFC 6238: SHA-1, six
  digits, 30 s), after the Google sign-in. An address without one sets it up
  at its first sign-in: the key (and a QR code when ``segno`` is installed),
  confirmed by a valid code, then :data:`RECOVERY_CODES` one-time recovery
  codes shown once (kept only hashed). A code is used once (its time step is
  remembered); :data:`MAX_FAILURES` wrong ones lock the address for
  :data:`LOCK_S`. ``atjte panel --reset-2fa EMAIL`` deletes an address's
  setup (a lost phone and no recovery code).
- **PIN** (``--pin``): a PIN page before anything else, the PIN from
  ``ATJTE_PANEL_PIN`` — the environment (a deployment's env file), else the
  workspace's ``env/.env``. At least :data:`PIN_MIN` digits. It is kept in
  memory only as a scrypt hash, and taken out of the environment once read,
  so the bots the panel starts do not inherit it. Each wrong PIN is logged
  with its address; :data:`MAX_FAILURES` in a row LOCK the panel for
  everyone, its open PIN sessions too, with no time limit, kept on disk
  (``auth/pin_lock.json``: a restart does not lift it). Only a new value of
  ``ATJTE_PANEL_PIN_UNLOCK`` (the deployment's env file) and a restart lift
  it: the lock remembers the value it was set under (2026-12-17; it was
  15 min, in memory). A new PIN (and a restart) ends every PIN session.
  With ``--google-login`` too, both are asked for.
- **IP allowlist** (``--allow-ip``, addresses or networks, repeatable): any
  other address is refused before anything else, the sign-in pages included.
  The address is the connection's; on the Tailscale port, where Tailscale's
  proxy connects from 127.0.0.1, it is the one the proxy names in
  ``X-Forwarded-For`` (the device's tailnet address, 100.x.y.z); a request
  without it is refused. This machine's own loopback address is always in:
  the local port answers only it.

A session lasts :data:`SESSION_H` hours (``--session-hours``) from its
sign-in and then signs in again; an open page is disconnected at that
moment. Sessions are cookies signed with a key of the workspace
(``.panel_auth/secret.key``): ``--sign-out-everyone`` makes a new key.
Everything is kept in ``<workspace>/.panel_auth/`` (outside git).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import secrets
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlencode

from aiohttp import ClientSession, ClientTimeout, web

#: the folder of the workspace everything is kept in
AUTH_DIR = ".panel_auth"
SESSION_H = 12.0
#: how long a sign-in may take: Google's round trip, then the 2FA code
FLOW_S = 600
TOTP_STEP_S = 30
TOTP_DIGITS = 6
#: codes one step either side are accepted (a phone's clock a little off)
TOTP_WINDOW = 1
RECOVERY_CODES = 8
MAX_FAILURES = 5
LOCK_S = 300
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
ID_ENV = "ATJTE_PANEL_GOOGLE_CLIENT_ID"
SECRET_ENV = "ATJTE_PANEL_GOOGLE_CLIENT_SECRET"
#: the PIN's variable (the environment, else the workspace's env/.env)
PIN_ENV = "ATJTE_PANEL_PIN"
PIN_MIN = 6
#: a new value lifts the PIN lock (MAX_FAILURES wrong PINs in a row), at the
#: panel's next start; the same value as when it locked does not
PIN_UNLOCK_ENV = "ATJTE_PANEL_PIN_UNLOCK"
#: cookie names
C_FLOW, C_PENDING, C_SESSION = "atjte_flow", "atjte_pending", "atjte_session"
C_PIN = "atjte_pin"
#: the panel's paths open without a session (the sign-in itself)
PUBLIC_PREFIX = "/auth/"
#: the time the server answers a wrong sign-in no sooner than
SLOW_S = 0.5


class AuthConfigError(ValueError):
    """The deployment's flags do not make a usable configuration."""


# ── the configuration ────────────────────────────────────────────────────────
@dataclass
class Config:
    google: bool = False
    client_id: str = ""
    client_secret: str = ""
    emails: frozenset = frozenset()
    totp: bool = False
    networks: tuple = ()
    session_h: float = SESSION_H
    #: the PIN (--pin): hashed by the Gate, never shown
    pin: str = field(default="", repr=False)
    #: ATJTE_PANEL_PIN_UNLOCK now: a value other than the lock's lifts it
    pin_unlock: str = field(default="", repr=False)

    @property
    def any(self) -> bool:
        return self.google or bool(self.networks) or bool(self.pin)


def load_client(path: Optional[Path]) -> tuple[str, str]:
    """The OAuth client's id and secret: Google's downloaded JSON
    (``{"web": {"client_id", "client_secret"}}``), else the environment."""
    if path is not None:
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise AuthConfigError(f"--google-client: cannot read {path} ({e})") from e
        c = doc.get("web") or doc.get("installed") or doc
        return str(c.get("client_id") or ""), str(c.get("client_secret") or "")
    return os.environ.get(ID_ENV, ""), os.environ.get(SECRET_ENV, "")


def load_pin(env_file: Optional[Path] = None, name: str = PIN_ENV) -> str:
    """``ATJTE_PANEL_PIN`` (or *name*): the environment's, else *env_file*'s
    (only that line is read). Taken out of the environment: the processes
    the panel starts do not inherit it."""
    raw = os.environ.pop(name, None)
    if raw is None and env_file is not None:
        try:
            from atjte.credentials import parse_env_text
            raw = parse_env_text(Path(env_file).read_text(encoding="utf-8")).get(name)
        except OSError:
            raw = None
    return (raw or "").strip()


def check_pin(pin: str) -> None:
    if not pin:
        raise AuthConfigError(f"--pin needs {PIN_ENV}: in the environment (the deployment's "
                              f"env file) or the workspace's env/.env")
    if not pin.isdigit() or len(pin) < PIN_MIN:
        raise AuthConfigError(f"{PIN_ENV}: at least {PIN_MIN} digits, digits only")


def make_config(*, google: bool = False, emails: Iterable[str] = (), totp: bool = False,
                allow_ips: Iterable[str] = (), session_h: float = SESSION_H,
                client_file: Optional[Path] = None, pin: bool = False,
                pin_value: Optional[str] = None, env_file: Optional[Path] = None) -> Config:
    """The deployment's choices, checked: an error names the flag to fix."""
    emails = frozenset(e.strip().lower() for e in emails if e.strip())
    if (emails or totp or client_file) and not google:
        raise AuthConfigError("--allow-email / --2fa / --google-client need --google-login")
    cid = secret = ""
    if google:
        if not emails:
            raise AuthConfigError("--google-login needs --allow-email ADDRESS (repeatable): "
                                  "which Google accounts may sign in")
        cid, secret = load_client(client_file)
        if not cid or not secret:
            raise AuthConfigError(f"--google-login needs the OAuth client: --google-client "
                                  f"FILE, or {ID_ENV} and {SECRET_ENV}")
    nets = []
    for raw in allow_ips:
        try:
            nets.append(ipaddress.ip_network(raw.strip(), strict=False))
        except ValueError as e:
            raise AuthConfigError(f"--allow-ip {raw!r}: {e}") from e
    if not 0 < session_h <= 24 * 30:
        raise AuthConfigError("--session-hours: between 0 and 720")
    pin_s = unlock = ""
    if pin:
        pin_s = (pin_value if pin_value is not None else load_pin(env_file)).strip()
        check_pin(pin_s)
        unlock = load_pin(env_file, PIN_UNLOCK_ENV)
    return Config(google=google, client_id=cid, client_secret=secret, emails=emails,
                  totp=totp, networks=tuple(nets), session_h=float(session_h), pin=pin_s,
                  pin_unlock=unlock)


# ── TOTP (RFC 6238 over RFC 4226) ────────────────────────────────────────────
def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def totp_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    n = struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF
    return str(n % 10 ** TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_match(secret: str, code: str, now: float, after_step: int = -1) -> Optional[int]:
    """The time step *code* is valid for (within the window, and later than
    *after_step*: a code is used once), else None."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != TOTP_DIGITS:
        return None
    here = int(now // TOTP_STEP_S)
    for step in range(here - TOTP_WINDOW, here + TOTP_WINDOW + 1):
        if step > after_step and hmac.compare_digest(totp_at(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, email: str, issuer: str = "ATJTE Strategy Panel") -> str:
    from urllib.parse import quote
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?"
            + urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1",
                         "digits": TOTP_DIGITS, "period": TOTP_STEP_S}))


def qr_svg(text: str) -> Optional[str]:
    """A QR code of *text* as inline SVG, when ``segno`` is installed."""
    try:
        import segno
    except ImportError:
        return None
    return segno.make(text, error="m").svg_inline(scale=5, dark="#000", light="#fff", border=3)


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().lower().replace("-", "").encode()).hexdigest()


# ── what is kept: the signing key and each address's 2FA ────────────────────
class Store:
    def __init__(self, root: Path) -> None:
        self.dir = Path(root) / AUTH_DIR
        self.users_file = self.dir / "users.json"
        self.key_file = self.dir / "secret.key"
        self.pin_lock_file = self.dir / "pin_lock.json"

    def pin_lock(self) -> dict:
        """``{"failures": n, "locked": bool, "unlock": <hash>, "t": ts}``;
        {} = none kept."""
        try:
            d = json.loads(self.pin_lock_file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_pin_lock(self, d: dict) -> None:
        if d.get("failures") or d.get("locked"):
            self._write(self.pin_lock_file, json.dumps(d))
        else:
            try:
                self.pin_lock_file.unlink()
            except OSError:
                pass

    def _write(self, path: Path, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)

    def key(self) -> bytes:
        try:
            k = bytes.fromhex(self.key_file.read_text(encoding="utf-8").strip())
            if len(k) >= 32:
                return k
        except (OSError, ValueError):
            pass
        return self.new_key()

    def new_key(self) -> bytes:
        k = secrets.token_bytes(32)
        self._write(self.key_file, k.hex())
        return k

    def users(self) -> dict:
        try:
            doc = json.loads(self.users_file.read_text(encoding="utf-8"))
            return doc if isinstance(doc, dict) else {}
        except (OSError, ValueError):
            return {}

    def user(self, email: str) -> Optional[dict]:
        u = self.users().get(email)
        return u if isinstance(u, dict) and u.get("totp") else None

    def save_user(self, email: str, rec: dict) -> None:
        doc = self.users()
        doc[email] = rec
        self._write(self.users_file, json.dumps(doc, indent=2))

    def reset(self, email: str) -> bool:
        doc = self.users()
        if doc.pop(email.strip().lower(), None) is None:
            return False
        self._write(self.users_file, json.dumps(doc, indent=2))
        return True


# ── signed cookies ───────────────────────────────────────────────────────────
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(key: bytes, kind: str, body: dict, ttl_s: float, now: float) -> str:
    doc = dict(body, k=kind, exp=now + ttl_s)
    raw = _b64(json.dumps(doc, separators=(",", ":")).encode())
    return raw + "." + _b64(hmac.new(key, raw.encode(), hashlib.sha256).digest())


def unsign(key: bytes, kind: str, token: Optional[str], now: float) -> Optional[dict]:
    """The body of a token *kind* signed with *key* and not expired, else None."""
    if not token or token.count(".") != 1:
        return None
    raw, mac = token.split(".")
    try:
        good = hmac.compare_digest(_unb64(mac),
                                   hmac.new(key, raw.encode(), hashlib.sha256).digest())
        doc = json.loads(_unb64(raw)) if good else None
    except (ValueError, TypeError):
        return None
    if not isinstance(doc, dict) or doc.get("k") != kind:
        return None
    try:
        return doc if float(doc.get("exp", 0)) > now else None
    except (TypeError, ValueError):
        return None


def id_token_claims(token: str) -> dict:
    """The ID token's claims (its signature not checked: see the module)."""
    try:
        return json.loads(_unb64(token.split(".")[1]))
    except (IndexError, ValueError):
        return {}


def check_claims(c: dict, cfg: Config, nonce: str, now: float) -> str:
    """The signed-in address, else raise :class:`PermissionError` saying why."""
    if c.get("iss") not in GOOGLE_ISSUERS:
        raise PermissionError("the token is not Google's")
    aud = c.get("aud")
    if aud != cfg.client_id and not (isinstance(aud, list) and cfg.client_id in aud):
        raise PermissionError("the token is not for this panel")
    try:
        if float(c.get("exp", 0)) <= now:
            raise PermissionError("the token expired")
    except (TypeError, ValueError):
        raise PermissionError("the token has no expiry") from None
    if not nonce or not hmac.compare_digest(str(c.get("nonce") or ""), nonce):
        raise PermissionError("the sign-in does not match this browser's")
    email = str(c.get("email") or "").strip().lower()
    if not email or c.get("email_verified") not in (True, "true"):
        raise PermissionError("Google reports no verified address")
    if email not in cfg.emails:
        raise PermissionError(f"{email} is not allowed to sign in here")
    return email


# ── the gate ─────────────────────────────────────────────────────────────────
@dataclass
class Gate:
    """The server's half: the middleware and the ``/auth/`` pages.

    *base_url(request)* is the address the browser used
    (``https://<ts name>`` / ``http://127.0.0.1:<port>``); *via_proxy(request)*
    says the request came through Tailscale's proxy (its address is then the
    one the proxy names); *own(request)* is the server's own Host/Origin check."""
    cfg: Config
    store: Store
    base_url: Callable[[web.Request], str]
    via_proxy: Callable[[web.Request], bool]
    own: Callable[[web.Request], bool]
    clock: Callable[[], float] = time.time
    log: Callable[[str], None] = print
    #: address -> (failures, locked until)
    failures: dict = field(default_factory=dict)
    #: address -> the secret being set up (before its first valid code)
    enrolling: dict = field(default_factory=dict)
    #: the PIN page's wrong tries in a row, and the lock (for every address)
    pin_failures: int = 0
    pin_locked: bool = False

    def __post_init__(self) -> None:
        self.key = self.store.key() if (self.cfg.google or self.cfg.pin) else b""
        self._pin_hash, self.pin_v = b"", ""
        if self.cfg.pin:
            self._pin_hash = self._hash_pin(self.cfg.pin)
            #: in each PIN session: a new PIN ends them all
            self.pin_v = hmac.new(self.key, b"pin-v:" + self._pin_hash,
                                  hashlib.sha256).hexdigest()[:24]
            st = self.store.pin_lock()
            self.pin_failures = int(st.get("failures") or 0)
            self.pin_locked = bool(st.get("locked"))
            if self.pin_locked and self._unlock_tag() != st.get("unlock"):
                self.pin_locked, self.pin_failures = False, 0
                self.store.save_pin_lock({})
                self.log(f"PIN lock lifted: {PIN_UNLOCK_ENV} changed")
            elif self.pin_locked:
                self.log(f"PIN LOCKED ({MAX_FAILURES} wrong PINs): set a new "
                         f"{PIN_UNLOCK_ENV} and restart the panel to lift it")

    def _unlock_tag(self) -> str:
        """ATJTE_PANEL_PIN_UNLOCK's value, as kept in the lock file (a hash)."""
        return hmac.new(self.key, b"pin-unlock:" + self.cfg.pin_unlock.encode(),
                        hashlib.sha256).hexdigest()[:24]

    def _hash_pin(self, pin: str) -> bytes:
        salt = hmac.new(self.key, b"atjte-panel-pin-salt", hashlib.sha256).digest()[:16]
        return hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)

    def pin_ok(self, pin: str) -> bool:
        return bool(self._pin_hash) and hmac.compare_digest(self._hash_pin(pin.strip()),
                                                            self._pin_hash)

    def pin_session(self, request: web.Request) -> Optional[dict]:
        if self.pin_locked:                      # locked: no session holds
            return None
        s = unsign(self.key, "pin", request.cookies.get(C_PIN), self.clock())
        if s is None or not hmac.compare_digest(str(s.get("pv") or ""), self.pin_v):
            return None
        return s

    # ── the client's address ────────────────────────────────────────────────
    def client_ip(self, request: web.Request):
        if self.via_proxy(request):
            fwd = request.headers.get("X-Forwarded-For", "")
            last = fwd.split(",")[-1].strip() if fwd else ""
        else:
            last = request.remote or ""
        try:
            return ipaddress.ip_address(last.split("%")[0])
        except ValueError:
            return None

    def ip_allowed(self, request: web.Request) -> bool:
        if not self.cfg.networks:
            return True
        ip = self.client_ip(request)
        if ip is None:
            return False
        if ip.is_loopback and not self.via_proxy(request):
            return True
        return any(ip in n for n in self.cfg.networks if n.version == ip.version)

    # ── the middleware ──────────────────────────────────────────────────────
    @web.middleware
    async def middleware(self, request: web.Request, handler):
        if not self.ip_allowed(request):
            self.log(f"refused: {self.client_ip(request) or 'no address'} is not on "
                     f"--allow-ip ({request.method} {request.path})")
            raise web.HTTPForbidden(text="not allowed from this address")
        if request.path.startswith(PUBLIC_PREFIX):
            return await handler(request)
        ends = []
        if self.cfg.pin:                        # the PIN first: no round trip to Google
            ps = self.pin_session(request)
            if ps is None:
                self._send_to(request, "/auth/pin")
            ends.append(float(ps["exp"]))
        if self.cfg.google:
            sess = self.session(request)
            if sess is None:
                self._send_to(request, "/auth/login")
            ends.append(float(sess["exp"]))
        if not ends or request.headers.get("Upgrade", "").lower() != "websocket":
            return await handler(request)
        # an open page is cut off when its session ends: the page then
        # reconnects, is refused, and a reload signs in again
        task = asyncio.current_task()
        delay = max(0.0, min(ends) - self.clock())
        timer = asyncio.get_running_loop().call_later(delay, task.cancel) if task else None
        try:
            return await handler(request)
        finally:
            if timer is not None:
                timer.cancel()

    def _send_to(self, request: web.Request, page: str) -> None:
        """No session: a page load goes to the sign-in *page*, anything else
        (the API, a websocket) is refused."""
        if request.method == "GET" and request.headers.get("Upgrade", "").lower() \
                != "websocket" and not request.path.startswith(("/api/", "/ws")):
            nxt = request.path if request.path in PAGES else "/"
            raise web.HTTPFound(f"{self.base_url(request)}{page}?" + urlencode({"next": nxt}))
        raise web.HTTPUnauthorized(text="sign in first")

    def session(self, request: web.Request) -> Optional[dict]:
        s = unsign(self.key, "session", request.cookies.get(C_SESSION), self.clock())
        if s is None or str(s.get("email") or "") not in self.cfg.emails:
            return None              # an address since taken off the list: out
        return s

    # ── the pages ───────────────────────────────────────────────────────────
    def routes(self, app: web.Application) -> None:
        if self.cfg.pin:
            app.router.add_get("/auth/pin", self.pin_page)
            app.router.add_post("/auth/pin", self.pin_post)
            app.router.add_post("/auth/lock", self.lock)
        if self.cfg.google or self.cfg.pin:
            app.router.add_get("/auth/logout", self.logout)
        if not self.cfg.google:
            return
        app.router.add_get("/auth/login", self.login)
        app.router.add_get("/auth/google", self.google)
        app.router.add_get("/auth/callback", self.callback)
        app.router.add_get("/auth/2fa", self.second_factor)
        app.router.add_post("/auth/2fa", self.second_factor_post)

    def _guard(self, request: web.Request) -> None:
        if not self.own(request):
            raise web.HTTPForbidden(text="the Strategy Panel answers only its own address")

    def _secure(self, request: web.Request) -> bool:
        return self.base_url(request).startswith("https://")

    def _set(self, resp: web.StreamResponse, request: web.Request, name: str, value: str,
             max_age: float) -> None:
        resp.set_cookie(name, value, max_age=int(max_age), path="/", httponly=True,
                        secure=self._secure(request), samesite="Lax")

    async def login(self, request: web.Request):
        self._guard(request)
        if self.session(request) is not None:
            raise web.HTTPFound(f"{self.base_url(request)}/")
        nxt = _safe_next(request.query.get("next"))
        why = request.query.get("why", "")
        body = (f'<p class="err">{html.escape(why)}</p>' if why else "") + (
            f'<a class="btn" href="{self.base_url(request)}/auth/google?'
            f'{urlencode({"next": nxt})}">Sign in with Google</a>'
            f'<p class="dim">Only the allowed Google accounts get in'
            f'{" — then the code from your authenticator app" if self.cfg.totp else ""}.'
            f' The session lasts {self.cfg.session_h:g} hours.</p>')
        return _page("Sign in", body)

    async def google(self, request: web.Request):
        self._guard(request)
        now = self.clock()
        state, nonce, verifier = (secrets.token_urlsafe(24), secrets.token_urlsafe(24),
                                  secrets.token_urlsafe(48))
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        q = {"client_id": self.cfg.client_id, "redirect_uri": self._redirect(request),
             "response_type": "code", "scope": "openid email", "state": state,
             "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
             "prompt": "select_account"}
        if len(self.cfg.emails) == 1:
            q["login_hint"] = next(iter(self.cfg.emails))
        resp = _go(f"{GOOGLE_AUTH}?{urlencode(q)}")
        self._set(resp, request, C_FLOW, sign(self.key, "flow", {
            "state": state, "nonce": nonce, "v": verifier,
            "next": _safe_next(request.query.get("next"))}, FLOW_S, now), FLOW_S)
        return resp

    def _redirect(self, request: web.Request) -> str:
        return f"{self.base_url(request)}/auth/callback"

    def _fail(self, request: web.Request, why: str) -> web.HTTPFound:
        self.log(f"sign-in refused: {why}")
        resp = web.HTTPFound(f"{self.base_url(request)}/auth/login?"
                             + urlencode({"why": why}))
        resp.del_cookie(C_FLOW, path="/")
        resp.del_cookie(C_PENDING, path="/")
        return resp

    async def callback(self, request: web.Request):
        self._guard(request)
        now = self.clock()
        flow = unsign(self.key, "flow", request.cookies.get(C_FLOW), now)
        if flow is None:
            raise self._fail(request, "the sign-in took too long or was started elsewhere: "
                                      "start again")
        if request.query.get("error"):
            raise self._fail(request, f"Google: {request.query.get('error')}")
        state = request.query.get("state", "")
        if not hmac.compare_digest(state, str(flow.get("state") or "")):
            raise self._fail(request, "the sign-in does not match this browser's: start again")
        code = request.query.get("code", "")
        try:
            tok = await self.exchange(code, flow["v"], self._redirect(request))
            email = check_claims(id_token_claims(str(tok.get("id_token") or "")), self.cfg,
                                 str(flow.get("nonce") or ""), now)
        except PermissionError as e:
            await asyncio.sleep(SLOW_S)
            raise self._fail(request, str(e))
        nxt = _safe_next(flow.get("next"))
        if not self.cfg.totp:
            return self._signed_in(request, email, nxt)
        resp = _go(f"{self.base_url(request)}/auth/2fa")
        resp.del_cookie(C_FLOW, path="/")
        self._set(resp, request, C_PENDING,
                  sign(self.key, "pending", {"email": email, "next": nxt}, FLOW_S, now), FLOW_S)
        return resp

    async def exchange(self, code: str, verifier: str, redirect: str) -> dict:
        """The authorization code for Google's tokens (overridden in tests)."""
        form = {"code": code, "client_id": self.cfg.client_id,
                "client_secret": self.cfg.client_secret, "redirect_uri": redirect,
                "grant_type": "authorization_code", "code_verifier": verifier}
        try:
            async with ClientSession(timeout=ClientTimeout(total=20)) as s:
                async with s.post(GOOGLE_TOKEN, data=form) as r:
                    doc = await r.json(content_type=None)
                    if r.status != 200:
                        raise PermissionError(f"Google refused the sign-in "
                                              f"({doc.get('error', r.status)})")
                    return doc
        except PermissionError:
            raise
        except Exception as e:                               # noqa: BLE001
            raise PermissionError(f"Google could not be reached ({type(e).__name__})") from e

    def _signed_in(self, request: web.Request, email: str, nxt: str,
                   resp: Optional[web.StreamResponse] = None):
        now = self.clock()
        ttl = self.cfg.session_h * 3600.0
        resp = resp if resp is not None else _go(f"{self.base_url(request)}{nxt}")
        self._set(resp, request, C_SESSION, sign(self.key, "session", {"email": email},
                                                 ttl, now), ttl)
        resp.del_cookie(C_FLOW, path="/")
        resp.del_cookie(C_PENDING, path="/")
        self.log(f"signed in: {email} (for {self.cfg.session_h:g} h)")
        return resp

    def _pending(self, request: web.Request) -> dict:
        p = unsign(self.key, "pending", request.cookies.get(C_PENDING), self.clock())
        if p is None or p.get("email") not in self.cfg.emails:
            raise self._fail(request, "the sign-in took too long: start again")
        return p

    def _locked(self, email: str) -> float:
        n, until = self.failures.get(email, (0, 0.0))
        return max(0.0, until - self.clock())

    async def second_factor(self, request: web.Request, error: str = ""):
        self._guard(request)
        p = self._pending(request)
        email = p["email"]
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        form = (f'<form method="post" action="{self.base_url(request)}/auth/2fa">'
                f'<input name="code" autocomplete="one-time-code" inputmode="text" '
                f'autofocus required placeholder="123456">'
                f'<button class="btn">Continue</button></form>')
        if self.store.user(email) is not None:
            return _page("Two-factor code", f'<p>{html.escape(email)}</p>{err}'
                         f'<p class="dim">The 6-digit code from your authenticator app '
                         f'(or a recovery code).</p>{form}')
        secret = self.enrolling.setdefault(email, new_totp_secret())
        uri = otpauth_uri(secret, email)
        qr = qr_svg(uri)
        grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
        return _page("Set up two-factor", (
            f'<p>{html.escape(email)}: add the panel to your authenticator app '
            f'(Google Authenticator, 1Password, Authy…), then enter its code.</p>{err}'
            + (f'<div class="qr">{qr}</div>' if qr else "")
            + f'<p class="dim">Or enter this setup key (time-based):</p>'
              f'<p class="key">{html.escape(grouped)}</p>'
              f'<p class="dim"><a href="{html.escape(uri)}">open in the authenticator app'
              f'</a> (on this phone)</p>{form}'))

    async def second_factor_post(self, request: web.Request):
        self._guard(request)
        p = self._pending(request)
        email = p["email"]
        wait = self._locked(email)
        if wait:
            return await self.second_factor(
                request, f"too many wrong codes: try again in {int(wait) + 1} s")
        code = str((await request.post()).get("code") or "").strip()
        now = self.clock()
        user = self.store.user(email)
        if user is None:                                      # setting up
            secret = self.enrolling.get(email)
            step = totp_match(secret, code, now) if secret else None
            if step is None:
                return await self._wrong(request, email)
            codes = [_recovery_code() for _ in range(RECOVERY_CODES)]
            self.store.save_user(email, {"totp": secret, "last_step": step,
                                         "recovery": [_hash_code(c) for c in codes],
                                         "since": int(now)})
            self.enrolling.pop(email, None)
            self.failures.pop(email, None)
            self.log(f"2FA set up: {email}")
            nxt = _safe_next(p.get("next"))
            body = ('<p>Two-factor is set up. Keep these recovery codes somewhere safe: '
                    'each signs in ONCE without the app, and they are not shown again.</p>'
                    '<pre class="key">' + "\n".join(codes) + '</pre>'
                    f'<a class="btn" href="{self.base_url(request)}{nxt}">Continue</a>')
            return self._signed_in(request, email, nxt, _page("Recovery codes", body))
        step = totp_match(user["totp"], code, now, int(user.get("last_step", -1)))
        if step is not None:
            user["last_step"] = step
        else:
            h = _hash_code(code)
            rec = list(user.get("recovery") or [])
            if len(code) < 8 or h not in rec:
                return await self._wrong(request, email)
            rec.remove(h)
            user["recovery"] = rec
            self.log(f"recovery code used: {email} ({len(rec)} left)")
        self.store.save_user(email, user)
        self.failures.pop(email, None)
        return self._signed_in(request, email, _safe_next(p.get("next")))

    async def _wrong(self, request: web.Request, email: str):
        n, _ = self.failures.get(email, (0, 0.0))
        n += 1
        until = self.clock() + LOCK_S if n >= MAX_FAILURES else 0.0
        self.failures[email] = (0 if until else n, until)
        self.log(f"wrong 2FA code: {email} ({n})")
        await asyncio.sleep(SLOW_S)
        return await self.second_factor(request, "wrong code" if not until else
                                        f"too many wrong codes: locked for {LOCK_S} s")

    # ── the PIN ─────────────────────────────────────────────────────────────
    LOCKED_TEXT = "locked after too many wrong PINs: the administrator must unlock it"

    async def pin_page(self, request: web.Request, error: str = "", status: int = 200):
        self._guard(request)
        nxt = _safe_next(request.query.get("next"))
        if not error and self.pin_session(request) is not None:
            return _go(f"{self.base_url(request)}{nxt}")
        if self.pin_locked and not error:
            error = self.LOCKED_TEXT
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        form = (f'<form method="post" data-bwignore="true" autocomplete="off" '
                f'action="{self.base_url(request)}/auth/pin?'
                f'{urlencode({"next": nxt})}">'
                # no password manager's menu on it: Bitwarden (data-bwignore),
                # 1Password, LastPass (2026-12-17: Bitwarden's unlock prompt)
                f'<input name="pin" type="password" inputmode="numeric" '
                f'autocomplete="off" data-bwignore="true" data-1p-ignore="true" '
                f'data-lpignore="true" data-form-type="other" '
                f'autofocus required placeholder="PIN">'
                f'<button class="btn">Unlock</button></form>')
        resp = _page("Strategy Panel PIN", f'{err}{form}<p class="dim">The session lasts '
                                           f'{self.cfg.session_h:g} hours.</p>')
        resp.set_status(status)
        return resp

    async def pin_post(self, request: web.Request):
        self._guard(request)
        who = self.client_ip(request) or "no address"
        if self.pin_locked:
            self.log(f"PIN refused (locked): {who}")
            return await self.pin_page(request, self.LOCKED_TEXT, 429)
        pin = str((await request.post()).get("pin") or "")
        if not self.pin_ok(pin):
            n = self.pin_failures = self.pin_failures + 1
            self.pin_locked = n >= MAX_FAILURES
            self.store.save_pin_lock({"failures": n, "locked": self.pin_locked,
                                      "unlock": self._unlock_tag(), "t": self.clock()})
            self.log(f"wrong PIN from {who} ({n} of {MAX_FAILURES})"
                     + (f" — PIN LOCKED: set a new {PIN_UNLOCK_ENV} and restart the panel"
                        if self.pin_locked else ""))
            await asyncio.sleep(SLOW_S)
            return await self.pin_page(request, self.LOCKED_TEXT if self.pin_locked
                                       else "wrong PIN", 403)
        if self.pin_failures:
            self.pin_failures = 0
            self.store.save_pin_lock({})
        now = self.clock()
        ttl = self.cfg.session_h * 3600.0
        resp = _go(f"{self.base_url(request)}{_safe_next(request.query.get('next'))}")
        self._set(resp, request, C_PIN, sign(self.key, "pin", {"pv": self.pin_v}, ttl, now),
                  ttl)
        self.log(f"PIN accepted: {who} (for {self.cfg.session_h:g} h)")
        return resp

    async def lock(self, request: web.Request):
        """The page's lock (the padlock in its top bar): this browser's PIN
        session ends, so the PIN is asked again; a Google sign-in stays. A
        POST from the panel's own page only (:meth:`_guard`: its address)."""
        self._guard(request)
        self.log(f"locked: {self.client_ip(request) or 'no address'} (the PIN is asked again)")
        resp = _go(f"{self.base_url(request)}/auth/pin?"
                   + urlencode({"next": _safe_next(request.query.get("next"))}))
        resp.del_cookie(C_PIN, path="/")
        return resp

    async def logout(self, request: web.Request):
        self._guard(request)
        resp = _go(f"{self.base_url(request)}"
                   f"{'/auth/login' if self.cfg.google else '/auth/pin'}")
        for c in (C_SESSION, C_PENDING, C_FLOW, C_PIN):
            resp.del_cookie(c, path="/")
        return resp


def _go(url: str) -> web.Response:
    """A redirect to *url* (a response: an HTTPFound is only for raising)."""
    return web.Response(status=302, headers={"Location": url, "Cache-Control": "no-store"})


def _wait_text(s: float) -> str:
    s = int(s) + 1
    return f"{s} s" if s < 90 else f"{(s + 59) // 60} min"


#: the panel's pages (one page, at three addresses): where a sign-in may return to
PAGES = ("/", "/web", "/m", "/mobile")


def _recovery_code() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(10))
    return raw[:5] + "-" + raw[5:]


def _safe_next(nxt) -> str:
    """Only the panel's own pages: never a redirect elsewhere."""
    return nxt if nxt in PAGES else "/"


def _page(title: str, body: str) -> web.Response:
    doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · Strategy Panel</title><style>
body {{ background:#1a1a1a; color:#b3b3b3; font:15px/1.5 ui-monospace,Consolas,monospace;
       display:flex; justify-content:center; padding-top:10vh; margin:0; }}
main {{ border:1px solid #00a37c; padding:24px 28px; max-width:440px; width:90%; }}
h1 {{ color:#00ffc2; font-size:18px; margin:0 0 16px; }}
.btn {{ display:inline-block; background:#00a37c; color:#0d0d0d; font-weight:700; border:0;
        padding:8px 16px; text-decoration:none; cursor:pointer; font:inherit; }}
.btn:hover {{ background:#00d9a5; }}
input {{ background:#262626; color:#e6e6e6; border:1px solid #444; padding:8px;
         font:inherit; width:12em; margin-right:8px; }}
.err {{ color:#ff5f5f; }} .dim {{ color:#8a8a8a; font-size:13px; }}
.key {{ color:#00ffc2; letter-spacing:1px; }} a {{ color:#00d9a5; }}
.qr svg {{ display:block; margin:8px 0; }}
</style></head><body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    return web.Response(text=doc, content_type="text/html",
                        headers={"Cache-Control": "no-store",
                                 "X-Frame-Options": "DENY",
                                 # not no-referrer: under it Chrome posts a form with
                                 # "Origin: null", which the tailnet check refuses
                                 # (2026-12-17: no PIN could be sent over Tailscale);
                                 # same-origin still sends nothing to other sites
                                 "Referrer-Policy": "same-origin"})
