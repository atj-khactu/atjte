"""Key pairs a gateway makes for itself (Revolut X's Ed25519): the key
module, the CCXT gateway reading it, and the panel's Generate keys.

    cd tests && python -m unittest test_panel_keypair
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from atjte import workspace
from atjte.gateways import keypair as K
from atjte.gateways.ccxt import config as CFG
from atjte.gateways.ccxt import upstream as U
from atjte.panel import gateway_ctl as ctl


def _verify(public_pem: str, message: bytes, signature_b64: str) -> None:
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    load_pem_public_key(public_pem.encode()).verify(base64.b64decode(signature_b64), message)


class KeyPairTest(unittest.TestCase):
    def test_a_new_key_is_one_line_and_its_public_half_verifies_ccxts_signature(self):
        import ccxt
        line = K.generate()
        self.assertNotIn("\n", line)
        pub = K.public_pem(line)
        self.assertTrue(pub.startswith("-----BEGIN PUBLIC KEY-----\n"))
        self.assertTrue(pub.endswith("-----END PUBLIC KEY-----\n"))
        pem = K.private_pem(line)
        sig = ccxt.Exchange.eddsa(b"1700000000000GET/api/1.0/balances", pem, "ed25519")
        _verify(pub, b"1700000000000GET/api/1.0/balances", sig)       # raises if not
        self.assertNotEqual(K.generate(), line)                     # a new key each time

    def test_a_pasted_openssl_pem_reads_as_the_same_key(self):
        line = K.generate()
        pem = K.private_pem(line)
        self.assertEqual(K.public_pem(pem), K.public_pem(line))
        self.assertEqual(K.public_pem(pem.replace("\n", " ")), K.public_pem(line))

    def test_a_bad_key_is_refused_without_its_value(self):
        for bad in ("", "nope", base64.b64encode(b"x" * 48).decode()):
            with self.assertRaises(K.KeyPairError) as cm:
                K.public_pem(bad)
            if bad:
                self.assertNotIn(bad, str(cm.exception))
        with self.assertRaises(ValueError):
            K.generate("rsa")

    def test_its_gateway_env_name(self):
        self.assertEqual(K.env_name("revolutx"), "revolutx_private_key")
        self.assertEqual(K.env_name("revolutx", "sub1"), "revolutx_private_key_sub1")


class CcxtGatewayKeyPairTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old = os.environ.get("ATJTE_GATEWAYS_DIR")
        os.environ["ATJTE_GATEWAYS_DIR"] = self._td.name

    def tearDown(self):
        if self._old is None:
            os.environ.pop("ATJTE_GATEWAYS_DIR", None)
        else:
            os.environ["ATJTE_GATEWAYS_DIR"] = self._old
        self._td.cleanup()

    def test_revolutx_needs_the_api_key_and_the_private_key_not_a_secret(self):
        d = CFG.scaffold("Revolut X", "revolutx")
        ex = (d / "gateway.env.example").read_text(encoding="utf-8")
        self.assertIn("revolutx_key =", ex)
        self.assertIn("revolutx_private_key =", ex)
        self.assertNotIn("revolutx_secret", ex)
        cfg = CFG.load("Revolut X")
        self.assertEqual(cfg.keypair, "ed25519")
        self.assertEqual(cfg.missing, ["revolutx_key", "revolutx_private_key"])
        line = K.generate()
        (d / "gateway.env").write_text(f"revolutx_key = AK\nrevolutx_private_key = {line}\n"
                                       f"ccxt_gateway_token = TT\n", encoding="utf-8")
        cfg = CFG.load("Revolut X")
        self.assertTrue(cfg.complete)
        creds = cfg.account_creds()["main"]
        self.assertEqual(creds["apiKey"], "AK")
        self.assertEqual(creds["privateKey"], K.private_pem(line))
        self.assertNotIn("secret", creds)
        self.assertNotIn(line[:40], json.dumps(cfg.status()))

    def test_a_bad_private_key_is_missing_and_says_why(self):
        d = CFG.scaffold("rx", "revolutx")
        (d / "gateway.env").write_text("revolutx_key = AK\nrevolutx_private_key = nope\n",
                                       encoding="utf-8")
        cfg = CFG.load("rx")
        self.assertFalse(cfg.complete)
        self.assertEqual(len(cfg.missing), 1)
        self.assertTrue(cfg.missing[0].startswith("revolutx_private_key (the private key is not"))
        self.assertNotIn("nope", cfg.missing[0])

    def test_the_upstream_hands_ccxt_the_private_key(self):
        up = U.CcxtUpstream("revolutx", {"main": {"apiKey": "AK", "privateKey": "PEM"}},
                            client_factory=lambda *a: None, feed_factory=lambda *a, **k: None)
        self.assertEqual(up._extra({"apiKey": "AK", "privateKey": "PEM"}), {"privateKey": "PEM"})
        self.assertEqual(up._extra({"apiKey": "k", "secret": "s"}), {})


class PanelKeyPairTest(unittest.TestCase):
    """Generate keys on the Gateways page: the private key into the
    gateway's own gateway.env, only the public half ever out."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="atjte_kp_"))
        self._env = {k: os.environ.get(k) for k in ("ATJTE_WORKSPACES_FILE",
                                                    "ATJTE_WORKSPACES_ROOT")}
        os.environ["ATJTE_WORKSPACES_FILE"] = str(self.tmp / "workspaces.json")
        os.environ["ATJTE_WORKSPACES_ROOT"] = str(self.tmp / "ws_root")
        self.ws = workspace.ensure(self.tmp / "ws")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        workspace.set_current(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gateway(self, folder: Path, running=False):
        return SimpleNamespace(dir=folder, kind="ccxt", remote=None, running=running,
                               name=folder.name)

    def test_the_form_has_no_secret_and_no_required_api_key_for_a_key_pair_venue(self):
        self.assertEqual(ctl.shown_fields("ccxt", "revolutx"),
                         ("exchange", "order_transport", "api_key",
                          # the gateway's volume limits (the drawdown is OKX's alone)
                          "risk_max_daily_volume_usd", "risk_max_hourly_volume_usd"))
        self.assertIn("api_secret", ctl.shown_fields("ccxt", "coinbase"))
        self.assertIn("risk_max_daily_drawdown", ctl.shown_fields("ccxt", "okx"))
        api_key = next(f for f in ctl.KINDS["ccxt"].fields if f.key == "api_key")
        self.assertFalse(ctl.required("ccxt", api_key, "revolutx"))
        self.assertTrue(ctl.required("ccxt", api_key, "coinbase"))

    def test_create_then_generate_then_save_the_api_key(self):
        folder, _ = ctl.save(self.ws, "ccxt", "Revolut X", {"exchange": "revolutx"},
                             create=True)
        g = self.gateway(folder)
        kp = ctl.keypair_of(g)
        self.assertEqual((kp["algorithm"], kp["name"], kp["public"]),
                         ("ed25519", "revolutx_private_key", None))
        self.assertEqual(ctl.missing(g), ["revolutx_key", "revolutx_private_key"])
        msg = ctl.generate_keypair(g)
        self.assertIn("ed25519", msg)
        env = (folder / "gateway.env").read_text(encoding="utf-8")
        line = next(x.split("=", 1)[1] for x in env.splitlines()
                    if x.startswith("revolutx_private_key="))
        kp = ctl.keypair_of(g)
        self.assertEqual(kp["public"], K.public_pem(line))
        self.assertNotIn(line, json.dumps(kp))                  # never the private key
        self.assertEqual(ctl.missing(g), ["revolutx_key"])
        # the API key made from it, saved on the form: complete, the key kept
        ctl.save(self.ws, "ccxt", "Revolut X", {"api_key": "AK"}, create=False)
        self.assertEqual(ctl.missing(g), [])
        self.assertEqual(ctl.keypair_of(g)["public"], kp["public"])

    def test_generating_again_replaces_the_key_and_a_running_gateway_is_told_to_restart(self):
        folder, _ = ctl.save(self.ws, "ccxt", "rx", {"exchange": "revolutx"}, create=True)
        ctl.generate_keypair(self.gateway(folder))
        first = ctl.keypair_of(self.gateway(folder))["public"]
        msg = ctl.generate_keypair(self.gateway(folder, running=True))
        self.assertIn("restart", msg)
        self.assertNotEqual(ctl.keypair_of(self.gateway(folder))["public"], first)
        env = (folder / "gateway.env").read_text(encoding="utf-8")
        self.assertEqual(env.count("revolutx_private_key="), 1)

    def test_a_key_secret_gateway_has_no_key_pair(self):
        folder, _ = ctl.save(self.ws, "ccxt", "cb", {"exchange": "coinbase", "api_key": "K",
                                                     "api_secret": "S"}, create=True)
        self.assertIsNone(ctl.keypair_of(self.gateway(folder)))
        with self.assertRaises(ctl.SetupError):
            ctl.generate_keypair(self.gateway(folder))
        # ... and its API key is still required
        with self.assertRaises(ctl.SetupError):
            ctl.save(self.ws, "ccxt", "cb2", {"exchange": "coinbase"}, create=True)


if __name__ == "__main__":
    unittest.main()
