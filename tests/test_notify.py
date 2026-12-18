"""The notification engine (atjte.notify): which channels an alert reaches,
what each request carries, retries, dedupe and the log — no network."""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from atjte import notify as N

SECRETS = ("pagerduty_routing_key = pd-routing-0123456789\n"
           "pushover_app_token = po-app-0123456789\n"
           "pushover_user_key = po-user-0123456789\n"
           "ntfy_topic = atj-alerts-x7\n"
           "telegram_bot_token = 123456:tg-token-abcdef\n"
           "telegram_chat_id = 4242\n")


class NotifyCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        (root / "env").mkdir()
        (root / "env" / ".env").write_text(SECRETS, encoding="utf-8")
        self.ws = SimpleNamespace(root=root, env_file=root / "env" / ".env")
        self.calls: list = []
        self.status = 200
        self._p = mock.patch.object(N, "post", self.fake_post)
        self._p.start()
        self._s = mock.patch.object(N.time, "sleep", lambda _s: None)
        self._s.start()
        N._sent.clear()

    def tearDown(self):
        self._p.stop()
        self._s.stop()
        self._td.cleanup()

    def fake_post(self, url, body, headers):
        self.calls.append((url, body, headers))
        return self.status, "{}"

    def on(self, **levels):
        cfg = N.default_config()
        for c, lv in levels.items():
            cfg["channels"][c].update(on=True, level=lv)
        N.save_config(self.ws, cfg)


class ConfigTest(NotifyCase):
    def test_defaults_and_state_never_carry_a_value(self):
        st = N.channel_state(self.ws)
        self.assertFalse(st["pagerduty"]["on"])
        self.assertTrue(st["pushover"]["ready"])
        self.assertNotIn("po-app-0123456789", json.dumps(st))

    def test_missing_credentials_are_named(self):
        self.ws.env_file.write_text("pushover_app_token = x\n", encoding="utf-8")
        self.assertEqual(N.channel_state(self.ws)["pushover"]["missing"], ["pushover_user_key"])
        self.assertTrue(N.channel_state(self.ws)["ntfy"]["missing"] == ["ntfy_topic"])


class DeliverTest(NotifyCase):
    def test_levels_pick_the_channels(self):
        self.on(pagerduty="critical", pushover="warning")
        out = N.deliver(self.ws, "warning", "t", "x")
        self.assertEqual(out, {"pushover": "ok"})
        out = N.deliver(self.ws, "critical", "t", "x")
        self.assertEqual(out, {"pagerduty": "ok", "pushover": "ok"})
        self.assertEqual(N.deliver(self.ws, "info", "t", "x"), {})

    def test_pagerduty_trigger_and_resolve_share_the_key(self):
        self.on(pagerduty="critical")
        N.deliver(self.ws, "critical", "RISK HALT", "drawdown", key="k1", source="gw")
        N.deliver(self.ws, "info", "lifted", "x", key="k1", resolve=True)
        trig, res = (json.loads(c[1]) for c in self.calls)
        self.assertEqual(trig["event_action"], "trigger")
        self.assertEqual(trig["payload"]["severity"], "critical")
        self.assertEqual(res["event_action"], "resolve")
        self.assertEqual(trig["dedup_key"], res["dedup_key"])

    def test_pushover_critical_is_an_emergency(self):
        self.on(pushover="warning")
        N.deliver(self.ws, "critical", "t", "x")
        form = urllib.parse.parse_qs(self.calls[0][1].decode())
        self.assertEqual(form["priority"], ["2"])
        self.assertIn("retry", form)

    def test_ntfy_and_telegram(self):
        self.on(ntfy="info", telegram="info")
        N.deliver(self.ws, "warning", "Halt", "x")
        urls = [c[0] for c in self.calls]
        self.assertIn("https://ntfy.sh/atj-alerts-x7", urls)
        self.assertTrue(any(u.startswith("https://api.telegram.org/bot123456:") for u in urls))
        ntfy = next(c for c in self.calls if "ntfy" in c[0])
        self.assertEqual(ntfy[2]["Priority"], "4")

    def test_a_bad_key_is_not_retried_and_never_logged(self):
        self.on(pushover="info")
        self.status = 401
        out = N.deliver(self.ws, "critical", "t", "x")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("HTTP 401", out["pushover"])
        log = (N.folder(self.ws) / N.LOG_NAME).read_text(encoding="utf-8")
        self.assertNotIn("po-app-0123456789", log)

    def test_a_server_error_is_retried(self):
        self.on(pushover="info")
        self.status = 503
        N.deliver(self.ws, "critical", "t", "x")
        self.assertEqual(len(self.calls), N.RETRIES)

    def test_a_test_send_goes_to_one_channel_even_when_off(self):
        out = N.deliver(self.ws, "info", "test", "x", only="telegram")
        self.assertEqual(out, {"telegram": "ok"})

    def test_recent_lists_what_was_sent(self):
        self.on(pushover="info")
        N.deliver(self.ws, "warning", "one", "x")
        self.assertEqual(N.recent(self.ws)[-1]["title"], "one")


class SendTest(NotifyCase):
    def test_a_repeated_key_is_one_alert(self):
        self.on(pushover="info")
        for _ in range(3):
            N.send("critical", "t", "x", key="same", ws=self.ws, wait=True)
        self.assertEqual(len(self.calls), 1)

    def test_send_never_raises(self):
        with mock.patch.object(N, "deliver", side_effect=RuntimeError("boom")):
            self.assertIsNone(N.send("critical", "t", "x", ws=self.ws, wait=True))


if __name__ == "__main__":
    unittest.main()
