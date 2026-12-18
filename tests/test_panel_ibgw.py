"""IB Gateway on a Linux server, from the Strategy Panel (atjte.panel.ibgw):
the files it writes, IBKR's and GitHub's answers it reads, where it runs."""
from __future__ import annotations

import unittest
from unittest import mock

from atjte.panel import ibgw


class FilesTests(unittest.TestCase):
    def test_the_settings_hold_no_login(self):
        ini = ibgw.config_ini("paper")
        lines = dict(l.split("=", 1) for l in ini.splitlines() if "=" in l and not l.startswith("#"))
        self.assertEqual(lines["IbLoginId"], "")
        self.assertEqual(lines["IbPassword"], "")
        self.assertEqual(lines["TradingMode"], "paper")
        # the API for this machine only, and read-write for the bots
        self.assertEqual(lines["AcceptIncomingConnectionAction"], "reject")
        self.assertEqual(lines["TrustedTwsApiClientIPs"], "")
        self.assertEqual(lines["ReadOnlyApi"], "no")
        self.assertEqual(lines["AutoRestartTime"], ibgw.RESTART_AT)
        self.assertEqual(dict(l.split("=", 1) for l in ibgw.config_ini("live").splitlines()
                              if l.startswith("TradingMode"))["TradingMode"], "live")

    def test_only_paper_or_live(self):
        with self.assertRaises(ValueError):
            ibgw.config_ini("demo")
        with self.assertRaises(ValueError):
            ibgw.set_mode("demo")

    def test_the_screen_listens_on_loopback_only(self):
        sh = ibgw.run_sh("1037", "/opt/atjte-ibgw/Jts/ibgateway/1037/jre/bin")
        self.assertIn(f"-localhost -rfbport {ibgw.VNC_PORT}", sh)
        self.assertIn("-nolisten tcp", sh)
        self.assertIn(f"ibcstart.sh\" 1037 --gateway --tws-path={ibgw.JTS}", sh)
        self.assertIn("--java-path=/opt/atjte-ibgw/Jts/ibgateway/1037/jre/bin", sh)
        self.assertIn(f"--ibc-ini={ibgw.CONFIG}", sh)
        self.assertIn(f"TZ={ibgw.TIMEZONE}", sh)       # the daily restart in CME's break
        self.assertNotIn("--java-path", ibgw.run_sh("1037", None))

    def test_the_service_restarts_it(self):
        unit = ibgw.unit_file()
        self.assertIn(f"ExecStart={ibgw.RUN}", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("WantedBy=multi-user.target", unit)


class ReadsTests(unittest.TestCase):
    def test_ibkrs_version(self):
        text = 'ibgatewaystable_callback({"buildVersion":"10.37.1l","buildDateTime":"x"});'
        self.assertEqual(ibgw.parse_version(text), ("10.37.1l", "1037"))
        with self.assertRaises(ValueError):
            ibgw.parse_version("{}")

    def test_ibcs_linux_zip(self):
        rel = {"assets": [{"name": "IBCWin-3.23.0.zip", "browser_download_url": "w"},
                          {"name": "IBCLinux-3.23.0.zip", "browser_download_url": "l"}]}
        self.assertEqual(ibgw.pick_ibc_asset(rel), ("IBCLinux-3.23.0.zip", "l"))
        with self.assertRaises(ValueError):
            ibgw.pick_ibc_asset({"assets": []})


class WhereTests(unittest.TestCase):
    def test_not_on_windows_or_without_root(self):
        with mock.patch.object(ibgw.sys, "platform", "win32"):
            ok, why = ibgw.supported()
            self.assertFalse(ok)
            self.assertIn("Linux", why)
            self.assertFalse(ibgw.shown())
        with mock.patch.object(ibgw.sys, "platform", "linux"), \
                mock.patch.object(ibgw.os, "geteuid", create=True, return_value=1000):
            ok, why = ibgw.supported()
            self.assertFalse(ok)
            self.assertIn("root", why)

    def test_install_refused_where_not_supported(self):
        with mock.patch.object(ibgw, "supported", return_value=(False, "not here")):
            with self.assertRaises(RuntimeError):
                ibgw.start_install("paper")
            with self.assertRaises(RuntimeError):
                ibgw.install("paper")

    def test_status_where_not_supported(self):
        with mock.patch.object(ibgw, "supported", return_value=(False, "not here")), \
                mock.patch.object(ibgw, "read_state", return_value={}), \
                mock.patch.object(ibgw, "installed", return_value=False), \
                mock.patch.object(ibgw, "installing", return_value=False), \
                mock.patch.object(ibgw, "tail", return_value=""):
            st = ibgw.status()
        self.assertFalse(st["supported"])
        self.assertFalse(st["api_up"])
        self.assertEqual((st["mode"], st["api_port"]), ("paper", 4002))
        self.assertIsNone(st["api_mode"])

    def test_logged_in_is_its_api_port_open_in_either_mode(self):
        """Logged in = the API port open; a login in the other mode (picked on
        IB Gateway's own screen) is seen as api_mode, not as no login."""
        def status(mode, open_ports):
            with mock.patch.object(ibgw, "supported", return_value=(True, "")), \
                    mock.patch.object(ibgw, "read_state", return_value={"mode": mode}), \
                    mock.patch.object(ibgw, "mode", return_value=mode), \
                    mock.patch.object(ibgw, "installed", return_value=True), \
                    mock.patch.object(ibgw, "installing", return_value=False), \
                    mock.patch.object(ibgw, "service_state", return_value="active"), \
                    mock.patch.object(ibgw, "service_log", return_value=""), \
                    mock.patch.object(ibgw, "port_open", side_effect=lambda p, *a, **k: p in open_ports):
                st = ibgw.status()
            return st["api_up"], st["api_mode"]
        self.assertEqual(status("paper", {4002, ibgw.VNC_PORT}), (True, "paper"))
        self.assertEqual(status("paper", {4001, ibgw.VNC_PORT}), (False, "live"))
        self.assertEqual(status("live", {ibgw.VNC_PORT}), (False, None))


if __name__ == "__main__":
    unittest.main()
