"""The account's NAV over the UTC day, net of transfers (gateways.nav_day)."""
import tempfile
import unittest
from pathlib import Path

from atjte.gateways import nav_day as ND

DAY = 1_800_000_000 // 86400 * 86400


def body(nav):
    return {"accounts": [{"account": "main", "equity": nav, "equity_ccy": "USD"}]}


class NavDayTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.now = DAY + 10
        self.rows = []
        self.nav = ND.NavDay(self.dir, lambda a, since: [r for r in self.rows if r["timestamp"] >= since],
                             rates=lambda a: {"EUR": 1.08}, clock=lambda: self.now)

    def test_transfers_are_taken_out_of_the_nav_change(self):
        d = self.nav.annotate(body(100_000.0))["accounts"][0]["nav_day"]
        self.assertTrue(d["midnight"])
        self.assertEqual((d["nav0"], d["pnl"]), (100_000.0, 0.0))
        # 1,000 EUR in (1,080 USD), 500 USDC out; a trade is not a flow
        self.rows += [
            {"id": "1", "type": "transfer", "direction": "in", "amount": 1000, "currency": "EUR",
             "timestamp": (DAY + 3600) * 1000},
            {"id": "2", "type": "transfer", "direction": "out", "amount": 500, "currency": "USDC",
             "timestamp": (DAY + 7200) * 1000},
            {"id": "3", "type": "trade", "direction": "in", "amount": 9, "currency": "USDC",
             "timestamp": (DAY + 7300) * 1000},
            {"id": "0", "type": "transfer", "direction": "in", "amount": 7, "currency": "USDC",
             "timestamp": (DAY - 60) * 1000},                       # yesterday's
        ]
        self.now = DAY + 8000
        d = self.nav.annotate(body(100_700.0))["accounts"][0]["nav_day"]
        self.assertAlmostEqual(d["flows_net"], 1080 - 500)
        self.assertAlmostEqual(d["pnl"], 700 - 580)                 # +120 of trading
        self.assertEqual([f["id"] for f in d["flows"]], ["1", "2"])
        # a restart keeps the day's opening NAV and its flows
        again = ND.NavDay(self.dir, lambda a, s: [], clock=lambda: self.now)
        d2 = again.annotate(body(100_700.0))["accounts"][0]["nav_day"]
        self.assertEqual(d2["nav0"], 100_000.0)
        self.assertAlmostEqual(d2["pnl"], 120.0)

    def test_a_new_day_starts_again_and_a_late_start_says_so(self):
        self.now = DAY + 5 * 3600
        d = self.nav.annotate(body(50.0))["accounts"][0]["nav_day"]
        self.assertFalse(d["midnight"])
        self.now = DAY + 86400 + 15
        d = self.nav.annotate(body(60.0))["accounts"][0]["nav_day"]
        self.assertTrue(d["midnight"])
        self.assertEqual((d["nav0"], d["pnl"]), (60.0, 0.0))

    def test_each_closed_day_is_kept_with_its_midnight_nav(self):
        self.nav.annotate(body(100_000.0))                       # 00:00:10, day 1
        # a 1,000 USDC deposit late in the day, read only at the roll
        self.rows.append({"id": "9", "type": "transfer", "direction": "in", "amount": 1000,
                          "currency": "USDC", "timestamp": (DAY + 86000) * 1000})
        self.now = DAY + 86400 + 20                              # day 2's first snapshot
        acc = self.nav.annotate(body(101_300.0))["accounts"][0]
        h = acc["nav_history"]
        self.assertEqual(len(h), 1)
        self.assertEqual((h[0]["day"], h[0]["nav0"], h[0]["nav_close"]),
                         (ND.day_of(DAY), 100_000.0, 101_300.0))
        self.assertAlmostEqual(h[0]["flows_net"], 1000.0)
        self.assertAlmostEqual(h[0]["pnl"], 300.0)               # not the deposit
        self.assertTrue(h[0]["midnight"])
        self.assertEqual(h[0]["usd_per"], {"EUR": 1.08})        # for a page in EUR
        self.assertEqual(acc["nav_day"]["nav0"], 101_300.0)     # day 2 opens there
        # kept over a restart
        again = ND.NavDay(self.dir, lambda a, s: [], clock=lambda: self.now)
        self.assertEqual(len(again.annotate(body(101_300.0))["accounts"][0]["nav_history"]), 1)
        # off across a midnight: that day has no close, so it is not kept
        self.now = DAY + 3 * 86400 + 30
        acc = self.nav.annotate(body(99_000.0))["accounts"][0]
        self.assertEqual(len(acc["nav_history"]), 1)

    def test_the_day_rolls_at_midnight_in_the_workspace_timezone(self):
        from zoneinfo import ZoneInfo
        prague = ZoneInfo("Europe/Prague")
        self.assertEqual(ND.day_of(DAY - 1800, prague), ND.day_of(DAY + 1))   # 23:30 UTC: tomorrow
        self.assertEqual(ND.day_start(DAY + 1, prague), DAY - 3600)            # winter: UTC+1
        nav = ND.NavDay(Path(tempfile.mkdtemp()), lambda a, s: [], clock=lambda: self.now,
                        tz=prague)
        self.now = DAY - 3600 + 30                    # 00:00:30 in Prague
        d = nav.annotate(body(10.0))["accounts"][0]["nav_day"]
        self.assertTrue(d["midnight"])
        self.assertEqual((d["day"], d["tz"]), (ND.day_of(DAY), "Europe/Prague"))
        self.now = DAY + 86400 - 3600 + 30            # the next Prague midnight
        acc = nav.annotate(body(12.0))["accounts"][0]
        self.assertEqual(acc["nav_history"][0]["pnl"], 2.0)

    def test_a_failed_ledger_read_is_said_not_hidden(self):
        nav = ND.NavDay(self.dir, lambda a, s: (_ for _ in ()).throw(RuntimeError("down")),
                        clock=lambda: self.now)
        d = nav.annotate(body(10.0))["accounts"][0]["nav_day"]
        self.assertIn("down", d["flows_error"])

    def test_usd_rates_from_okx_details(self):
        info = {"data": [{"totalEq": "3", "details": [{"ccy": "EUR", "eq": "100", "eqUsd": "108"}]}]}
        self.assertAlmostEqual(ND.usd_rates(info)["EUR"], 1.08)


if __name__ == "__main__":
    unittest.main()


class OkxBillsTests(unittest.TestCase):
    def test_transfer_bills_read_by_type_and_paged(self):
        asked = []
        pages = [[{"billId": str(200 - i), "type": "1", "balChg": "-5" if i % 2 else "10",
                   "ccy": "USDC", "ts": str(1_800_000_000_000 + i)} for i in range(100)],
                 [{"billId": "50", "type": "1", "balChg": "3", "ccy": "EUR", "ts": "1800000000500"}]]

        def read(account, what, args):
            asked.append((what, dict(args["a"][0])))
            return {"code": "0", "data": pages[len(asked) - 1]}
        rows = ND.okx_ledger(read)("main", 1_800_000_000_000)
        self.assertEqual(len(rows), 101)
        self.assertEqual(asked[0], ("private_get_account_bills",
                                    {"type": "1", "begin": "1800000000000", "limit": "100"}))
        self.assertEqual(asked[1][1]["after"], "101")
        self.assertEqual((rows[1]["direction"], rows[1]["amount"]), ("out", 5.0))
        f = ND.flow_of(rows[-1], {"EUR": 1.1})
        self.assertAlmostEqual(f["usd"], 3.3)
