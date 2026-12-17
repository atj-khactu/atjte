"""OKX through the CCXT gateway, offline: the folder (passphrase required,
swaps only), the account check at start (one-way position mode, a margin
account mode), the account-wide cancel-all-after's 10..120 s range, the
feed's OKX framing (the ``orders`` subscribe ack confirms the fills stream),
the margin block, and the bot's connector over a real loopback socket.

    .venv\\Scripts\\python.exe atjte\\tests\\gateways\\test_okx_gateway.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ccxt_gateway import (  # noqa: E402
    ConnectorCase, FakeConnector, FakeCcxtUpstream, FakeFeed,
)

from atjte.clients.gateway.ccxt_gateway import CcxtGatewayClient  # noqa: E402
from atjte.clients.okx import OkxClient, okx_margin_block  # noqa: E402
from atjte.engines.arb.venue_feed import PRIVATE, PUBLIC, VenueFeed  # noqa: E402
from atjte.gateways.ccxt import config as CFG  # noqa: E402
from atjte.gateways.ccxt import upstream as U  # noqa: E402

XAU = "XAU/USDT:USDT"
#: XAU-USDT-SWAP as CCXT loaded it from OKX's public API, 2026-11-20
XAU_MARKET = {"symbol": XAU, "id": "XAU-USDT-SWAP", "base": "XAU", "quote": "USDT",
              "settle": "USDT", "type": "swap", "spot": False, "swap": True,
              "contract": True, "linear": True, "contractSize": 0.001, "active": True,
              "precision": {"amount": 1.0, "price": 0.1},
              "limits": {"amount": {"min": 1.0, "max": 1e8},
                         "leverage": {"min": 1.0, "max": 100.0}},
              "info": {"ctVal": "0.001", "instFamily": "XAU-USDT"}}

#: OKX's GET /api/v5/account/balance, single-currency margin (acctLv 2): the
#: account-level imr / mmr / adjEq are empty there, the currency row carries them
OKX_BALANCE = {
    "free": {"USDT": 4000.0}, "used": {"USDT": 1000.0}, "total": {"USDT": 5000.0},
    "info": {"code": "0", "data": [{
        "totalEq": "5012.5", "adjEq": "", "imr": "", "mmr": "", "upl": "",
        "details": [
            {"ccy": "BTC", "eq": "0.01", "availEq": "0.01"},
            {"ccy": "USDT", "eq": "5010.0", "cashBal": "5000.0", "availEq": "3900.0",
             "availBal": "4000.0", "imr": "1100.0", "mmr": "220.0", "upl": "10.0"}]}]}}


class OkxConfigTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"ATJTE_GATEWAYS_DIR": self._td.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def test_scaffold_takes_the_swaps_and_needs_the_passphrase(self):
        d = CFG.scaffold("okx_main", "okx")
        raw = json.loads((d / "gateway.json").read_text(encoding="utf-8"))
        self.assertEqual((raw["exchange"], raw["default_type"]), ("okx", "swap"))
        ex = (d / "gateway.env.example").read_text(encoding="utf-8")
        lines = ex.splitlines()
        for name in ("okx_key =", "okx_secret =", "okx_password ="):
            self.assertIn(name, lines)              # uncommented: all three needed
        self.assertEqual(CFG.load("okx_main").missing,
                         ["okx_key", "okx_secret", "okx_password"])
        (d / "gateway.env").write_text("okx_key = K\nokx_secret = S\n", encoding="utf-8")
        cfg = CFG.load("okx_main")
        self.assertFalse(cfg.complete)
        self.assertEqual(cfg.missing, ["okx_password"])
        (d / "gateway.env").write_text("okx_key = K\nokx_secret = S\nokx_password = P\n"
                                       "ccxt_gateway_token = TT\n", encoding="utf-8")
        cfg = CFG.load("okx_main")
        self.assertTrue(cfg.complete)
        self.assertEqual(cfg.account_creds()["main"]["password"], "P")
        text = json.dumps(cfg.status())
        for secret in ("K", "S", "P", "TT"):
            self.assertNotIn(f'"{secret}"', text)

    def test_coinbase_still_needs_no_passphrase(self):
        CFG.scaffold("cb", "coinbase")
        self.assertEqual(CFG.load("cb").missing, ["coinbase_key", "coinbase_secret"])

    def test_atjte_gateway_new_venue_okx(self):
        from atjte.gateways.ccxt import daemon
        from atjte.gateways.fix.gateway import _other_venue
        self.assertEqual(_other_venue(["--new", "okx1", "--venue", "okx"]), "ccxt")
        self.assertEqual(_other_venue(["--venue=okx"]), "ccxt")
        with mock.patch("builtins.print"):
            self.assertEqual(daemon.main(["--new", "okx1", "--venue", "okx"]), 0)
        self.assertEqual(CFG.load("okx1").exchange, "okx")


class OkxRegionTest(unittest.TestCase):
    """OKX's entities each have their own API host, and a key exists only on
    its own (2026-11-20: an EEA key — 50119 "API key doesn't exist" on
    www.okx.com and us.okx.com, known on eea.okx.com). The gateway's
    ``region`` picks the host for REST and both websockets."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"ATJTE_GATEWAYS_DIR": self._td.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    def _set(self, name, **raw_update):
        d = CFG.scaffold(name, "okx")
        p = d / "gateway.json"
        raw = json.loads(p.read_text(encoding="utf-8"))
        raw.update(raw_update)
        p.write_text(json.dumps(raw), encoding="utf-8")
        return d

    def test_the_region_picks_the_host(self):
        from atjte import venues as V
        self.assertEqual(CFG.load(str(self._set("g1"))).hostname, "www.okx.com")
        cfg = CFG.load(str(self._set("e1", region="eea")))
        self.assertEqual((cfg.region, cfg.hostname), ("eea", "eea.okx.com"))
        self.assertEqual(cfg.status()["host"], "eea.okx.com")
        self.assertEqual(CFG.load(str(self._set("u1", region="US"))).hostname, "us.okx.com")
        self.assertEqual(V.okx_ws_hosts("eea.okx.com"), ("wseea.okx.com", "wseeapap.okx.com"))
        with self.assertRaises(CFG.ConfigError):
            CFG.load(str(self._set("x1", region="asia")))

    def test_region_is_okx_only(self):
        d = CFG.scaffold("cb", "coinbase")
        p = d / "gateway.json"
        raw = json.loads(p.read_text(encoding="utf-8"))
        raw["region"] = "eea"
        p.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(CFG.ConfigError):
            CFG.load("cb")
        raw.pop("region")
        p.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(CFG.load("cb").hostname, "")

    def test_the_rest_client_and_the_feeds_get_the_host(self):
        from atjte.clients.okx import OkxClient
        c = OkxClient(api_key="k", api_secret="s", password="p",
                      extra={"hostname": "eea.okx.com"})
        c.connect(markets={XAU: XAU_MARKET}, currencies={})
        self.assertEqual(c.exchange.hostname, "eea.okx.com")
        self.assertTrue(c.exchange.implode_hostname(c.exchange.urls["api"]["rest"])
                        .startswith("https://eea.okx.com"))
        feeds = []

        def feed_factory(*a, **kw):
            f = FakeFeed(*a, **kw)
            feeds.append(f)
            return f

        up = U.CcxtUpstream("okx", {"main": {"apiKey": "k", "secret": "s", "password": "p"}},
                            hostname="eea.okx.com", feed_factory=feed_factory,
                            client_factory=lambda ex, creds, nonce: FakeConnector())
        up.set_handlers(on_ticker=lambda *a: None, on_fill=lambda *a: None,
                        on_order=lambda *a: None, on_event=lambda *a: None)
        self.addCleanup(up.stop)
        up.open_stream("main", XAU)
        self.assertEqual(feeds[0].kw["extra"], {"hostname": "eea.okx.com"})

    def test_the_feeds_websockets_follow_the_host(self):
        from atjte.engines.arb import venue_feed as VF
        cls = VF._ws_class("okx", lambda *a: None)
        x = cls({"hostname": "eea.okx.com"}, PRIVATE)
        self.assertEqual(x.urls["api"]["ws"], "wss://wseea.okx.com:443/ws/v5")
        self.assertEqual(x.urls["test"]["ws"], "wss://wseeapap.okx.com:443/ws/v5")
        self.assertEqual(cls({}, PUBLIC).urls["api"]["ws"], "wss://ws.okx.com:443/ws/v5")
        f = VenueFeed("okx", XAU, "k", "s", password="p", extra={"hostname": "us.okx.com"})
        self.assertEqual(f._new_exchange(PUBLIC).urls["api"]["ws"],
                         "wss://wsus.okx.com:443/ws/v5")

    def test_the_feeds_load_markets_without_the_private_currency_list(self):
        """An EEA account on www.okx.com is refused GET /api/v5/asset/currencies
        (50067), which CCXT calls first in load_markets when keys are set:
        the feed's client never asks for it (2026-12-16)."""
        import asyncio
        from atjte.engines.arb import venue_feed as VF
        x = VF._ws_class("okx", lambda *a: None)(
            {"apiKey": "k", "secret": "s", "password": "p", "hostname": "www.okx.com"}, PRIVATE)
        self.assertIs(x.has["fetchCurrencies"], False)
        calls = []

        async def no_currencies(*a, **k):
            calls.append("currencies")
            raise AssertionError("the private currency list was asked for")

        async def markets(*a, **k):
            return []
        x.fetch_currencies, x.fetch_markets = no_currencies, markets

        async def run():
            try:
                await x.load_markets()
            finally:
                await x.close()
        asyncio.run(run())
        self.assertEqual(calls, [])

    def test_an_okx_amend_carries_no_post_only_flag(self):
        """OKX refuses ``amend-order`` with postOnly (60012 "Illegal
        request"); its post-only order stays post-only through an amend.
        Kraken's amend still carries it (2026-12-16)."""
        from atjte.engines.arb.venue_feed import VenueFeed
        sent = []

        class Ex:
            def edit_order_ws(self, *a):
                sent.append(a[-1])
                return {"id": a[0]}

        for venue, want in (("okx", {}), ("kraken", {"postOnly": True})):
            f = VenueFeed(venue, "XAU/USD:USD-310502", "k", "s", password="p")
            with mock.patch.object(f, "_run_private", lambda fn, *a, **k: fn(Ex())):
                f.amend_order("1", "sell", 3644.8, amount=100, post_only=True)
            self.assertEqual(sent[-1], want, venue)

    def test_a_refusal_at_start_says_what_to_change(self):
        from atjte.gateways.ccxt.daemon import key_hint
        self.assertIn("region", key_hint("okx", 'okx {"msg":"API key doesn\'t exist",'
                                                '"code":"50119"}'))
        self.assertIn("IP whitelist", key_hint("okx", '{"msg":"...","code":"50110"}'))
        self.assertEqual(key_hint("coinbase", '"50119"'), "")


class OkxAccountCheckTest(unittest.TestCase):
    def test_one_way_and_a_margin_mode_pass(self):
        for lv in ("2", "3", "4"):
            U.check_okx_account("main", {"posMode": "net_mode", "acctLv": lv})

    def test_long_short_mode_is_refused_naming_the_setting(self):
        with self.assertRaises(U.AccountSetupError) as cm:
            U.check_okx_account("main", {"posMode": "long_short_mode", "acctLv": "2"})
        self.assertIn("One-way", str(cm.exception))

    def test_spot_mode_is_refused(self):
        with self.assertRaises(U.AccountSetupError) as cm:
            U.check_okx_account("sub1", {"posMode": "net_mode", "acctLv": "1"})
        self.assertIn("sub1", str(cm.exception))


class _OkxX:
    def __init__(self, config):
        self.has = {"cancelAllOrdersAfter": True}
        self.markets = {XAU: XAU_MARKET}
        self.currencies = {}
        self.calls = []
        self._config = config

    def private_get_account_config(self):
        self.calls.append(("account_config",))
        return {"code": "0", "data": [dict(self._config)]}

    def cancel_all_orders_after(self, ms):
        self.calls.append(("cancel_all_orders_after", ms))


class OkxUpstreamTest(unittest.TestCase):
    def make(self, config=None):
        conns = []

        def client_factory(ex, creds, nonce):
            c = FakeConnector()
            c.exchange = _OkxX(config or {"posMode": "net_mode", "acctLv": "2"})
            conns.append(c)
            return c

        up = U.CcxtUpstream("okx", {"main": {"apiKey": "k", "secret": "s",
                                             "password": "p"}},
                            feed_factory=FakeFeed, client_factory=client_factory)
        up.set_handlers(on_ticker=lambda *a: None, on_fill=lambda *a: None,
                        on_order=lambda *a: None, on_event=lambda *a: None)
        self.addCleanup(up.stop)
        return up, conns

    def test_swaps_only_and_the_account_is_checked_at_start(self):
        up, conns = self.make()
        self.assertEqual(up._options["fetchMarkets"], {"types": ["swap", "futures", "spot"]})
        up.start()
        self.assertEqual(conns[0].exchange.calls, [])            # the public instance
        self.assertEqual(conns[1].exchange.calls, [("account_config",)])

    def test_a_hedge_mode_account_stops_the_start(self):
        up, _ = self.make({"posMode": "long_short_mode", "acctLv": "2"})
        with self.assertRaises(U.AccountSetupError):
            up.start()

    def test_the_cancel_all_timer_stays_in_okxs_range(self):
        up, conns = self.make()
        up.start()
        up.open_stream("main", XAU)
        x = conns[1].exchange
        self.assertTrue(up.supports_account_dms("main"))
        now_ms = time.time() * 1000
        up.schedule_cancel("main", int(now_ms + 3_000))          # 3 s -> 10 s
        up.schedule_cancel("main", int(now_ms + 60_500))         # as the gateway arms it
        up.schedule_cancel("main", int(now_ms + 900_000))        # 900 s -> 120 s
        up.schedule_cancel("main", None)                         # disarm
        got = [c[1] for c in x.calls if c[0] == "cancel_all_orders_after"]
        self.assertEqual(got[0], 10_000)
        self.assertIn(got[1], (59_000, 60_000))
        self.assertEqual(got[2:], [120_000, 0])

    def test_the_feed_gets_the_passphrase(self):
        up, _ = self.make()
        up.start()
        up.open_stream("main", XAU)
        self.assertEqual(up._feed("main", XAU).kw["password"], "p")


class OkxFeedFramingTest(unittest.TestCase):
    """OKX's websocket framing (docs-v5, WebSocket): the subscribe ack is
    ``{"event": "subscribe", "arg": {...}}``, data is ``{"arg": {...},
    "data": [...]}``, an error ``{"event": "error", "code", "msg"}``. CCXT's
    ``watch_my_trades`` reads the private ``orders`` channel and resolves only
    on a fill, so the ack is what confirms the stream of a quiet account."""

    ACK = {"event": "subscribe", "arg": {"channel": "orders", "instType": "SWAP"},
           "connId": "a4d3ae55"}

    def _feed(self, keys=True):
        return (VenueFeed("okx", XAU, "k", "s", password="p") if keys
                else VenueFeed("okx", XAU))

    def test_orders_and_amends_go_on_the_socket(self):
        f = self._feed()
        self.assertTrue(f.supports_ws_orders)
        self.assertTrue(f.supports_ws_amend)
        self.assertFalse(f.supports_dead_man)      # the REST timer is the backstop
        self.assertFalse(self._feed(keys=False).supports_ws_orders)
        self.assertEqual(f.fills_subscription_symbol, XAU)

    def test_the_orders_ack_confirms_the_fills_stream(self):
        f = self._feed()
        f._on_ws_message(PRIVATE, self.ACK)
        self.assertEqual(f._private_state, "subscribed")
        self.assertIn("acked", f._private_reason)

    def test_an_orders_frame_confirms_too(self):
        f = self._feed()
        f._on_ws_message(PRIVATE, {"arg": {"channel": "orders", "instType": "SWAP"},
                                   "data": [{"instId": "XAU-USDT-SWAP", "fillSz": "0"}]})
        self.assertEqual(f._private_state, "subscribed")

    def test_other_channels_and_the_public_socket_do_not(self):
        f = self._feed()
        f._on_ws_message(PUBLIC, self.ACK)
        f._on_ws_message(PRIVATE, {"event": "subscribe",
                                   "arg": {"channel": "positions", "instType": "SWAP"}})
        f._on_ws_message(PRIVATE, {"event": "login", "code": "0", "msg": ""})
        self.assertNotEqual(f._private_state, "subscribed")

    def test_an_error_marks_the_private_stream_with_okxs_text(self):
        f = self._feed()
        f._on_ws_message(PRIVATE, {"event": "error", "code": "60009",
                                   "msg": "Login failed."})
        self.assertEqual(f._private_state, "error")
        self.assertIn("Login failed.", f.private_error)


class OkxWsClientTest(unittest.TestCase):
    """CCXT 4.5.85's OKX client as the feed builds it (measured live
    2026-11-20): port 443, OKX's ``notice`` never reaches CCXT's error
    handler, the markets loaded before ``watch_ticker``."""

    def _x(self, seen):
        import ccxt.pro as ccxtpro  # noqa: F401
        from atjte.engines.arb import venue_feed as VF
        return VF._ws_class("okx", lambda tag, m: seen.append((tag, m)))({}, PUBLIC)

    def test_port_443(self):
        x = self._x([])
        self.assertIn(":443/", x.urls["api"]["ws"])
        self.assertNotIn("8443", x.urls["api"]["ws"])
        self.assertNotIn("8443", x.urls["test"]["ws"])

    def test_a_websocket_fills_fee_is_a_positive_cost(self):
        """OKX's ``fillFee`` is negative when charged; CCXT's websocket
        parser passed it through, so a charged maker fee read as a rebate
        (OKX gold, 2026-11-23). A rebate (positive ``fillFee``) is a
        negative cost."""
        x = self._x([])
        info = {"fillTime": "1795396487368", "tradeId": "1877430", "fillPx": "3617.8",
                "fillSz": "379", "fillFee": "-0.27422924", "fillFeeCcy": "USD",
                "execType": "M"}
        order = {"info": info, "id": "41", "symbol": "XAU/USD:USD-310502",
                 "side": "buy", "type": "limit"}
        t = x.order_to_trade(order)
        self.assertAlmostEqual(t["fee"]["cost"], 0.27422924)
        self.assertEqual(t["takerOrMaker"], "maker")
        rebate = x.order_to_trade(dict(order, info=dict(info, fillFee="0.01")))
        self.assertAlmostEqual(rebate["fee"]["cost"], -0.01)
        zero = x.order_to_trade(dict(order, info=dict(info, fillFee="0")))
        self.assertEqual(zero["fee"]["cost"], 0.0)

    def test_a_notice_is_tapped_but_never_an_error(self):
        import ccxt.pro as ccxtpro
        seen = []
        x = self._x(seen)
        notice = {"event": "notice", "code": "64010", "msg": "port 8443 retires"}
        with mock.patch.object(ccxtpro.okx, "handle_message",
                               side_effect=AssertionError("reached CCXT")):
            self.assertIsNone(x.handle_message(object(), notice))
        self.assertEqual(seen, [(PUBLIC, notice)])

    def test_watch_ticker_loads_the_markets_first(self):
        import asyncio
        import ccxt.pro as ccxtpro
        x = self._x([])
        order = []

        async def load_markets(*_a, **_k):
            order.append("load")
            x.markets = {}

        async def watch(self_, symbol, params={}):  # noqa: B006
            order.append("watch")
            return {"symbol": symbol}

        x.load_markets = load_markets
        with mock.patch.object(ccxtpro.okx, "watch_ticker", watch):
            asyncio.run(x.watch_ticker(XAU))
            asyncio.run(x.watch_ticker(XAU))
        self.assertEqual(order, ["load", "watch", "watch"])


class OkxFundingTest(unittest.TestCase):
    """OKX's ticker channel carries no funding: the feed watches the
    ``funding-rate`` channel and puts the rate, PER HOUR (the engine's and
    the panel's unit), into every ticker's ``info`` — what a gateway relays
    to its bots. Shapes from OKX's live socket, 2026-11-20."""

    LIVE = {"fundingRate": 6.9156088335e-06, "nextFundingRate": None,
            "fundingTimestamp": 1795190400000, "nextFundingTimestamp": 1795219200000,
            "interval": "8h"}

    def test_an_8h_rate_becomes_per_hour(self):
        from atjte.engines.arb.venue_feed import okx_funding_info
        info = okx_funding_info(self.LIVE)
        self.assertAlmostEqual(info["fundingRate"], 6.9156088335e-06 / 8)
        self.assertEqual(info["okxFundingIntervalH"], 8.0)
        self.assertEqual(info["nextFundingTime"], 1795190400000)
        self.assertNotIn("nextFundingRate", info)
        self.assertEqual(okx_funding_info({**self.LIVE, "interval": "4h",
                                           "nextFundingRate": 4e-5})["nextFundingRate"],
                         1e-5)
        self.assertIsNone(okx_funding_info({"fundingRate": None}))
        self.assertEqual(okx_funding_info({"fundingRate": 8e-5})["okxFundingIntervalH"], 8.0)

    def test_the_relayed_ticker_carries_it_to_the_bot(self):
        from atjte.engines.arb.venue_feed import okx_funding_info, ticker_from_ccxt
        raw = {"symbol": XAU, "bid": 3567.1, "ask": 3567.2, "timestamp": 1,
               "info": {"instId": "XAU-USDT-SWAP"}}
        merged = {**raw, "info": {**raw["info"], **okx_funding_info(self.LIVE)}}
        _tick, extra = ticker_from_ccxt("okx", XAU, merged)
        self.assertAlmostEqual(extra["funding_rate"], 6.9156088335e-06 / 8)
        self.assertEqual(extra["next_funding_time_ms"], 1795190400000)
        _tick, bare = ticker_from_ccxt("okx", XAU, raw)
        self.assertIsNone(bare["funding_rate"])

    def test_a_zero_live_rate_takes_the_last_settled_one(self):
        """The X-Perp's current period reads 0 until it settles (2026-11-20:
        0 all day; settled +0.0120 % at 08:00 UTC)."""
        from atjte.engines.arb.venue_feed import okx_funding_info
        xperp = {"fundingRate": 0.0, "interval": "8h", "fundingTimestamp": 1795190400000,
                 "info": {"fundingRate": "0.0000000000000000",
                          "settFundingRate": "0.0001203966498810"}}
        info = okx_funding_info(xperp)
        self.assertAlmostEqual(info["fundingRate"], 0.000120396649881 / 8)
        self.assertTrue(info["okxFundingFromSettled"])
        # a live rate is used as it is, settled or not
        swap = {**self.LIVE, "info": {"settFundingRate": "0.0009"}}
        self.assertAlmostEqual(okx_funding_info(swap)["fundingRate"], 6.9156088335e-06 / 8)
        self.assertFalse(okx_funding_info(swap)["okxFundingFromSettled"])

    def test_funding_payments_are_a_routed_read(self):
        from atjte.clients.gateway.ccxt_gateway import ROUTED
        from atjte.gateways.ccxt.gateway import READ_WHAT
        self.assertIn("fetch_funding_history", READ_WHAT)
        self.assertIn("fetch_funding_history", ROUTED)
        # the rates' history: public, routed, served by the public instance
        self.assertIn("fetch_funding_rate_history", READ_WHAT)
        self.assertIn("fetch_funding_rate_history", ROUTED)
        self.assertIn("fetch_funding_rate_history", U.PUBLIC_READS)


class FundingRatesHistoryTest(unittest.TestCase):
    """engines.arb.funding_rates: the last 7 days of settled rates, per
    hour. OKX X-Perp, 2026-11-20: 21 periods of 8 h, the newest +0.0120 %."""

    NOW = 1795176000000          # 2026-11-20 12:00 UTC

    def rows(self, rates, step_h=8):
        last = 1795161600000     # 2026-11-20 08:00 UTC
        return [{"timestamp": last - i * step_h * 3_600_000, "fundingRate": r}
                for i, r in enumerate(rates)]

    def test_the_week_per_hour(self):
        from atjte.engines.arb import funding_rates as FR
        rates = [0.00012, 0.00018, 0.0, -0.000032] + [0.0001] * 30
        b = FR.summarize(self.rows(rates), self.NOW)
        self.assertEqual(b["interval_h"], 8.0)
        self.assertEqual(b["n"], 21)                    # 7 days of 8 h periods
        self.assertAlmostEqual(b["last_h"], 0.00012 / 8)
        self.assertAlmostEqual(b["min_h"], -0.000032 / 8)
        self.assertAlmostEqual(b["max_h"], 0.00018 / 8)
        self.assertLess(b["rates"][0][0], b["rates"][-1][0])   # oldest first
        self.assertIsNone(FR.summarize([], self.NOW))
        hourly = FR.summarize(self.rows([1e-5] * 200, step_h=1), self.NOW)
        self.assertEqual(hourly["interval_h"], 1.0)
        self.assertAlmostEqual(hourly["avg_h"], 1e-5)

    def test_poll_reads_through_the_venue_and_keeps_the_last_on_failure(self):
        from types import SimpleNamespace
        from atjte.engines.arb import funding_rates as FR
        calls, logs = [], []

        class X:
            has = {"fetchFundingRateHistory": True}
            fail = False

            def fetch_funding_rate_history(self, symbol, limit=None):
                calls.append((symbol, limit))
                if self.fail:
                    raise RuntimeError("down")
                return FundingRatesHistoryTest.rows(None, [0.0001] * 5)

        x = X()
        bot = SimpleNamespace(is_perp=True, venue=SimpleNamespace(exchange=x))
        FR.poll(bot, self.NOW / 1000, "XAU/USD:USD-310502", lambda k, m: logs.append(m))
        self.assertEqual(bot.funding_hist["n"], 5)
        FR.poll(bot, self.NOW / 1000 + 10, "XAU/USD:USD-310502", lambda k, m: None)
        self.assertEqual(len(calls), 1)                 # not due yet
        x.fail = True
        FR.poll(bot, self.NOW / 1000 + FR.POLL_S + 1, "S", lambda k, m: logs.append(m))
        self.assertEqual(bot.funding_hist["n"], 5)      # the last block stays
        self.assertIn("not read", logs[-1])
        spot = SimpleNamespace(is_perp=False, venue=SimpleNamespace(exchange=x))
        FR.poll(spot, self.NOW / 1000, "S", lambda k, m: None)
        self.assertFalse(hasattr(spot, "funding_hist"))


class OkxMarginBlockTest(unittest.TestCase):
    def test_the_settlement_currencys_row(self):
        m = okx_margin_block(OKX_BALANCE, "USDT")
        self.assertEqual(m["availableMargin"], 3900.0)           # availEq, not free
        self.assertEqual(m["marginEquity"], 5010.0)
        self.assertEqual(m["portfolioValue"], 5012.5)
        self.assertEqual(m["initialMargin"], 1100.0)
        self.assertEqual(m["maintenanceMargin"], 220.0)
        self.assertEqual(m["totalUnrealized"], 10.0)
        self.assertEqual(m["balanceValue"], 5000.0)

    def test_falls_back_to_availbal_then_ccxts_unified_balance(self):
        bal = json.loads(json.dumps(OKX_BALANCE))
        row = bal["info"]["data"][0]["details"][1]
        row["availEq"] = ""
        self.assertEqual(okx_margin_block(bal, "USDT")["availableMargin"], 4000.0)
        bare = {"free": {"USDC": 70.0}, "used": {"USDC": 30.0}, "total": {"USDC": 100.0},
                "info": {"data": [{"details": []}]}}
        m = okx_margin_block(bare, "USDC")
        self.assertEqual((m["availableMargin"], m["initialMargin"], m["marginEquity"]),
                         (70.0, 30.0, 100.0))


class OkxUsdSettledTest(unittest.TestCase):
    """The EEA X-Perp (``XAU/USD:USD-310502``) is USD-settled in the market
    list and settles in USDC for an EEA account (its account instruments,
    2026-11-20): its margin is the USDC row."""

    def test_a_usd_contract_reads_the_usdc_row(self):
        bal = {"free": {"USDC": 5000.0}, "used": {"USDC": 0.0}, "total": {"USDC": 5000.0},
               "info": {"data": [{"totalEq": "5000.4", "details": [
                   {"ccy": "USDC", "eq": "5000.0", "availEq": "4990.0", "imr": "10.0",
                    "mmr": "2.0", "cashBal": "5000.0"}]}]}}
        m = okx_margin_block(bal, "USD")
        self.assertEqual((m["currency"], m["availableMargin"], m["initialMargin"]),
                         ("USDC", 4990.0, 10.0))
        bare = {"free": {"USDT": 70.0}, "total": {"USDT": 100.0}, "used": {"USDT": 30.0},
                "info": {"data": [{"details": []}]}}
        self.assertEqual(okx_margin_block(bare, "USD")["availableMargin"], 70.0)

    def test_the_account_snapshot_reads_futures_too(self):
        from atjte.gateways.ccxt import gateway as G
        gw = G.CcxtGateway(FakeCcxtUpstream(exchange_id="okx", accounts=("main",)),
                           port=0, token="t")
        self.assertEqual(gw._account_also("fetch_positions"),
                         [{"kw": {"params": {"type": "future"}}}])
        self.assertEqual(gw._account_also("fetch_balance"), [])
        # 2026-12-01: spot orders (USDC/EUR) are a read of their own too
        self.assertEqual(gw._account_also("fetch_open_orders"),
                         [{"kw": {"params": {"type": "future"}}},
                          {"kw": {"params": {"type": "spot"}}}])
        cb = G.CcxtGateway(FakeCcxtUpstream(exchange_id="coinbase", accounts=("main",)),
                           port=0, token="t")
        self.assertEqual(cb._account_also("fetch_positions"), [])


class _OkxUpstream(FakeCcxtUpstream):
    def read(self, account, what, args):
        if what == "fetch_balance":
            self.reads.append((account, what, args))
            return json.loads(json.dumps(OKX_BALANCE))
        return super().read(account, what, args)

    def markets(self, symbol=""):
        return {"markets": {XAU: XAU_MARKET}, "currencies": {}}


class OkxConnectorTest(ConnectorCase):
    EXCHANGE = "okx"
    SYMBOL = XAU

    def _gateway(self):
        # the OKX-shaped venue side in place of the generic fake
        self.up = _OkxUpstream(**self.UP_KW)
        return super()._gateway()

    def test_the_okx_connector_reads_its_margin_through_the_gateway(self):
        self.assertIsInstance(self.conn, OkxClient)
        self.assertIsInstance(self.conn, CcxtGatewayClient)
        self.conn.quote_currency = "USDT"
        self.assertEqual(self.conn.flex_account()["availableMargin"], 3900.0)
        self.assertEqual(self.conn.get_margin().used, 1100.0)
        self.assertEqual(self.conn.exchange.market(XAU)["contractSize"], 0.001)


if __name__ == "__main__":
    unittest.main(verbosity=2)
