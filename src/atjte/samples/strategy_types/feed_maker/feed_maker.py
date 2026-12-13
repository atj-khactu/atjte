"""Feed maker: quotes around the ATJ Feed's FAIR VALUE (Single-Exchange).

The fair value is the ATJ Feed gateway's aggregate of FEED_SYMBOL (the
volume-weighted spot mid of the largest venues, ``BTC/USDC`` = the USD
aggregate over the live USDC/USD rate), read through a read-only lease on
that gateway (FEED_GATEWAY_PORT). One bid and one ask rest either side of
it, in two bands: an order that opens or adds to the position (an ENTRY)
ENTRY_BPS from it, the one that reduces the position (the EXIT) EXIT_BPS
from it; both shifted SKEW_BPS_PER_UNIT per unit held against the position
(0 = none). Flat (under 1 % of an order: dust), both sides are entries.

Nothing rests while the fair value cannot be trusted: the feed gateway is
down, its quote is older than FEED_MAX_AGE_S, or it is more than
MAX_FAIR_GAP_BPS away from the venue's own mid (a feed or a venue gone
wrong). The engine caps the position (MAX_POSITION_UNITS, the same short)
and stops entries past the day's loss limit.
"""
from __future__ import annotations

from atjte.engines.single.single_engine import PROJECT_DIR, STRATEGY_DIR
from atjte.gateways.atjfeed.client import FeedReference
from atjte.sdk.single_exchange import SingleExchangeBot, log, setting

ENTRY = float(setting("ENTRY_BPS")) / 1e4
EXIT = float(setting("EXIT_BPS")) / 1e4
SKEW = float(setting("SKEW_BPS_PER_UNIT")) / 1e4
SIZE = float(setting("ORDER_SIZE_UNITS"))
FEED_PORT = int(setting("FEED_GATEWAY_PORT"))
FEED_SYMBOL = str(setting("FEED_SYMBOL")).strip()
FEED_MAX_AGE_S = float(setting("FEED_MAX_AGE_S"))
MAX_GAP = float(setting("MAX_FAIR_GAP_BPS")) / 1e4
#: "maker": post-only (the venue refuses an order that would cross: maker fee on
#: every fill); "taker": plain limits at the same prices (one that crosses the
#: book fills at once, at the taker fee; the rest rest as a maker's would)
ORDER_TYPE = str(setting("ORDER_TYPE") or "maker").strip().lower()
if ORDER_TYPE not in ("maker", "taker"):
    raise RuntimeError(f"ORDER_TYPE {ORDER_TYPE!r}: 'maker' or 'taker'")
POST_ONLY = ORDER_TYPE == "maker"
#: a position under this counts as flat (dust a venue leaves behind)
FLAT = SIZE * 0.01


class FeedMakerBot(SingleExchangeBot):

    def startup(self) -> None:
        super().startup()
        self.ref = FeedReference(FEED_SYMBOL, port=FEED_PORT,
                                 client=f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}",
                                 on_quote=self._wake.set, log=log)
        self.ref.connect()
        log(f"fair value: the ATJ Feed's {FEED_SYMBOL} on port {FEED_PORT} "
            f"(stale after {FEED_MAX_AGE_S:g} s)")

    def teardown(self) -> None:
        try:
            super().teardown()
        finally:
            ref = getattr(self, "ref", None)
            if ref is not None:
                ref.disconnect()

    def fair(self):
        """The feed's fair value skewed against the position, or None."""
        ref = getattr(self, "ref", None)
        if ref is None:
            return None
        px = ref.price(FEED_MAX_AGE_S)
        if px is None:
            why = ref.problem(FEED_MAX_AGE_S)
            if " old " in why:      # its age changes every turn: logged once as stale
                why = f"the feed's {FEED_SYMBOL} quote is stale (> {FEED_MAX_AGE_S:g} s)"
            self.log_once("fair", f"not quoting: {why}")
            return None
        mid = self.mid()
        if mid is not None and abs(px / mid - 1.0) > MAX_GAP:
            self.log_once("fair", f"not quoting: the fair value is more than "
                                  f"{MAX_GAP * 1e4:g} bps from the venue's mid "
                                  f"(state: fair_vs_venue_bps)")
            return None
        self.log_once("fair", "fair value live: quoting")
        return px * (1.0 - SKEW * self.position())

    def price_age_s(self):
        """How old the feed's fair value is (the engine logs it with each
        order op, as src_age_ms in orders.jsonl)."""
        ref = getattr(self, "ref", None)
        return ref.age_s() if ref is not None else None

    def quotes(self):
        fair = self.fair()
        if fair is None:
            return []
        pos = self.position()
        buy_exit, sell_exit = pos < -FLAT, pos > FLAT     # the side that reduces it
        return [self.quote("buy", fair * (1.0 - (EXIT if buy_exit else ENTRY)), SIZE,
                           purpose="exit" if buy_exit else "entry", post_only=POST_ONLY),
                self.quote("sell", fair * (1.0 + (EXIT if sell_exit else ENTRY)), SIZE,
                           purpose="exit" if sell_exit else "entry", post_only=POST_ONLY)]

    def state(self):
        ref = getattr(self, "ref", None)
        st = ref.status() if ref is not None else {}
        mid = self.mid()
        fair = st.get("price")
        return {"fair": fair, "fair_age_s": st.get("age_s"), "feed_markets": st.get("n_used"),
                "feed_problem": st.get("problem"),
                "fair_vs_venue_bps": (fair / mid - 1.0) * 1e4 if fair and mid else None,
                "order_type": ORDER_TYPE, "entry_bps": ENTRY * 1e4, "exit_bps": EXIT * 1e4, "position": self.position()}
