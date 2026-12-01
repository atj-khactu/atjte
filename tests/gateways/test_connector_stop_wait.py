"""GatewayConnector's wait for its gateway honours a stop (2026-12-01): a
gateway that refuses the lease (an unknown account) kept the bot waiting,
and the panel's Stop hung behind it for minutes.

Run: python atjte/tests/gateways/test_connector_stop_wait.py (or pytest).
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atjte.clients.gateway import base as B  # noqa: E402


class _Refusing:
    host, port, reason = "127.0.0.1", 5650, "gateway refused: unknown account 'eur'"

    def __init__(self):
        self.tries = 0

    def start(self, wait_s=0.0):
        self.tries += 1
        return False


class StopWaitTest(unittest.TestCase):
    def _conn(self):
        c = B.GatewayConnector.__new__(B.GatewayConnector)
        c.gateway = _Refusing()
        c.attach_timeout_s = 0
        c.venue_label = "OKX"
        c._log = lambda _m: None
        return c

    def test_a_stop_ends_the_wait(self):
        c = self._conn()
        answers = iter([None, None, "stop signal (stop.signal)"])
        c.stop_wait = lambda: next(answers)
        with mock.patch.object(B.time, "time", side_effect=lambda: 0.0):
            with self.assertRaisesRegex(B.GatewayWaitStopped, "stop signal"):
                c._attach()
        self.assertEqual(c.gateway.tries, 3)

    def test_without_a_hook_it_still_times_out(self):
        c = self._conn()
        c.attach_timeout_s = 10
        clock = iter([0.0, 0.0, 11.0])
        with mock.patch.object(B.time, "time", side_effect=lambda: next(clock)):
            with self.assertRaises(B.GatewayDown):
                c._attach()


if __name__ == "__main__":
    unittest.main()
