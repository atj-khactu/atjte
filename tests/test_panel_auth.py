"""The Strategy Panel's sign-in, 2FA and IP allowlist (atjte.panel.auth)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse


from aiohttp import web                                     # noqa: E402
from aiohttp.test_utils import TestClient, TestServer       # noqa: E402

from atjte import workspace                                 # noqa: E402
from atjte.panel import auth                                # noqa: E402

ME = "me@example.com"


def _claims_token(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


class Pieces(unittest.TestCase):
    def test_totp_rfc6238_vector(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(auth.totp_at(secret, 59 // 30), "287082")        # RFC 6238, T=59
        self.assertEqual(auth.totp_at(secret, 1111111109 // 30), "081804")
        self.assertEqual(auth.totp_match(secret, "287 082", 59.0), 1)
        self.assertIsNone(auth.totp_match(secret, "287082", 59.0, after_step=1))  # used once
        self.assertIsNone(auth.totp_match(secret, "287082", 59.0 + 120))        # too old
        self.assertIsNone(auth.totp_match(secret, "12345", 59.0))

    def test_signed_cookies(self):
        k = b"k" * 32
        tok = auth.sign(k, "session", {"email": ME}, 60, 1000.0)
        self.assertEqual(auth.unsign(k, "session", tok, 1030.0)["email"], ME)
        self.assertIsNone(auth.unsign(k, "session", tok, 1061.0))              # expired
        self.assertIsNone(auth.unsign(k, "pending", tok, 1030.0))              # another kind
        self.assertIsNone(auth.unsign(b"x" * 32, "session", tok, 1030.0))      # another key
        raw, mac = tok.split(".")
        forged = auth._b64(json.dumps({"email": "evil@x", "k": "session",
                                       "exp": 9e9}).encode()) + "." + mac
        self.assertIsNone(auth.unsign(k, "session", forged, 1030.0))
        self.assertIsNone(auth.unsign(k, "session", "garbage", 1030.0))

    def test_the_id_token_checks(self):
        cfg = auth.Config(google=True, client_id="cid", emails=frozenset({ME}))
        good = {"iss": "https://accounts.google.com", "aud": "cid", "exp": 2000,
                "nonce": "n", "email": "Me@Example.com", "email_verified": True}
        self.assertEqual(auth.check_claims(good, cfg, "n", 1000), ME)
        for bad in ({"iss": "https://evil"}, {"aud": "other"}, {"exp": 999},
                    {"nonce": "m"}, {"email_verified": False}, {"email": "you@example.com"}):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                auth.check_claims(dict(good, **bad), cfg, "n", 1000)

    def test_the_flags(self):
        with self.assertRaises(auth.AuthConfigError):
            auth.make_config(google=True)                                     # no allowlist
        with self.assertRaises(auth.AuthConfigError):
            auth.make_config(totp=True)                                       # 2FA alone
        with self.assertRaises(auth.AuthConfigError):
            auth.make_config(allow_ips=["not an ip"])
        old = {k: os.environ.pop(k, None) for k in (auth.ID_ENV, auth.SECRET_ENV)}
        try:
            with self.assertRaises(auth.AuthConfigError):                     # no client
                auth.make_config(google=True, emails=[ME])
            os.environ[auth.ID_ENV], os.environ[auth.SECRET_ENV] = "cid", "sec"
            cfg = auth.make_config(google=True, emails=[" Me@Example.com "], totp=True,
                                   allow_ips=["100.64.0.0/10", "100.101.102.103"])
            self.assertEqual(cfg.emails, frozenset({ME}))
            self.assertEqual(cfg.session_h, 12.0)
            self.assertTrue(cfg.any)
            self.assertFalse(auth.make_config().any)                          # all off
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class Flow(unittest.TestCase):
    """The gate in front of a stand-in panel, Google stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [1_800_000_000.0]
        self.addCleanup(self.tmp.cleanup)

    def gate(self, **kw) -> auth.Gate:
        cfg = auth.Config(**{"google": True, "client_id": "cid", "client_secret": "sec",
                             "emails": frozenset({ME}), "totp": True, **kw})
        g = auth.Gate(cfg, auth.Store(Path(self.tmp.name)),
                      base_url=lambda r: f"http://{r.host}",
                      via_proxy=lambda r: r.headers.get("X-Test-Proxy") == "1",
                      own=lambda r: True, clock=lambda: self.now[0], log=lambda m: None)
        self.nonces = []

        async def exchange(code, verifier, redirect):
            self.assertEqual(code, "the-code")
            self.assertTrue(redirect.endswith("/auth/callback"), redirect)
            return {"id_token": _claims_token({
                "iss": "https://accounts.google.com", "aud": "cid", "exp": self.now[0] + 60,
                "nonce": self.nonces[-1], "email": self.email, "email_verified": True})}
        g.exchange = exchange
        self.email = ME
        return g

    def run_client(self, gate: auth.Gate, script):
        async def main():
            app = web.Application(middlewares=[gate.middleware])
            app.router.add_get("/", lambda r: web.Response(text="the panel"))
            app.router.add_get("/api/chart", lambda r: web.json_response({"ok": 1}))
            gate.routes(app)
            async with TestClient(TestServer(app)) as c:
                await script(c)
        auth.SLOW_S, old = 0.0, auth.SLOW_S
        try:
            asyncio.run(main())
        finally:
            auth.SLOW_S = old

    async def sign_in_with_google(self, c) -> None:
        r = await c.get("/auth/google", allow_redirects=False)
        q = parse_qs(urlparse(r.headers["Location"]).query)
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.nonces.append(q["nonce"][0])
        r = await c.get("/auth/callback", params={"code": "the-code", "state": q["state"][0]},
                        allow_redirects=False)
        return r

    def test_google_then_2fa_setup_then_a_code(self):
        g = self.gate()

        async def script(c):
            r = await c.get("/", allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn("/auth/login", r.headers["Location"])
            self.assertEqual((await c.get("/api/chart")).status, 401)
            r = await self.sign_in_with_google(c)
            self.assertTrue(r.headers["Location"].endswith("/auth/2fa"))
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)  # not yet
            page = await (await c.get("/auth/2fa")).text()
            key = re.search(r'class="key">([A-Z2-7 ]+)<', page).group(1).replace(" ", "")
            r = await c.post("/auth/2fa", data={"code": "000000"})
            self.assertIn("wrong code", await r.text())
            r = await c.post("/auth/2fa", data={"code": auth.totp_at(key, int(self.now[0] // 30))})
            pre = re.search(r"<pre[^>]*>(.*?)</pre>", await r.text(), re.S).group(1)
            codes = pre.split()
            self.assertEqual(len(codes), auth.RECOVERY_CODES)
            self.assertEqual(await (await c.get("/")).text(), "the panel")      # in
            self.assertEqual((await c.get("/api/chart")).status, 200)
            # 12 hours on: out again
            self.now[0] += 12 * 3600 + 1
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
            # next sign-in: the code; the same code again is refused (used once)
            await self.sign_in_with_google(c)
            self.now[0] += 30
            code = auth.totp_at(key, int(self.now[0] // 30))
            await c.post("/auth/2fa", data={"code": code})
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 200)
            c.session.cookie_jar.clear()
            await self.sign_in_with_google(c)
            r = await c.post("/auth/2fa", data={"code": code})
            self.assertIn("wrong code", await r.text())
            # a recovery code: once
            await c.post("/auth/2fa", data={"code": codes[0].upper()})
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 200)
            c.session.cookie_jar.clear()
            await self.sign_in_with_google(c)
            r = await c.post("/auth/2fa", data={"code": codes[0]})
            self.assertIn("wrong code", await r.text())
            self.assertEqual(len(g.store.user(ME)["recovery"]), auth.RECOVERY_CODES - 1)
        self.run_client(g, script)

    def test_wrong_codes_lock_and_others_are_refused(self):
        g = self.gate(totp=True)
        auth.Store(Path(self.tmp.name)).save_user(ME, {"totp": auth.new_totp_secret(),
                                                       "last_step": -1, "recovery": []})

        async def script(c):
            await self.sign_in_with_google(c)
            for _ in range(auth.MAX_FAILURES):
                r = await c.post("/auth/2fa", data={"code": "000000"})
            self.assertIn("locked", await r.text())
            secret = g.store.user(ME)["totp"]
            r = await c.post("/auth/2fa", data={"code": auth.totp_at(secret, int(self.now[0] // 30))})
            self.assertIn("too many wrong codes", await r.text())           # even a good one
            # another Google account: refused after Google
            c.session.cookie_jar.clear()
            self.email = "stranger@example.com"
            r = await self.sign_in_with_google(c)
            self.assertIn("not+allowed", r.headers["Location"])
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
            # a callback without this browser's flow cookie
            c.session.cookie_jar.clear()
            r = await c.get("/auth/callback", params={"code": "the-code", "state": "x"},
                            allow_redirects=False)
            self.assertIn("/auth/login?why=", r.headers["Location"])
        self.run_client(g, script)

    def test_without_2fa_google_alone_signs_in(self):
        async def script(c):
            r = await self.sign_in_with_google(c)
            self.assertTrue(r.headers["Location"].endswith(":%d/" % c.port))
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 200)
            await c.get("/auth/logout", allow_redirects=False)
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
        self.run_client(self.gate(totp=False), script)

    def test_ip_allowlist(self):
        g = self.gate(google=False, totp=False,
                      networks=(auth.ipaddress.ip_network("100.101.102.103/32"),))

        async def script(c):
            self.assertEqual((await c.get("/")).status, 200)              # this machine
            hdr = {"X-Test-Proxy": "1"}
            self.assertEqual((await c.get("/", headers=hdr)).status, 403)  # proxied, no address
            ok = dict(hdr, **{"X-Forwarded-For": "100.101.102.103"})
            self.assertEqual((await c.get("/", headers=ok)).status, 200)
            # a browser's own X-Forwarded-For before the proxy's: the proxy's counts
            spoof = dict(hdr, **{"X-Forwarded-For": "100.101.102.103, 100.99.1.2"})
            self.assertEqual((await c.get("/", headers=spoof)).status, 403)
            # loopback through the proxy is not "this machine"
            lo = dict(hdr, **{"X-Forwarded-For": "127.0.0.1"})
            self.assertEqual((await c.get("/", headers=lo)).status, 403)
        self.run_client(g, script)


PIN = "482913"


class PinConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._env = os.environ.pop(auth.PIN_ENV, None)
        self.addCleanup(self._restore)

    def _restore(self):
        os.environ.pop(auth.PIN_ENV, None)
        if self._env is not None:
            os.environ[auth.PIN_ENV] = self._env

    def test_from_the_environment_then_taken_out_of_it(self):
        os.environ[auth.PIN_ENV] = PIN
        cfg = auth.make_config(pin=True)
        self.assertEqual(cfg.pin, PIN)
        self.assertNotIn(auth.PIN_ENV, os.environ)      # the bots it starts never see it
        self.assertNotIn(PIN, repr(cfg))

    def test_else_from_the_workspace_env_file(self):
        f = Path(self.tmp.name) / ".env"
        f.write_text(f"BINANCE_KEY = x\n{auth.PIN_ENV} = '{PIN}'\n", encoding="utf-8")
        self.assertEqual(auth.make_config(pin=True, env_file=f).pin, PIN)
        self.assertNotIn("BINANCE_KEY", os.environ)     # only the PIN's line is used

    def test_missing_short_or_not_digits_is_refused(self):
        for bad in ("", "12345", "12ab56"):
            with self.assertRaises(auth.AuthConfigError):
                auth.make_config(pin=True, pin_value=bad)

    def test_no_pin_flag_no_pin(self):
        os.environ[auth.PIN_ENV] = PIN
        self.assertEqual(auth.make_config().pin, "")
        self.assertFalse(auth.make_config().any)


class PinFlow(Flow):
    """The PIN page in front of the stand-in panel."""

    def pin_gate(self, **kw) -> auth.Gate:
        cfg = auth.Config(pin=PIN, **kw)
        self.logs = []
        return auth.Gate(cfg, auth.Store(Path(self.tmp.name)),
                         base_url=lambda r: f"http://{r.host}",
                         via_proxy=lambda r: False, own=lambda r: True,
                         clock=lambda: self.now[0], log=self.logs.append)

    def test_the_panel_asks_for_the_pin_then_opens(self):
        g = self.pin_gate()

        async def script(c):
            r = await c.get("/", allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn("/auth/pin?next=/", r.headers["Location"])
            self.assertEqual((await c.get("/api/chart", allow_redirects=False)).status, 401)
            r = await c.post("/auth/pin?next=/", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertEqual((await c.get("/")).status, 200)
            self.assertEqual((await c.get("/api/chart")).status, 200)
            await c.get("/auth/logout", allow_redirects=False)
            c.session.cookie_jar.clear()
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
        self.run_client(g, script)
        self.assertTrue(any("PIN accepted" in m for m in self.logs))
        self.assertFalse(any(PIN in m for m in self.logs))      # never logged

    def test_the_padlock_asks_for_the_pin_again(self):
        """The top bar's padlock: a POST ends this browser's PIN session only;
        the next page load goes to the PIN page, and the PIN opens it again."""
        g = self.pin_gate()

        async def script(c):
            await c.post("/auth/pin?next=/", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual((await c.get("/")).status, 200)
            self.assertEqual((await c.get("/auth/lock", allow_redirects=False)).status, 405)
            self.assertEqual((await c.get("/")).status, 200)           # a GET locks nothing
            r = await c.post("/auth/lock?next=/", allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn("/auth/pin?next=%2F", r.headers["Location"])
            r = await c.get("/", allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn("/auth/pin?next=/", r.headers["Location"])
            self.assertEqual((await c.get("/api/chart", allow_redirects=False)).status, 401)
            await c.post("/auth/pin?next=/", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual((await c.get("/")).status, 200)
        self.run_client(g, script)
        self.assertTrue(any(m.startswith("locked:") for m in self.logs))

    def test_five_wrong_pins_lock_until_the_unlock_value_changes(self):
        """2026-12-17: no time limit; the open sessions closed too; a restart
        under the same ATJTE_PANEL_PIN_UNLOCK keeps it; a new value lifts it."""
        g = self.pin_gate(pin_unlock="a")

        async def script(c):
            await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual((await c.get("/")).status, 200)          # a session open
            for i in range(auth.MAX_FAILURES):
                r = await c.post("/auth/pin", data={"pin": "000000"}, allow_redirects=False)
                self.assertEqual(r.status, 403)
            self.assertIn("administrator", await r.text())
            r = await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual(r.status, 429)                     # even the right one, now
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)  # the session too
            self.now[0] += 30 * 86400                           # no time limit
            r = await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual(r.status, 429)
        self.run_client(g, script)
        self.assertEqual(sum("wrong PIN" in m for m in self.logs), auth.MAX_FAILURES)
        self.assertTrue(self.pin_gate(pin_unlock="a").pin_locked)      # restarted: still
        self.assertTrue(self.pin_gate(pin_unlock="a").pin_locked)
        g = self.pin_gate(pin_unlock="b")                                # a new value
        self.assertFalse(g.pin_locked)
        self.assertTrue(any("lock lifted" in m for m in self.logs))
        self.assertFalse(self.pin_gate(pin_unlock="b").pin_locked)

        async def again(c):
            r = await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertEqual((await c.get("/")).status, 200)
        self.run_client(g, again)

    def test_the_pin_page_lets_its_form_post_carry_the_origin(self):
        """no-referrer made Chrome post the form with "Origin: null", refused
        by the tailnet's own-address check (2026-12-17); and the field is
        kept from password managers' menus."""
        g = self.pin_gate()

        async def script(c):
            r = await c.get("/auth/pin")
            self.assertEqual(r.headers["Referrer-Policy"], "same-origin")
            page = await r.text()
            self.assertIn('data-bwignore="true"', page)
            self.assertIn('autocomplete="off"', page)
        self.run_client(g, script)

    def test_wrong_pins_count_across_a_restart_and_a_right_one_clears_them(self):
        g = self.pin_gate()

        async def three(c):
            for i in range(3):
                await c.post("/auth/pin", data={"pin": "000000"}, allow_redirects=False)
        self.run_client(g, three)
        g = self.pin_gate()
        self.assertEqual(g.pin_failures, 3)

        async def right(c):
            await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
        self.run_client(g, right)
        self.assertEqual(self.pin_gate().pin_failures, 0)
        self.assertFalse(auth.Store(Path(self.tmp.name)).pin_lock_file.exists())

    def test_the_unlock_value_is_read_with_the_pin_and_kept_from_the_bots(self):
        os.environ[auth.PIN_ENV] = PIN
        os.environ[auth.PIN_UNLOCK_ENV] = "2026-12-17"
        cfg = auth.make_config(pin=True)
        self.assertEqual(cfg.pin_unlock, "2026-12-17")
        self.assertNotIn(auth.PIN_UNLOCK_ENV, os.environ)
        self.assertNotIn("2026-12-17", repr(cfg))

    def test_a_session_ends_after_its_hours_and_with_a_new_pin(self):
        g = self.pin_gate(session_h=1.0)
        jar = {}

        async def script(c):
            await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            self.assertEqual((await c.get("/")).status, 200)
            jar["cookie"] = c.session.cookie_jar.filter_cookies(c.make_url("/"))[auth.C_PIN].value
            self.now[0] += 3601
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
        self.run_client(g, script)
        self.now[0] -= 3601
        g2 = self.pin_gate(session_h=1.0)
        g2.cfg.pin = "999999"
        g2.__post_init__()                                  # the panel restarted, new PIN

        async def script2(c):
            c.session.cookie_jar.update_cookies({auth.C_PIN: jar["cookie"]})
            self.assertEqual((await c.get("/", allow_redirects=False)).status, 302)
        self.run_client(g2, script2)

    def test_with_google_too_both_are_asked_for(self):
        g = self.gate(totp=False, pin=PIN)

        async def script(c):
            r = await c.get("/", allow_redirects=False)
            self.assertIn("/auth/pin", r.headers["Location"])
            await c.post("/auth/pin", data={"pin": PIN}, allow_redirects=False)
            r = await c.get("/", allow_redirects=False)
            self.assertIn("/auth/login", r.headers["Location"])  # then Google
            await self.sign_in_with_google(c)
            self.assertEqual((await c.get("/")).status, 200)
        self.run_client(g, script)


class Workspace(unittest.TestCase):
    """A temporary workspace, and a workspace list of its own."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atjte_auth_"))
        self.ws = workspace.ensure(self.tmp / "ws")
        self._env = {k: os.environ.get(k) for k in ("ATJTE_WORKSPACES_FILE", "ATJTE_HOME",
                                                    "ATJTE_WORKSPACES_ROOT")}
        os.environ["ATJTE_WORKSPACES_FILE"] = str(self.tmp / "workspaces.json")
        os.environ["ATJTE_WORKSPACES_ROOT"] = str(self.tmp / "ws_root")

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        workspace.set_current(None)
        shutil.rmtree(self.tmp, ignore_errors=True)


class ServerTest(Workspace):
    """The panel's server with the gate (a TEMPORARY workspace list)."""

    def test_the_routes_and_the_gate(self):
        try:
            from atjte.panel import web as pweb
        except ImportError:
            return
        cfg = auth.Config(google=True, client_id="cid", client_secret="sec",
                          emails=frozenset({ME}), totp=True)
        server = pweb.make_server(self.ws, 8099, auth_cfg=cfg)

        async def build():
            app = await server._make_app()
            return app, {r.resource.canonical for r in app.router.routes()
                         if r.resource is not None}
        app, paths = asyncio.run(build())
        self.assertTrue({"/auth/login", "/auth/callback", "/auth/2fa"} <= paths)
        self.assertIs(app.middlewares[0].__self__, server.gate)
        self.assertTrue((self.ws.root / auth.AUTH_DIR / "secret.key").is_file())
        plain = pweb.make_server(self.ws, 8099)
        app, paths = asyncio.run(build_plain(plain))
        self.assertNotIn("/auth/login", paths)


class PadlockTest(Workspace):
    """The page's padlock is shown only when a PIN guards it."""

    def page(self, cfg, path="/"):
        from atjte.panel import web as pweb
        server = pweb.make_server(self.ws, 8099, auth_cfg=cfg)
        server._workspace_named = lambda raw: self.ws

        async def main():
            app = await server._make_app()
            ts = TestServer(app, host="127.0.0.1")
            async with TestClient(ts) as c:
                server.port = ts.port                    # the "local port" is this one
                if cfg is not None and cfg.pin:
                    # signed out, /mobile goes to the PIN page and back to /mobile
                    r = await c.get(path, allow_redirects=False)
                    self.assertEqual(r.status, 302)
                    self.assertTrue(r.headers["Location"].endswith("/auth/pin?next=" + path))
                    r = await c.post(f"/auth/pin?next={path}", data={"pin": PIN},
                                     allow_redirects=False)
                    self.assertTrue(r.headers["Location"].endswith(path))
                r = await c.get(path)
                self.assertEqual(r.status, 200)
                return await r.text()
        auth.SLOW_S, old = 0.0, auth.SLOW_S
        try:
            return asyncio.run(main())
        finally:
            auth.SLOW_S = old

    def test_with_a_pin_the_page_has_the_padlock(self):
        text = self.page(auth.Config(pin=PIN))
        self.assertIn('action="/auth/lock?next=/"', text)
        self.assertIn('method="post"', text)

    def test_without_one_it_has_none(self):
        self.assertNotIn("/auth/lock", self.page(None))
        self.assertNotIn("/auth/lock", self.page(None, "/mobile"))

    def test_the_phone_page_locks_back_to_itself(self):
        self.assertIn('action="/auth/lock?next=/mobile"', self.page(auth.Config(pin=PIN), "/mobile"))


async def build_plain(server):
    app = await server._make_app()
    return app, {r.resource.canonical for r in app.router.routes() if r.resource is not None}


if __name__ == "__main__":
    unittest.main()
