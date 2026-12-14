"""BOLLINGER strategy — quotes off the rolling mean ± kσ of the spread.

One of the three strategies this template ships: a
``atjte.engines.arb.arb_bot.CrossExchangeEngine`` subclass that supplies ONLY the quoting logic.
Everything else (websocket fills, immediate MT5 hedging, amend-chasing,
margin / funding gates, reconcile, session gate, risk limits, blackouts,
state persistence, teardown) is the shared engine, and it works the same
whether the crypto leg is a SPOT market or a PERPETUAL. It reads THIS
folder's ``strategy_settings.py`` and keeps its state files
(``bot_state.json``, ``position_state.json``, ``spread_1s.json``,
``stop.signal``, ``logs/``) here.

The spread (crypto mid − MT5 mid, USD per base unit) is summarised by a
**Bollinger over the last ``BB_PERIOD_MIN`` minutes** (population sigma):

- **Long side**: one post-only BUY of up to ``ORDER_SIZE_UNITS`` rests at
  spread = mean − ``BB_STD_MULT``·sigma (the lower band); its exit, one
  reduce-only SELL clip of up to ``ORDER_SIZE_UNITS``, rests at mean +
  ``BB_EXIT_STD_MULT``·sigma. When a clip fills the next goes up within a
  fast pass, until the long is gone. ``MAX_POSITION_UNITS`` caps the long.
- **Short side** (``BB_SHORT``): the mirror — SELL at mean + ``BB_STD_MULT``·
  sigma, buy back (reduce-only) at mean − ``BB_EXIT_STD_MULT``·sigma, capped
  by ``MAX_SHORT_UNITS``. On a PERPETUAL the short side is outright, so the
  cap is whatever margin allows; on SPOT it can only sell the base
  inventory, so keep ``MAX_SHORT_UNITS`` at or below
  ``BASE_INVENTORY_UNITS`` (0 = long-only).
- **Zero rule** (``BB_ZERO_RULE``): "buy only below 0 / sell only above 0" —
  the rule a spot bot needs when the venue structurally trades at a
  discount. Off by default: quote around the mean wherever it sits.
- **Ladders**: this type is the two single bands. The σ-LADDERS are the
  Bollinger ladder type (``bollinger_ladder_bot``, 2026-11-26), which runs
  this same class. A file written before the split may still set
  ``BB_ENTRY_LADDER`` / ``BB_EXIT_LADDER``: it keeps running them unchanged
  (the panel shows that strategy as a Bollinger ladder).
- Band levels re-price every fast pass, so the resting quotes chase the
  bands through the same amend machinery and ops token bucket.
- **Submission** (``BASIS_TRIGGER``, engine feature): when on, orders are
  not parked at the bands 24/5 — a quote is submitted only while the
  rolling ``BASIS_WINDOW_S`` average of the side-aware basis (buy: perp bid
  − MT5 bid; sell: perp ask − MT5 ask) is at/through its band level, and it
  is pulled once the average retreats ``BASIS_RELEASE`` back inside.

Band inputs, in preference order:

1. **1 s spread samples**: the ENGINE samples the live spread once a
   second and persists ``spread_1s.json`` (the engine, every strategy; atomic
   rewrite every ~10 s, reloaded at startup so the window survives a
   restart — ``SAMPLES_KEEP_S`` below sizes it to the band window). Once a
   full window of fresh samples exists (``BB_PERIOD_MIN`` × 60 of them),
   the bands are the mean/σ of the newest window's worth.
2. **1-min closes** while the 1 s series is still being sampled: maintained
   in-process from the live spread and **backfilled at startup** from
   the venue's 1m candles x MT5 M1 rates, so the bands are live
   immediately instead of warming up for ``BB_PERIOD_MIN`` minutes.

Either way, samples/closes that have aged out of the window (plus grace) are
ignored. The grace is sized ABOVE the ~1 h daily MT5 maintenance break
but far below the weekend gap, after which the window rebuilds from live
samples rather than mixing Friday's prices into Monday's bands — unless
``BB_BRIDGE_GAPS``: the window is then counted in TRADED time, a gap in the
data (a weekend, the daily break; up to ``BB_BRIDGE_MAX_GAP_H``) does not
age it, and Monday's bands start from Friday's last window.

``BB_BACKFILL_SOURCE = 'databento'``: the startup backfill of the venue
leg's 1-min closes comes from a Databento gateway's free 1 m MID bars
(``BB_DATABENTO_PORT``, the market's CME symbol or ``BB_DATABENTO_SYMBOL``;
never a paid fetch), never the venue gateway's candles. With the engine's
``SPREAD_SPIKE_MAX`` set, a backfilled close that far from its neighbours'
median is left out.

Shares the position and the MT5 hedge book (``MT5_MAGIC``) with every
sibling under ``strategies/``: **run ONE bot at a time** — the engine refuses
to start while any strategy folder's heartbeat is fresh.

    python -m atjte bot <project>/strategies/bollinger_bot
"""

from __future__ import annotations

import math
import sys
import time
from collections import deque
from pathlib import Path
from typing import Optional

# The strategy folder is bound by whoever imports this module
# (atjte.runtime.run_strategy: its folder first on sys.path, so
# ``strategy_settings`` is that strategy's file; the engine loads the
# project's project_settings.py by path from there).
from atjte.engines.common.grid_model import (                                   # noqa: E402
    DesiredOrder, bollinger_ladder_orders, bollinger_short_ladder_orders,
    bollinger_two_sided, clamp_exit_levels,
)
from atjte.engines.arb import arb_bot as _engine                              # noqa: E402
from atjte.engines.common.spread_filter import bridged_cutoff, drop_spikes      # noqa: E402
from atjte.engines.arb.arb_bot import (                                      # noqa: E402
    POS_EPS, SYMBOL_MT5, SYMBOL_VENUE, UNIT_LABEL, CrossExchangeEngine, _log,
)
import strategy_settings as _S                                      # noqa: E402
from strategy_settings import (                                     # noqa: E402
    BB_PERIOD_MIN, MAX_POSITION_UNITS, ORDER_SIZE_UNITS,
)

# The single bands. A Bollinger LADDER file names no band (its ladders
# replace both), so they are optional here: 1σ when unset, never read while
# both ladders are set.
BB_STD_MULT = float(getattr(_S, "BB_STD_MULT", 1.0))
BB_EXIT_STD_MULT = float(getattr(_S, "BB_EXIT_STD_MULT", 1.0))

# The σ-ladders: the Bollinger ladder type's (bollinger_ladder_bot); a
# bands file written before the split may set them too, and keeps running
# them. [(cum_fraction_of_cap, σ_mult), ...]
# with fractions strictly rising to 1.0 — see grid_model.bollinger_ladder_orders.
BB_ENTRY_LADDER = getattr(_S, "BB_ENTRY_LADDER", None)
BB_EXIT_LADDER = getattr(_S, "BB_EXIT_LADDER", None)

# Short side: on by default for a perp (it can be short outright); its cap
# defaults to the long cap. Zero rule: off by default (spot-only constraint).
BB_SHORT = bool(getattr(_S, "BB_SHORT", True))
MAX_SHORT_UNITS = getattr(_S, "MAX_SHORT_UNITS", None)
MAX_SHORT_EFFECTIVE = MAX_POSITION_UNITS if MAX_SHORT_UNITS is None else MAX_SHORT_UNITS
BB_ZERO_RULE = bool(getattr(_S, "BB_ZERO_RULE", False))
# Under the zero rule, a band of this width around 0 (spread points; 0 =
# off) where BOTH sides may enter: a buy while its level is below +band, a
# sell while above -band (2026-12-10, USDC/EUR: 0.0003 = 3 pips).
BB_ZERO_BAND = getattr(_S, "BB_ZERO_BAND", 0.0) or 0.0
if not isinstance(BB_ZERO_BAND, (int, float)) or BB_ZERO_BAND < 0:
    raise RuntimeError(f"BB_ZERO_BAND must be a spread distance >= 0 -- got {BB_ZERO_BAND!r}")
BB_ZERO_BAND = float(BB_ZERO_BAND)
# Exits within this distance of 0 (spread points; None = off): a sell exit
# never below -limit, a buy exit never above +limit -- a band further out is
# quoted at the limit (grid_model.clamp_exit_levels). USDC/EUR: 0.0003 = 3 pips.
BB_EXIT_ZERO_LIMIT = getattr(_S, "BB_EXIT_ZERO_LIMIT", None)
if BB_EXIT_ZERO_LIMIT is not None:
    if not isinstance(BB_EXIT_ZERO_LIMIT, (int, float)) or BB_EXIT_ZERO_LIMIT < 0:
        raise RuntimeError(f"BB_EXIT_ZERO_LIMIT must be None or a spread distance >= 0 "
                           f"-- got {BB_EXIT_ZERO_LIMIT!r}")
# A floor under sigma (spread points; None / 0 = off). A quiet window gives a
# tiny sigma and bands that hug the mean: a thin venue's round trip then
# cannot clear its costs (2026-11-16, QO: an exit 1 sigma away was cents).
# Below the floor the bands are drawn at the floor: at 0.35, a 1 sigma band
# sits at least 0.35 from the mean, a 2 sigma band at least 0.70.
BB_MIN_STD = getattr(_S, "BB_MIN_STD", None)


def _check_ladder(name: str, ladder, negative: bool = False) -> None:
    """``negative`` (the EXIT ladder, 2026-12-02): a slice may exit BEFORE
    the mean - a long's deep slice sold back at mean - 1 sigma - so its
    sigma_mult may be below 0 (:func:`_check_exits_beyond_entries` keeps it
    on the profit side of its entry)."""
    ok = (isinstance(ladder, (list, tuple)) and len(ladder) >= 1
          and all(isinstance(s, (list, tuple)) and len(s) == 2
                  and isinstance(s[0], (int, float)) and 0.0 < s[0] <= 1.0
                  and isinstance(s[1], (int, float)) and (negative or s[1] >= 0.0)
                  for s in ladder))
    if ok:
        fracs = [s[0] for s in ladder]
        ok = (all(b > a for a, b in zip(fracs, fracs[1:]))
              and abs(fracs[-1] - 1.0) < 1e-9)
    if not ok:
        raise RuntimeError(
            f"{name} must be [(fraction, sigma_mult), ...] with fractions "
            f"strictly rising to 1.0 and sigma_mult >= 0"
            + (" (an exit's may be negative)" if negative else "") + f" — got {ladder!r}")


def _check_exits_beyond_entries(entry, exits) -> None:
    """Every exit slice must take profit on the entry slice it unwinds: a
    long bought at mean - e sigma is sold at mean + x sigma only with
    x > -e (shorts mirror it). The entry slice is the one whose range holds
    the exit slice's top fraction."""
    for frac, x in exits:
        e = next((m for f, m in entry if frac <= f + 1e-9), entry[-1][1])
        if not x > -e:
            raise RuntimeError(
                f"BB_EXIT_LADDER slice ({frac:g}, {x:g}) exits at mean {x:+g} sigma but its "
                f"entry is at mean -{e:g} sigma: the exit must be above the entry "
                f"(sigma_mult > {-e:g})")


if BB_ENTRY_LADDER is not None or BB_EXIT_LADDER is not None:
    if MAX_POSITION_UNITS is None or (BB_SHORT and MAX_SHORT_EFFECTIVE is None):
        raise RuntimeError("BB_ENTRY_LADDER/BB_EXIT_LADDER size their slices "
                           "as fractions of the caps — set MAX_POSITION_UNITS "
                           "(and MAX_SHORT_UNITS when BB_SHORT)")
    for _nm, _lad in (("BB_ENTRY_LADDER", BB_ENTRY_LADDER),
                      ("BB_EXIT_LADDER", BB_EXIT_LADDER)):
        if _lad is not None:
            _check_ladder(_nm, _lad, negative=_nm == "BB_EXIT_LADDER")
    if BB_EXIT_LADDER is not None:
        _check_exits_beyond_entries(BB_ENTRY_LADDER or [(1.0, BB_STD_MULT)],
                                    BB_EXIT_LADDER)

def _laddered() -> bool:
    """A ladder replaces the single bands (read at call time: tests patch)."""
    return BB_ENTRY_LADDER is not None or BB_EXIT_LADDER is not None

BAR_GRACE_MIN = 90   # samples/closes older than BB_PERIOD_MIN + this many
                     # minutes no longer count toward the bands. Must exceed
                     # the ~64 min daily MT5 maintenance break yet stay
                     # far below the weekend gap

SAMPLES_PER_WINDOW = BB_PERIOD_MIN * 60   # full band window in 1 s samples

# Traded-time window: a gap in the data longer than BRIDGE_GAP_S (the market
# closed, a feed outage) does not count toward the window's age; a single
# gap longer than BB_BRIDGE_MAX_GAP_H still restarts it.
BB_BRIDGE_GAPS = bool(getattr(_S, "BB_BRIDGE_GAPS", False))
BB_BRIDGE_MAX_GAP_H = float(getattr(_S, "BB_BRIDGE_MAX_GAP_H", 96.0) or 96.0)
BRIDGE_GAP_S = 300.0
# Where the startup backfill's venue closes come from: None = the venue
# gateway's candles (history_closes); 'databento' = a Databento gateway's
# free 1 m mid bars only (no paid fetch, no venue fallback)
BB_BACKFILL_SOURCE = (str(getattr(_S, "BB_BACKFILL_SOURCE", None) or "").strip().lower()
                      or None)
if BB_BACKFILL_SOURCE not in (None, "databento"):
    raise RuntimeError(f"BB_BACKFILL_SOURCE must be None or 'databento', "
                       f"not {BB_BACKFILL_SOURCE!r}")
BB_DATABENTO_PORT = int(getattr(_S, "BB_DATABENTO_PORT", 5670) or 5670)
BB_DATABENTO_SYMBOL = getattr(_S, "BB_DATABENTO_SYMBOL", None)


class BollingerBot(CrossExchangeEngine):
    STRATEGY_KEY = "bollinger"
    STRATEGY_LABEL = "Bollinger MM bot"
    #: spot and futures are separate types (2026-12-01): a spot pair runs
    #: bollinger_ladder_spot
    MARKET_ONLY = "futures"
    MARKET_ALT_TYPE = "bollinger_ladder_spot"
    # what SIZE_UNIT = 'contracts' multiplies by the contract size
    SIZE_SETTINGS = ("ORDER_SIZE_UNITS", "MAX_POSITION_UNITS", "MAX_SHORT_UNITS")

    def _size_module(self):
        # this module's, also for a subclass defined elsewhere (the fair-basis
        # Bollinger): its own module holds none of the sizes, so contracts
        # were never converted and 5 contracts quoted as 5 oz
        return sys.modules[__name__]

    def _sizes_derived(self) -> None:
        global MAX_SHORT_EFFECTIVE
        MAX_SHORT_EFFECTIVE = (MAX_POSITION_UNITS if MAX_SHORT_UNITS is None
                               else MAX_SHORT_UNITS)
    # the engine's 1 s spread sampler (which owns spread_1s.json) must keep
    # the full band window + grace for _bands
    SAMPLES_KEEP_S = (BB_PERIOD_MIN + BAR_GRACE_MIN) * 60.0 + 300.0

    # ── the band window's reach ──────────────────────────────────────────────
    def _cutoff(self, series, now: Optional[float] = None) -> float:
        """The oldest timestamp of ``series`` (``(ts, ...)`` rows, oldest
        first) that still counts toward the bands: the window + grace of
        wall-clock time, or of TRADED time with ``BB_BRIDGE_GAPS`` (walked
        at most once a second per series: the fast pass asks every pass)."""
        now = time.time() if now is None else now
        span = (BB_PERIOD_MIN + BAR_GRACE_MIN) * 60.0
        if not BB_BRIDGE_GAPS:
            return now - span
        key = (int(now), len(series), series[-1][0] if series else None)
        cache = self.__dict__.setdefault("_cutoff_cache", {})
        hit = cache.get(id(series))
        if hit is not None and hit[0] == key:
            return hit[1]
        c = bridged_cutoff((p[0] for p in reversed(series)), now, span,
                           BRIDGE_GAP_S, BB_BRIDGE_MAX_GAP_H * 3600.0)
        cache[id(series)] = (key, c)
        return c

    def _samples_keep_cutoff(self, now: float, stamps_newest_first) -> float:
        # with BB_BRIDGE_GAPS spread_1s.json keeps Friday's window over the
        # weekend: pruned by traded time, not the clock
        if not BB_BRIDGE_GAPS:
            return super()._samples_keep_cutoff(now, stamps_newest_first)
        return bridged_cutoff(stamps_newest_first, now, self.SAMPLES_KEEP_S,
                              BRIDGE_GAP_S, BB_BRIDGE_MAX_GAP_H * 3600.0)

    def __init__(self) -> None:
        super().__init__()
        # 1-min spread closes [minute_ts, close], oldest first. Sized with
        # head-room so the freshness cut, not deque eviction, defines the
        # band window; maxlen also sets the backfill depth. The last entry
        # is the forming minute's provisional close, updated every fast pass.
        self._bars: deque[list[float]] = deque(
            maxlen=BB_PERIOD_MIN + BAR_GRACE_MIN + 60)
        # (the 1 s spread samples — the primary band input once a full
        # window of them exists — live in the ENGINE: self._samples)
        self.bb_mean: Optional[float] = None
        self.bb_std: Optional[float] = None
        self.bb_std_raw: Optional[float] = None   # sigma before the BB_MIN_STD floor
        self.bb_source: Optional[str] = None   # '1s' | '1m' | None (warm-up)

    # ── startup ──────────────────────────────────────────────────────────────
    def _banner(self) -> None:
        super()._banner()
        cap = "uncapped" if MAX_POSITION_UNITS is None else f"long cap {MAX_POSITION_UNITS:g} {UNIT_LABEL}"
        scap = ("" if not BB_SHORT else
                (", short uncapped" if MAX_SHORT_EFFECTIVE is None
                 else f", short cap {MAX_SHORT_EFFECTIVE:g} {UNIT_LABEL}"))
        rule = (("spot zero rule ON (buy below 0 / sell above 0 only)" if not BB_ZERO_BAND
                 else f"spot zero rule ON (buy below +{BB_ZERO_BAND:g} / sell above "
                      f"-{BB_ZERO_BAND:g}: both sides within {BB_ZERO_BAND:g} of 0)")
                if BB_ZERO_RULE
                else "quoting around the mean wherever it sits (no zero rule)")
        if BB_ENTRY_LADDER is not None or BB_EXIT_LADDER is not None:
            ent = " + ".join(f"{f:.0%} at mean∓{m:g}s"
                             for f, m in (BB_ENTRY_LADDER or [(1.0, BB_STD_MULT)]))
            exi = " + ".join(f"{f:.0%} at mean±{m:g}s"
                             for f, m in (BB_EXIT_LADDER or [(1.0, BB_EXIT_STD_MULT)]))
            _log(f"bands: {BB_PERIOD_MIN} min of 1 s spread samples "
                 f"({SAMPLES_PER_WINDOW} needed; 1-min closes until then) — "
                 f"LADDER ({cap}{scap}): entries {ent}, exits {exi} (top slice "
                 f"first), {ORDER_SIZE_UNITS:g} {UNIT_LABEL} clip at a time; {rule}")
        else:
            _log(f"bands: {BB_PERIOD_MIN} min of 1 s spread samples "
                 f"({SAMPLES_PER_WINDOW} needed; 1-min closes until then) — long: buy "
                 f"{ORDER_SIZE_UNITS:g} {UNIT_LABEL} at mean - {BB_STD_MULT:g}*sigma, exit at mean + "
                 f"{BB_EXIT_STD_MULT:g}*sigma"
                 + (f"; short: sell at mean + {BB_STD_MULT:g}*sigma, cover at mean - "
                    f"{BB_EXIT_STD_MULT:g}*sigma" if BB_SHORT else "; short side off")
                 + f" ({cap}{scap}); {rule}")
        if BB_EXIT_ZERO_LIMIT is not None:
            _log(f"exits: a sell exit never below -{float(BB_EXIT_ZERO_LIMIT):g}, a buy exit "
                 f"never above +{float(BB_EXIT_ZERO_LIMIT):g} (BB_EXIT_ZERO_LIMIT) -- a band "
                 f"further out is quoted at the limit")
        if BB_MIN_STD:
            _log(f"bands: sigma floored at {float(BB_MIN_STD):g} (BB_MIN_STD) — a quieter "
                 f"window's bands sit no closer to the mean than that per sigma")

    def startup(self) -> None:
        super().startup()           # single-bot guard first; engine reloads
        self._backfill_bars()       # the persisted 1 s samples itself

    def _clip_units(self) -> float:
        return ORDER_SIZE_UNITS        # entry AND exit clip

    # ── 1-min close series ───────────────────────────────────────────────────
    def _backfill_bars(self) -> None:
        """Seed the close series from history through the GATEWAYS (the
        exchange's 1 m candles x the MT5 M1 rates, :meth:`history_closes`,
        minute-open timestamps intersected) so the bands are live at startup.
        Best-effort: a leg its gateway serves no history for leaves the bot
        warming up from live samples instead (~BB_PERIOD_MIN minutes)."""
        try:
            now = time.time()
            # bridged: reach back over a closed market for the last window
            since = now - self._bars.maxlen * 60.0 \
                - (BB_BRIDGE_MAX_GAP_H * 3600.0 if BB_BRIDGE_GAPS else 0.0)
            if BB_BACKFILL_SOURCE == "databento":
                kr = self._databento_closes(since, now)
                xa = self.mt5_history_closes(since, now) if kr else {}
            else:
                kr, xa = self.history_closes(since, now)
            # the engine's spread: venue − HEDGE_RATIO × MT5
            merged = [(ts, kr[ts] - _engine.HEDGE_RATIO * xa[ts]) for ts in sorted(kr) if ts in xa]
            merged, dropped = drop_spikes(merged, _engine.SPREAD_SPIKE_MAX)
            for ts, close in merged[-self._bars.maxlen:]:
                self._bars.append([float(ts), close])
            live = self._bands() is not None
            _log(f"bollinger backfill: {len(merged)} one-minute spread closes"
                 + (f" from {BB_BACKFILL_SOURCE}" if BB_BACKFILL_SOURCE else "")
                 + (f", {dropped} spike(s) left out" if dropped else "")
                 + f" ({'bands live' if live else 'still warming up'})")
        except Exception as e:
            _log(f"WARNING: bollinger backfill failed ({e}) — warming up from "
                 f"live samples (~{BB_PERIOD_MIN} min)")

    def _databento_symbol(self) -> Optional[str]:
        """The venue market's CME raw symbol (``GCG7``): BB_DATABENTO_SYMBOL,
        else the IBKR market's own (IB's localSymbol, the gateway's rule)."""
        if BB_DATABENTO_SYMBOL:
            return str(BB_DATABENTO_SYMBOL)
        try:
            from atjte.gateways.ibkr.upstream import databento_symbol
            m = self.venue.exchange.market(self.venue.symbol) or {}
            return databento_symbol(m) or (m.get("info") or {}).get("localSymbol")
        except Exception:                                   # noqa: BLE001
            return None

    def _databento_closes(self, since: float, now: float) -> dict:
        """``{minute UTC: close}`` of the venue leg from the Databento gateway
        on ``BB_DATABENTO_PORT``, over a READ-ONLY lease: its free 1 m MID
        bars only (``max_cost_usd`` 0 — the gateway never buys history for
        this). Empty, said in the log, when it serves none: the bands then
        warm up from live samples — there is no venue-candle fallback."""
        sym = self._databento_symbol()
        if not sym:
            _log(f"bollinger backfill: no Databento symbol for {SYMBOL_VENUE} — set "
                 f"BB_DATABENTO_SYMBOL; warming up from live samples")
            return {}
        from atjte.clients.gateway.base import gateway_token_from_env
        from atjte.gateways.exante.quotes import DatabentoQuotes
        token = gateway_token_from_env("db_gateway_token")
        if not token:
            _log("bollinger backfill: db_gateway_token is not set in env/.env — "
                 "warming up from live samples")
            return {}
        q = DatabentoQuotes(port=BB_DATABENTO_PORT, token=token,
                            client=f"bot:{self.STRATEGY_KEY}", gateway="databento",
                            log=lambda _m: None)
        try:
            if not q.lease.start(wait_s=15.0):
                _log(f"bollinger backfill: the Databento gateway on port "
                     f"{BB_DATABENTO_PORT} did not answer — warming up from live samples")
                return {}
            rows = q.ohlcv(sym, "1m", since=int(since * 1000),
                           limit=int((now - since) // 60) + 2, max_cost_usd=0.0)
        except Exception as e:                              # noqa: BLE001
            _log(f"bollinger backfill: Databento {sym} 1 m bars failed "
                 f"({type(e).__name__}: {e}) — warming up from live samples")
            return {}
        finally:
            q.stop()
        out = {int(float(r[0]) // 1000): float(r[4])
               for r in rows if r and len(r) > 4 and r[4] is not None}
        _log(f"bollinger backfill: {len(out)} {sym} 1 m mid closes from the Databento "
             f"gateway (port {BB_DATABENTO_PORT}, free bars only)")
        return out

    def fast_pass(self, now: float, xau=None) -> None:
        # ``xau``: the MT5 tick the loop already polled (the engine's own
        # signature; without it every pass raised TypeError, 2026-11-16)
        super().fast_pass(now, xau)  # (also feeds the engine's 1 s samples)
        if self.session_open and self.spread_now is not None \
                and self.__dict__.get("sample_reject") is None:
            # (a spread the engine's sample filter leaves out is no close)
            minute = float(int(now // 60) * 60)
            if self._bars and self._bars[-1][0] == minute:
                self._bars[-1][1] = self.spread_now   # forming bar's close
            else:
                self._bars.append([minute, self.spread_now])

    def _bands(self) -> Optional[tuple[float, float]]:
        """(mean, population sigma), or None while warming up. Primary input:
        the newest ``SAMPLES_PER_WINDOW`` fresh 1 s samples, once a full
        window of them exists. Until then: the last ``BB_PERIOD_MIN`` fresh
        1-min closes, backfilled at startup. Data older than the window plus
        ``BAR_GRACE_MIN`` doesn't count."""
        cutoff = self._cutoff(self._samples)
        vals = [v for ts, v in self._samples if ts >= cutoff][-SAMPLES_PER_WINDOW:]
        if len(vals) >= SAMPLES_PER_WINDOW:
            self.bb_source = "1s"
        else:
            cutoff = self._cutoff(self._bars)
            vals = [c for ts, c in self._bars if ts >= cutoff][-BB_PERIOD_MIN:]
            if len(vals) < BB_PERIOD_MIN:
                self.bb_source = None
                self.bb_mean = self.bb_std = None
                return None
            self.bb_source = "1m"
        mean = sum(vals) / len(vals)
        std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
        self.bb_std_raw = std
        if BB_MIN_STD and std < float(BB_MIN_STD):
            std = float(BB_MIN_STD)             # the floor: bands never closer
        self.bb_mean, self.bb_std = mean, std
        return mean, std

    # ── quoting logic (the only strategy-specific part) ──────────────────────
    def _target_orders(self) -> list[DesiredOrder]:
        return clamp_exit_levels(self._band_orders(), BB_EXIT_ZERO_LIMIT)

    def _band_orders(self) -> list[DesiredOrder]:
        bands = self._bands()
        if bands is None:
            c1s, c1m = self._cutoff(self._samples), self._cutoff(self._bars)
            f1s = sum(1 for ts, _ in self._samples if ts >= c1s)
            f1m = sum(1 for ts, _ in self._bars if ts >= c1m)
            self._log_once("bb_warm",
                           f"bollinger warm-up: {f1s}/{SAMPLES_PER_WINDOW} "
                           f"fresh 1 s samples, {f1m}/{BB_PERIOD_MIN} fresh "
                           f"one-minute closes — not quoting")
            return []
        self._last_msgs.pop("bb_warm", None)
        mean, std = bands
        # pure, unit-tested sizing (grid_model) on the SIGNED perp position:
        # sizes hard-clamped to the caps so no fill can breach them
        pos = self._position_units()
        floor = max(self.amount_min, POS_EPS)
        cap_long, cap_short = MAX_POSITION_UNITS, MAX_SHORT_EFFECTIVE
        inv_caps = self._inventory_caps()
        if inv_caps is not None:
            # spot + dynamic allocation: the day's inventory split replaces
            # the fixed caps (BASE_INVENTORY_PCT, 2026-12-01)
            cap_long, cap_short = inv_caps
        if BB_ENTRY_LADDER is not None or BB_EXIT_LADDER is not None:
            out = bollinger_ladder_orders(
                max(pos, 0.0), mean, std, cap=cap_long,
                clip=ORDER_SIZE_UNITS,
                entry_ladder=BB_ENTRY_LADDER or [(1.0, BB_STD_MULT)],
                exit_ladder=BB_EXIT_LADDER or [(1.0, BB_EXIT_STD_MULT)],
                min_size=floor, zero_rule=BB_ZERO_RULE, zero_band=BB_ZERO_BAND)
            if BB_SHORT and (cap_short or 0) > 0:
                out += bollinger_short_ladder_orders(
                    max(-pos, 0.0), mean, std, cap=cap_short,
                    clip=ORDER_SIZE_UNITS,
                    entry_ladder=BB_ENTRY_LADDER or [(1.0, BB_STD_MULT)],
                    exit_ladder=BB_EXIT_LADDER or [(1.0, BB_EXIT_STD_MULT)],
                    min_size=floor, zero_rule=BB_ZERO_RULE, zero_band=BB_ZERO_BAND)
            return out
        return bollinger_two_sided(pos, mean, std, BB_STD_MULT,
                                   ORDER_SIZE_UNITS, min_size=floor,
                                   max_pos=cap_long,
                                   exit_mult=BB_EXIT_STD_MULT,
                                   short=BB_SHORT,
                                   max_short=cap_short,
                                   zero_rule=BB_ZERO_RULE, zero_band=BB_ZERO_BAND)

    # ── monitoring ───────────────────────────────────────────────────────────
    def _caps_in_force_state(self) -> dict:
        """``cap_long_units`` / ``cap_short_units``: what :meth:`_band_orders`
        sizes the ladder against - the inventory split when it is in force,
        else the fixed caps."""
        cap_long, cap_short = MAX_POSITION_UNITS, MAX_SHORT_EFFECTIVE if BB_SHORT else 0.0
        try:
            inv = self._inventory_caps()
        except Exception:                                   # noqa: BLE001
            inv = None
        if inv is not None:
            cap_long, cap_short = inv
        return {"cap_long_units": cap_long, "cap_short_units": cap_short}

    def _extra_state(self) -> dict:
        m, s = self.bb_mean, self.bb_std
        lad = _laddered()
        cutoff = self._cutoff(self._samples)
        return {"bollinger": {
            "period_min": BB_PERIOD_MIN, "std_mult": BB_STD_MULT,
            "exit_std_mult": BB_EXIT_STD_MULT,
            "short": BB_SHORT,
            "max_position_units": MAX_POSITION_UNITS,
            "max_short_units": MAX_SHORT_EFFECTIVE if BB_SHORT else 0.0,
            # the caps IN FORCE (2026-12-02): spot + dynamic allocation sizes
            # the ladder off the inventory split, not the fixed caps above -
            # the panel drew the next level off 2,700 while the bot used 41k
            **self._caps_in_force_state(),
            "zero_rule": BB_ZERO_RULE,
            "zero_band": BB_ZERO_BAND,
            "exit_zero_limit": BB_EXIT_ZERO_LIMIT,
            "pos_units_signed": round(self._position_units(), 6),
            "entry_ladder": BB_ENTRY_LADDER, "exit_ladder": BB_EXIT_LADDER,
            "source": self.bb_source,
            "bars": len(self._bars),
            "samples_1s": sum(1 for ts, _ in self._samples if ts >= cutoff),
            "samples_1s_need": SAMPLES_PER_WINDOW,
            "bridge_gaps": BB_BRIDGE_GAPS,
            "backfill_source": BB_BACKFILL_SOURCE,
            "samples_dropped": int(self.__dict__.get("samples_dropped") or 0),
            "sample_reject": self.__dict__.get("sample_reject"),
            "mean": None if m is None else round(m, 8),
            "std": None if s is None else round(s, 8),
            "std_raw": (None if getattr(self, "bb_std_raw", None) is None
                        else round(self.bb_std_raw, 8)),
            "min_std": BB_MIN_STD,
            # the single bands' levels; None on a ladder (ladder_levels)
            "entry_level": None if (m is None or lad) else round(m - BB_STD_MULT * s, 8),
            "exit_level": None if (m is None or lad) else round(m + BB_EXIT_STD_MULT * s, 8),
            "short_entry_level": None if (m is None or not BB_SHORT or lad)
            else round(m + BB_STD_MULT * s, 8),
            "short_exit_level": None if (m is None or not BB_SHORT or lad)
            else round(m - BB_EXIT_STD_MULT * s, 8),
            "ladder_levels": None if (m is None or (BB_ENTRY_LADDER is None
                                                    and BB_EXIT_LADDER is None))
            else {"entries": [[f, round(m - mm * s, 8)]
                              for f, mm in (BB_ENTRY_LADDER
                                            or [(1.0, BB_STD_MULT)])],
                  "exits": [[f, round(m + mm * s, 8)]
                            for f, mm in (BB_EXIT_LADDER
                                          or [(1.0, BB_EXIT_STD_MULT)])]},
        }}


def main() -> None:
    BollingerBot().run()


if __name__ == "__main__":
    raise SystemExit("this is the atjte library's strategy type, not a runnable copy — a "
                     "project runs its folder: python -m atjte bot <project>/strategies/bollinger_bot")
