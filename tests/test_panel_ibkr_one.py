"""An IBKR gateway on this machine's IB Gateway: the Gateways page shows the
two as ONE gateway (atjte.panel.webapp._ibkr_action, ibkr_after_login)."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_panel import PanelBase, _gateway  # noqa: E402

from atjte.panel import gateway_ctl, ibgw, webactions, webapp  # noqa: E402
from atjte.panel.webapp import ActionError  # noqa: E402


class IbkrOneGatewayTests(PanelBase):
    def setUp(self) -> None:
        super().setUp()
        self.state = self.tmp / "ibgw_state.json"
        self.ib = {"installed": True, "mode": "live", "service": "active", "api_up": False,
                   "api_mode": None}
        for p in (mock.patch.object(ibgw, "STATE", self.state),
                  mock.patch.object(ibgw, "ROOT", self.tmp),
                  mock.patch.object(ibgw, "shown", return_value=True),
                  mock.patch.object(ibgw, "status", side_effect=lambda: dict(self.ib))):
            p.start()
            self.addCleanup(p.stop)
        self.dir = _gateway(self.ws, "ibkr", "ibkr_live",
                            {"listen_port": 5660, "network": "live", "host": "127.0.0.1",
                             "port": 4001, "client_id": 7}, running=False)
        self.gid = webapp.gateway_id(next(g for g in webapp.data.gateways(self.ws)
                                          if g.dir == self.dir))

    def row(self) -> dict:
        return next(r for r in webapp.gateways_page(self.ws)["gateways"] if r["id"] == self.gid)

    def test_which_gateways_are_on_it(self):
        self.assertTrue(ibgw.serves({"host": "127.0.0.1", "port": 4002}))
        self.assertFalse(ibgw.serves({"host": "127.0.0.1", "port": 7497}))   # TWS, not IB Gateway
        self.assertFalse(ibgw.serves({"host": "10.0.0.5", "port": 4001}))    # another machine
        self.assertEqual((ibgw.mode_of_port(4001), ibgw.mode_of_port("4002"),
                          ibgw.mode_of_port(None)), ("live", "paper", None))
        self.assertEqual(self.row()["ib"], {"mode": "live", "pending": False})

    def test_start_before_the_login_waits_for_it(self):
        with mock.patch.object(gateway_ctl, "missing", return_value=[]), \
                mock.patch.object(gateway_ctl, "start") as start, \
                mock.patch.object(ibgw, "control") as control:
            msg = webapp.gateway_action(self.ws, self.gid, "start")
            self.assertIn("log in", msg.lower())
            start.assert_not_called()
            control.assert_not_called()                      # IB Gateway runs already
            self.assertEqual(Path(ibgw.pending()["dir"]), self.dir)
            self.assertTrue(self.row()["ib"]["pending"])
            # not logged in yet: nothing happens
            self.assertIsNone(webapp.ibkr_after_login(lambda r: self.ws))
            start.assert_not_called()
            # logged in: it starts, once
            self.ib.update(api_up=True, api_mode="live")
            start.return_value = "started ibkr_live (pid 1), port 5660"
            self.assertIn("started ibkr_live", webapp.ibkr_after_login(lambda r: self.ws))
            start.assert_called_once()
            self.assertIsNone(ibgw.pending())
            self.assertIsNone(webapp.ibkr_after_login(lambda r: self.ws))

    def test_a_stopped_ib_gateway_is_started_for_it(self):
        self.ib["service"] = "inactive"
        with mock.patch.object(gateway_ctl, "missing", return_value=[]), \
                mock.patch.object(ibgw, "control") as control:
            self.assertIn("IB Gateway started", webapp.gateway_action(self.ws, self.gid, "start"))
            control.assert_called_once_with("start")

    def test_logged_in_it_starts_at_once(self):
        self.ib.update(api_up=True, api_mode="live")
        with mock.patch.object(gateway_ctl, "start", return_value="started it") as start:
            webapp.gateway_action(self.ws, self.gid, "start")
            start.assert_called_once()
        self.assertIsNone(ibgw.pending())

    def test_the_other_mode_is_refused(self):
        self.ib["mode"] = "paper"
        with self.assertRaisesRegex(ActionError, "switch it to live"):
            webapp.gateway_action(self.ws, self.gid, "start")
        self.assertIsNone(ibgw.pending())

    def test_stop_cancels_the_wait_and_never_logs_out(self):
        with mock.patch.object(gateway_ctl, "missing", return_value=[]):
            webapp.gateway_action(self.ws, self.gid, "start")
        with mock.patch.object(ibgw, "control") as control:
            self.assertIn("will not start", webapp.gateway_action(self.ws, self.gid, "stop"))
            control.assert_not_called()
        self.assertIsNone(ibgw.pending())

    def test_a_new_ibkr_gateway_is_set_up_on_it(self):
        f = webactions.gateway_form(self.ws, "", "ibkr")
        vals = {x["key"]: x["value"] for x in f["fields"]}
        self.assertEqual((vals["network"], vals["host"], vals["port"]), ("live", "127.0.0.1", "4001"))


if __name__ == "__main__":
    import unittest
    unittest.main()
