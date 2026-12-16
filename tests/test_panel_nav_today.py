"""The strategy list's TODAY: the account's NAV change (data.nav_today), on
the gateway's own day, in the timezone it keeps that day in."""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS

from atjte.panel import data

# 2026-12-15 23:30 UTC = 2026-12-16 00:30 in Prague
T = 1797377400.0


def gw(day, tz=None):
    nd = {"day": day, "pnl": 12.5, "currency": "USD", "since": T - 60, "midnight": True}
    if tz:
        nd["tz"] = tz
    return NS(accounts_doc={"accounts": [{"account": "main", "nav_day": nd}]})


class NavTodayTests(unittest.TestCase):
    def test_the_gateways_day_in_its_own_timezone(self):
        s = NS(account="main")
        self.assertEqual(data.nav_today(s, gw("2026-12-16", "Europe/Prague"), T)["pnl"], 12.5)
        self.assertIsNone(data.nav_today(s, gw("2026-12-15", "Europe/Prague"), T))
        self.assertEqual(data.nav_today(s, gw("2026-12-15"), T)["pnl"], 12.5)     # no tz: UTC
        self.assertIsNone(data.nav_today(s, None, T))


if __name__ == "__main__":
    unittest.main()
