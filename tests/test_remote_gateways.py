"""Remote gateways: a gateway host serving the tailnet, and a workspace
using its gateways (atjte.gateways.remote, atjte.panel.remote_mirror,
atjte.gateway_host)."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from atjte import workspace
from atjte.gateways import remote
from atjte.panel import data, gateway_ctl, importer, remote_mirror

TS = "100.92.241.80"


def conn(port=5620, kind="mt5", name="mt5_ld", token="tok123", key="stat456"):
    return remote.connection_string(host=TS, port=port, kind=kind, name=name, token=token,
                                    status_port=8790, status_key=key)


class ListenHostTests(unittest.TestCase):
    def test_loopback_or_the_tailnet_never_a_public_address(self):
        self.assertEqual(remote.check_listen_host(None), "127.0.0.1")
        self.assertEqual(remote.check_listen_host("localhost"), "127.0.0.1")
        self.assertEqual(remote.check_listen_host("Tailscale"), "tailscale")
        self.assertEqual(remote.check_listen_host("100.64.0.1"), "100.64.0.1")
        for bad in ("0.0.0.0", "::", "34.85.66.18", "192.168.1.5", "100.128.0.1", "example.com"):
            with self.assertRaises(remote.RemoteError, msg=bad):
                remote.check_listen_host(bad)

    def test_tailscale_resolves_to_this_machines_address_or_refuses(self):
        with mock.patch.object(remote, "tailscale_ipv4", return_value=TS):
            self.assertEqual(remote.resolve_listen_host("tailscale"), TS)
        with mock.patch.object(remote, "tailscale_ipv4", return_value=None):
            with self.assertRaises(remote.RemoteError):
                remote.resolve_listen_host("tailscale")

    def test_gateway_configs_take_and_check_listen_host(self):
        from atjte.gateways.databento import config as dbc
        d = Path(tempfile.mkdtemp())
        (d / "gateway.json").write_text(json.dumps(
            {"name": "db", "venue": "databento", "listen_host": "tailscale"}), encoding="utf-8")
        self.assertEqual(dbc.load(str(d)).listen_host, "tailscale")
        (d / "gateway.json").write_text(json.dumps(
            {"name": "db", "venue": "databento", "listen_host": "0.0.0.0"}), encoding="utf-8")
        with self.assertRaises(dbc.ConfigError):
            dbc.load(str(d))


class ConnectionStringTests(unittest.TestCase):
    def test_round_trip(self):
        c = remote.parse_connection(conn())
        self.assertEqual(c, {"host": TS, "port": 5620, "kind": "mt5", "name": "mt5_ld",
                             "token": "tok123", "status_port": 8790, "status_key": "stat456"})

    def test_refusals(self):
        for bad in ("http://x", "atjgw://34.85.66.18:5620/mt5/a?token=t",
                    f"atjgw://{TS}:5620/mt5/a", f"atjgw://{TS}/mt5/a?token=t"):
            with self.assertRaises(remote.RemoteError, msg=bad):
                remote.parse_connection(bad)


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.ws = workspace.ensure(Path(tempfile.mkdtemp()))
        workspace.set_current(self.ws)
        self.addCleanup(workspace.set_current, None)
        p = mock.patch.object(remote_mirror, "ensure", lambda ws: None)   # no poller
        p.start()
        self.addCleanup(p.stop)
        self._env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))


class RegistryTests(WorkspaceCase):
    def test_add_find_token_remove(self):
        r = remote.add(self.ws, conn())
        self.assertEqual((r.name, r.kind, r.host, r.port), ("mt5_ld", "mt5", TS, 5620))
        env = self.ws.env_file.read_text(encoding="utf-8")
        self.assertIn("remote_mt5_ld_token", env)
        self.assertIn("remote_mt5_ld_status_key", env)
        self.assertNotIn("tok123", (r.dir / "gateway.json").read_text(encoding="utf-8"))
        self.assertEqual(remote.find(TS, 5620, self.ws), r)
        os.environ["mt5_gateway_token"] = "local"
        self.assertEqual(remote.token_for(TS, 5620, "mt5_gateway_token"), "tok123")
        self.assertEqual(remote.token_for("127.0.0.1", 5620, "mt5_gateway_token"), "local")
        with self.assertRaises(remote.RemoteError):               # the same name again
            remote.add(self.ws, conn())
        with self.assertRaises(remote.RemoteError):               # the same address again
            remote.add(self.ws, conn(), name="other")
        remote.remove(self.ws, "mt5_ld")
        self.assertEqual(remote.entries(self.ws), [])
        self.assertNotIn("remote_mt5_ld_token", self.ws.env_file.read_text(encoding="utf-8"))


class MirrorTests(WorkspaceCase):
    def status(self, age=1.0):
        return {"host": "vm1", "gateways": [{
            "kind": "mt5", "name": "mt5_ld", "port": 5620, "listen_host": "tailscale",
            "config": {"name": "mt5_ld", "venue": "mt5", "listen_port": 5620},
            "heartbeat": {"pid": 77, "clients": ["a"], "listen_host": TS}, "age_s": age,
            "accounts": {"accounts": [{"account": "main", "equity": 1000.0}]},
            "markets": {"symbols": ["EURUSD", "XAUUSD"]}, "log": "line 1\nline 2\n"}]}

    def test_a_mirrored_gateway_reads_like_a_local_one(self):
        r = remote.add(self.ws, conn())
        self.assertEqual(remote_mirror.mirror(r, self.status()), "")
        g = next(g for g in data.gateways(self.ws) if g.remote is not None)
        self.assertTrue(g.running)
        self.assertEqual((g.kind, g.port, g.host, g.clients), ("mt5", 5620, TS, 1))
        self.assertEqual(gateway_ctl.state(g), "running")
        self.assertEqual([m["symbol"] for m in g.markets()], ["EURUSD", "XAUUSD"])
        self.assertEqual(g.accounts_doc["accounts"][0]["equity"], 1000.0)
        self.assertIn("line 2", g.log_tail())
        self.assertTrue(g.serves(TS, 5620))
        self.assertFalse(g.serves("127.0.0.1", 5620))
        with self.assertRaises(gateway_ctl.SetupError):
            gateway_ctl.start(self.ws, g)
        with self.assertRaises(gateway_ctl.SetupError):
            gateway_ctl.stop(g)
        opts = importer.gateway_settings(g, "mt5", "main", magic=7)["VENUE_CLIENT_OPTIONS"]
        self.assertIn(f"'gateway_host': '{TS}'", opts)

    def test_a_host_that_does_not_answer_reads_unreachable(self):
        r = remote.add(self.ws, conn())
        with mock.patch.object(remote, "fetch_status", side_effect=OSError("timed out")):
            remote_mirror.poll_once(self.ws)
        g = next(g for g in data.gateways(self.ws) if g.remote is not None)
        self.assertFalse(g.running)
        self.assertEqual(gateway_ctl.state(g), "unreachable")
        self.assertIn("timed out", g.remote["error"])
        self.assertEqual(gateway_ctl.delete_blockers(self.ws, g), [])
        gateway_ctl.delete(self.ws, g)
        self.assertEqual(remote.entries(self.ws), [])

    def test_a_port_the_host_does_not_serve(self):
        r = remote.add(self.ws, conn(port=5621))
        self.assertIn("no mt5 gateway on port 5621", remote_mirror.mirror(r, self.status()))


class HostTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        from atjte import gateway_host
        self.gh = gateway_host
        self.folder, _ = gateway_ctl.save(self.ws, "databento", "db_cme", {
            "databento_api_key": "db-secretkey", "listen_host": "tailscale"}, create=True)
        self.host = gateway_host.Host(self.ws, 8790)

    def test_keys_are_made_once(self):
        a, s, made = self.gh.keys(self.ws)
        self.assertFalse(made)                                   # Host() made them
        self.assertEqual((a, s), (self.host.admin, self.host.status_key))

    def test_status_names_no_secret(self):
        doc = json.dumps(self.gh.status_doc(self.ws))
        self.assertIn("db_cme", doc)
        self.assertNotIn("db-secretkey", doc)
        token = self.gh._gateway_env(next(g for g in data.gateways(self.ws)))["db_gateway_token"]
        self.assertNotIn(token, doc)

    def test_the_connection_string_needs_the_tailnet(self):
        g = next(g for g in data.gateways(self.ws))
        with mock.patch.object(remote, "tailscale_ipv4", return_value=TS):
            c = remote.parse_connection(self.gh.connection(self.ws, g, "sk", 8790))
        self.assertEqual((c["host"], c["port"], c["kind"], c["name"], c["status_key"]),
                         (TS, 5670, "databento", "db_cme", "sk"))
        self.assertTrue(c["token"])
        gateway_ctl.save(self.ws, "databento", "db_cme", {"listen_host": "127.0.0.1"},
                         create=False)
        g = next(g for g in data.gateways(self.ws))
        with self.assertRaises(gateway_ctl.SetupError):
            self.gh.connection(self.ws, g, "sk", 8790)

    def test_the_api_sign_in_origin_and_status_key(self):
        try:
            from aiohttp.test_utils import TestClient, TestServer
        except ImportError:
            self.skipTest("aiohttp")

        async def go():
            async with TestClient(TestServer(self.host.make_app())) as c:
                self.assertEqual((await c.get("/api/overview")).status, 401)
                self.assertEqual((await c.get("/api/status")).status, 401)
                r = await c.get("/api/status",
                                headers={"Authorization": f"Bearer {self.host.status_key}"})
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["gateways"][0]["name"], "db_cme")
                # the status key opens nothing else
                r = await c.get("/api/overview",
                                headers={"Authorization": f"Bearer {self.host.status_key}"})
                self.assertEqual(r.status, 401)
                # sign-in: from this page only, the right key only
                self.assertEqual((await c.post("/api/login", json={"key": self.host.admin}))
                                 .status, 403)
                r = await c.post("/api/login", json={"key": "nope"}, headers={"X-ATJ": "1"})
                self.assertEqual(r.status, 401)
                r = await c.post("/api/login", json={"key": self.host.admin},
                                 headers={"X-ATJ": "1"})
                self.assertEqual(r.status, 200)
                r = await c.get("/api/overview")
                self.assertEqual(r.status, 200)
                self.assertEqual([k["id"] for k in (await r.json())["kinds"]],
                                 ["databento", "atjfeed", "mt5"])
                # a change without the header, or from another origin, is refused
                self.assertEqual((await c.post("/api/gateways/databento/db_cme/stop")).status,
                                 403)
                r = await c.post("/api/gateways/databento/db_cme/stop",
                                 headers={"X-ATJ": "1", "Origin": "http://evil.example"})
                self.assertEqual(r.status, 403)
                r = await c.post("/api/gateways/databento/db_cme/stop", headers={"X-ATJ": "1"})
                self.assertEqual(r.status, 400)                  # it is stopped: said why
                self.assertIn("stopped", (await r.json())["error"])
                r = await c.get("/api/gateways/databento/db_cme")
                self.assertFalse((await r.json())["settings"]["_set"].get("databento_api_key")
                                 is False)
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()


class DualListenTests(unittest.TestCase):
    def test_a_tailnet_gateway_also_answers_on_loopback(self):
        import socket
        from atjte.gateways.databento.gateway import DatabentoGateway

        class Up:
            def set_quote_handler(self, fn):
                pass

            def status(self):
                return {}

            def stop(self):
                pass

        gw = DatabentoGateway(Up(), host="127.0.0.2", port=0, token="t")   # stands in for 100.x
        try:
            gw.start()
        except OSError as e:
            self.skipTest(f"127.0.0.2 cannot be bound here ({e})")
        try:
            for addr in ("127.0.0.2", "127.0.0.1"):
                with socket.create_connection((addr, gw.port), timeout=2):
                    pass
        finally:
            gw.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", gw.port), timeout=1).close()
