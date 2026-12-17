"""Market Maker (Futures reference) (Single-Exchange; the oracle_maker type): a template market maker for a perp (an
OKX X-Perp or swap) quoted around a reference held to an ORACLE and moved by
a FUTURE: e.g. OKX's XAU-USD_UM_XPERP around its XAU-USD index and COMEX gold
(GCG7); silver (XAG-USD, SI), the S&P (ES), BTC (MBT), EUR (EUR-USD, 6E) the
same way, by settings only.

**The oracle** (ORACLE_SOURCE): 'okx_index', an OKX index price
(ORACLE_SYMBOL, e.g. XAU-USD: the 'Index' on the perp's page, the price it is
marked to), pushed by ORACLE_HOST's public websocket (index-tickers; the
REST index once a second while it is down), no keys; 'atj_feed', the ATJ Feed gateway's fair value of ORACLE_SYMBOL (e.g. BTC/USD) on
FEED_GATEWAY_PORT; or 'hyperliquid', a Hyperliquid perp's own oracle price
(ORACLE_SYMBOL, e.g. xyz:SP500 for a HIP-3 market, BTC on the main dex),
pushed by its public websocket (activeAssetCtx, about every 3 s; no keys and
none of the IP's request weight).

**The future** (REF_SYMBOL, from the Databento gateway): its mid, inverted
with REF_INVERT (1 / mid: a contract quoted the other way round, e.g. 6J in
USD per JPY against a USD/JPY oracle), times REF_SCALE (a contract quoted in
other units, e.g. cents) — in the oracle's units.

**The reference.** r = that price + an ADDITIVE offset: the median of
(oracle − it) over OFFSET_WINDOW_S, one sample a second while the
future ticks, taken once the samples span OFFSET_MIN_S (the future's carry
over spot, and any basis, are in it). The future moves r at once; the offset
keeps it on the oracle's level.

**Only while the future quotes.** While it cannot be used (stale for
REF_STALE_S: its daily break, the weekend; down; not ticking since a
connect; the offset measuring) nothing rests. ORACLE_BACKUP (off by
default) quotes around the oracle itself meanwhile instead.

**The centre.** The perp trades at a premium over its oracle; quoting
around r alone would have one side lifted all day. With CENTER_ON_PREMIUM the
quotes are centred on r + the median of (perp mid − r) over PREMIUM_WINDOW_S
(one sample a second); no quotes until its samples span PREMIUM_MIN_S.

**The quotes.** One bid and one ask: the side that opens or adds to the
position ENTRY_BPS from the centre, the side that reduces it EXIT_BPS from
it; both shifted SKEW_BPS_PER_UNIT per unit held, against the position.
Flat (under 1 % of an order): both are entries. ORDER_TYPE 'maker': post-
only; 'taker': plain limits at the same prices.

**Not quoting** while the oracle is stale (ORACLE_MAX_AGE_S) or unread, the
reference is more than MAX_BASIS_BPS from the oracle (the future or the
oracle gone wrong), or the centre is more than MAX_FAIR_GAP_BPS from the
venue's mid. The engine caps the position (MAX_POSITION_UNITS) and the day's
loss and volume.
"""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.request
from collections import deque
from typing import Optional

from atjte import reporting as _reporting
from atjte.engines.single.single_engine import (HISTORY_NAME, PROJECT_DIR, STRATEGY_DIR,
                                                SYMBOL_VENUE)
from atjte.sdk.single_exchange import SingleExchangeBot, log, setting

# ── settings ─────────────────────────────────────────────────────────────────
REF_HOST = str(setting("REF_GATEWAY_HOST") or "127.0.0.1").strip() or "127.0.0.1"
REF_PORT = int(setting("REF_GATEWAY_PORT"))
REF_SYMBOL = str(setting("REF_SYMBOL")).strip()
REF_STALE_S = float(setting("REF_STALE_S"))
REF_INVERT = bool(setting("REF_INVERT", False))
REF_SCALE = float(setting("REF_SCALE") or 1.0)
if not REF_SCALE > 0:
    raise RuntimeError(f"REF_SCALE {REF_SCALE}: a positive number")

ORACLE_SOURCE = str(setting("ORACLE_SOURCE") or "okx_index").strip().lower()
if ORACLE_SOURCE not in ("okx_index", "atj_feed", "hyperliquid"):
    raise RuntimeError(f"ORACLE_SOURCE {ORACLE_SOURCE!r}: 'okx_index', 'atj_feed' or "
                       f"'hyperliquid'")
ORACLE_SYMBOL = str(setting("ORACLE_SYMBOL")).strip()
ORACLE_HOST = str(setting("ORACLE_HOST") or "www.okx.com").strip()
#: the Hyperliquid websocket the 'hyperliquid' oracle is read from
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
FEED_PORT = int(setting("FEED_GATEWAY_PORT") or 5680)
ORACLE_MAX_AGE_S = float(setting("ORACLE_MAX_AGE_S"))
ORACLE_POLL_S = 1.0
ORACLE_BACKUP = bool(setting("ORACLE_BACKUP", False))
#: how far the oracle trails the future (s): each oracle print is paired
#: with the future's mid this long before it arrived, for the offset. The
#: Hyperliquid xyz:SP500 oracle follows ES ~2.9 s late (measured
#: 2026-12-16: the offset's sd 1.08 -> 0.64 points, the moves' correlation
#: 0.31 -> 0.82). The reference itself uses the future's mid NOW
ORACLE_LAG_S = max(0.0, float(setting("ORACLE_LAG_S") or 0.0))

OFFSET_WINDOW_S = float(setting("OFFSET_WINDOW_S"))
OFFSET_MIN_S = float(setting("OFFSET_MIN_S"))
CENTER_ON_PREMIUM = bool(setting("CENTER_ON_PREMIUM", True))
PREMIUM_WINDOW_S = float(setting("PREMIUM_WINDOW_S"))
PREMIUM_MIN_S = float(setting("PREMIUM_MIN_S"))

#: fixed: a bid and an ask ENTRY / EXIT bps around the centre, always.
#: bollinger: the perp's spread over the reference (mid / reference - 1) in a
#: Bollinger band of its 1-min closes; an entry only while the book is outside
#: the band: its ask below the lower band, its bid above the upper (band_orders)
QUOTE_MODE = str(setting("QUOTE_MODE") or "fixed").strip().lower()
if QUOTE_MODE not in ("fixed", "bollinger"):
    raise RuntimeError(f"QUOTE_MODE {QUOTE_MODE!r}: 'fixed' or 'bollinger'")
BB = QUOTE_MODE == "bollinger"
BB_WINDOW_MIN = int(round(float(setting("BB_WINDOW_MIN") or 60)))
BB_STD_MULT = float(setting("BB_STD_MULT") or 1.0)
BB_MIN_STD_BPS = float(setting("BB_MIN_STD_BPS") or 0.0)
BB_MIN_MINUTES = int(round(float(setting("BB_MIN_MINUTES") or 20)))
#: the entry levels, in sigma from the mean, nearest first: each level is one
#: ORDER_SIZE_UNITS lot, entered only once the levels before it are filled
BB_LEVELS = sorted(abs(float(x)) for x in (setting("BB_LEVELS") or [BB_STD_MULT]))
#: each lot exits this many sigma from where it entered, back towards the
#: mean (and past it); 0 = at the mean
BB_CAPTURE_STD = float(setting("BB_CAPTURE_STD") or 0.0)
#: on: a buy entry only at a level below 0 bps (the perp cheap to the
#: reference), a sell entry only above 0; exits are never filtered
BB_ZERO_RULE = bool(setting("BB_ZERO_RULE", False))
#: on: the next entry rests at its band level all the time (a maker bid at
#: the lower band, an ask at the upper), not only once the book has crossed
#: it (2026-12-16)
BB_ALWAYS_QUOTE = bool(setting("BB_ALWAYS_QUOTE", False))
#: close-only (exits only) from the Monday, UTC, of the week BEFORE the
#: reference future's expiry week, until REF_SYMBOL names a later contract.
#: The future expires on this Friday of its month: 2 = CME Nikkei (NIY / NKD),
#: 3 = CME S&P 500 / Nasdaq (ES / NQ); 0 = off (2026-12-17)
EXPIRY_CLOSE_ONLY_FRIDAY = int(setting("EXPIRY_CLOSE_ONLY_FRIDAY", 0) or 0)

ENTRY = float(setting("ENTRY_BPS")) / 1e4
EXIT = float(setting("EXIT_BPS")) / 1e4
SKEW = float(setting("SKEW_BPS_PER_UNIT") or 0.0) / 1e4
SIZE = float(setting("ORDER_SIZE_UNITS"))
MAX_BASIS = float(setting("MAX_BASIS_BPS")) / 1e4
MAX_GAP = float(setting("MAX_FAIR_GAP_BPS")) / 1e4
ORDER_TYPE = str(setting("ORDER_TYPE") or "maker").strip().lower()
if ORDER_TYPE not in ("maker", "taker"):
    raise RuntimeError(f"ORDER_TYPE {ORDER_TYPE!r}: 'maker' or 'taker'")
POST_ONLY = ORDER_TYPE == "maker"
#: a position under this counts as flat (dust)
FLAT = SIZE * 0.01
SAMPLE_EVERY_S = 1.0
SAVE_S = 5.0
OFFSETS_FILE = STRATEGY_DIR / "oracle_offsets.json"

_now = time.time


def _dt_utc(ts: float) -> str:
    return time.strftime("%H:%M", time.gmtime(ts))


def _median(values) -> float:
    v = sorted(values)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


class RollingMedian:
    """The median of one sample a second over *window_s*; None until the
    samples span *min_s* (then kept, and re-taken with every sample)."""

    def __init__(self, window_s: float, min_s: float) -> None:
        self.window_s, self.min_s = float(window_s), float(min_s)
        self.samples: deque = deque()
        self.value: Optional[float] = None
        self._last_t = 0.0

    def add(self, now: float, x: float) -> bool:
        if now - self._last_t < SAMPLE_EVERY_S:
            return False
        self._last_t = now
        self.samples.append((now, float(x)))
        while self.samples and self.samples[0][0] < now - self.window_s:
            self.samples.popleft()
        if self.value is not None or self.span_s() >= self.min_s:
            self.value = _median(x for _t, x in self.samples)
        return True

    def span_s(self) -> float:
        return self.samples[-1][0] - self.samples[0][0] if self.samples else 0.0

    def dump(self) -> dict:
        return {"samples": [[round(t, 3), x] for t, x in self.samples]}

    def load(self, doc, now: float) -> int:
        """Samples of a previous run still inside the window (none of a
        stale file); the value as add() would have it."""
        try:
            rows = [(float(t), float(x)) for t, x in (doc or {}).get("samples") or []]
        except (TypeError, ValueError):
            return 0
        rows = [r for r in rows if now - self.window_s <= r[0] <= now]
        self.samples = deque(sorted(rows))
        if self.samples and self.span_s() >= self.min_s:
            self.value = _median(x for _t, x in self.samples)
        return len(self.samples)


class FutureTape:
    """The future's recent prices (oracle units) by arrival time, so an
    oracle print can be paired with the future of ORACLE_LAG_S before it."""

    def __init__(self, keep_s: float) -> None:
        self.keep_s = float(keep_s)
        self.rows: deque = deque()

    def add(self, now: float, px: float) -> None:
        if not self.rows or self.rows[-1][1] != px:
            self.rows.append((now, float(px)))
        while len(self.rows) > 1 and self.rows[1][0] < now - self.keep_s:
            self.rows.popleft()

    def clear(self) -> None:
        self.rows.clear()

    def at(self, t: float) -> Optional[float]:
        """The price at *t*: the last change at or before it; None before
        the tape starts (a connect, a stale stretch: not known)."""
        if not self.rows or t < self.rows[0][0]:
            return None
        import bisect
        i = bisect.bisect_right([r[0] for r in self.rows], t) - 1
        return self.rows[i][1] if i >= 0 else None


class BandStats:
    """The perp's spread over the reference (bps), sampled once a second:

    - the band: mean +/- BB_STD_MULT sigma (population, floored at
      BB_MIN_STD_BPS) of the last BB_WINDOW_MIN one-minute closes (each
      minute's last sample; minutes from the bot's history where it kept
      none: a restart, a rebuilt gap); None under BB_MIN_MINUTES closes."""

    def __init__(self, window_min: int = 0, mult: float = 0.0, min_std: float = 0.0,
                 min_minutes: int = 0) -> None:
        self.window_min = int(window_min or BB_WINDOW_MIN)
        self.mult = float(mult or BB_STD_MULT)
        self.min_std = float(min_std if min_std else BB_MIN_STD_BPS)
        self.min_minutes = int(min_minutes or BB_MIN_MINUTES)
        self.closes: dict[int, float] = {}          # minute (epoch s) -> its last sample
        self._last_t = 0.0

    def add(self, now: float, bps: float) -> bool:
        if now - self._last_t < SAMPLE_EVERY_S:
            return False
        self._last_t = now
        self.closes[int(now // 60 * 60)] = float(bps)
        cut = int(now // 60 * 60) - (self.window_min + 5) * 60
        for m in [m for m in self.closes if m < cut]:
            del self.closes[m]
        return True

    def seed(self, minutes: dict) -> int:
        """Closes of minutes with none yet (the bot's history): how many."""
        n = 0
        for m, x in minutes.items():
            if m not in self.closes and x is not None:
                self.closes[int(m)] = float(x)
                n += 1
        return n

    def band(self, now: float) -> Optional[tuple[float, float, float, float]]:
        """``(lower, mean, upper, sigma)`` in bps over the window ending at
        *now*'s minute, or None (too few closes)."""
        return band_of(self.closes, int(now // 60 * 60), self.window_min, self.mult,
                       self.min_std, self.min_minutes)

    def dump(self) -> dict:
        return {"closes": [[m, round(x, 4)] for m, x in sorted(self.closes.items())]}

    def load(self, doc, now: float) -> int:
        try:
            rows = [(int(m), float(x)) for m, x in (doc or {}).get("closes") or []]
        except (TypeError, ValueError):
            return 0
        cut = now - (self.window_min + 5) * 60
        self.closes = {m: x for m, x in rows if cut <= m <= now}
        return len(self.closes)


def band_of(closes: dict, minute: int, window_min: int, mult: float, min_std: float,
            min_minutes: int):
    """``(lower, mean, upper, sigma)`` of the closes of the *window_min*
    minutes up to and including *minute*, or None under *min_minutes*."""
    xs = [x for m, x in closes.items() if minute - window_min * 60 < m <= minute]
    if len(xs) < max(2, min_minutes):
        return None
    mean = sum(xs) / len(xs)
    sd = max((sum((x - mean) ** 2 for x in xs) / len(xs)) ** 0.5, min_std)
    return mean - mult * sd, mean, mean + mult * sd, sd


def band_orders(bid_bps: Optional[float], ask_bps: Optional[float], band, pos: float,
                flat: float, size: float = 0.0, levels=None, capture: Optional[float] = None,
                zero_rule: Optional[bool] = None, always: Optional[bool] = None) -> list[tuple]:
    """What the band ladder wants: ``[(key, side, bps, size, purpose)]``,
    from the book's spreads over the reference now (*bid_bps*, *ask_bps*).

    Each of *levels* (sigma from the mean, nearest first) is one *size* lot.
    Long *pos* holds lots 1, 2 … in that order (the last one part-filled,
    perhaps):

    - an exit per lot held, a sell at its entry level + *capture* sigma
      (lot 1 of levels 1 / 2 with capture 2: +1 sigma; lot 2: the mean);
      capture 0: every lot at the mean;
    - the entry of the next level (the rest of a part-filled lot first): a
      buy at mean - level sigma, only while the ASK is below that level
      (*always*: at all times, resting there) and (*zero_rule*) the level is
      below 0 bps.

    Short: the mirror. Flat: the first level on both sides. No entry on the
    side opposite the position. Nothing before the band is known."""
    if band is None:
        return []
    size = float(size or SIZE)
    levels = list(levels) if levels else list(BB_LEVELS)
    capture = BB_CAPTURE_STD if capture is None else float(capture)
    zero_rule = BB_ZERO_RULE if zero_rule is None else bool(zero_rule)
    always = BB_ALWAYS_QUOTE if always is None else bool(always)
    _lo, mean, _up, sd = band
    out = []
    for sign, side, back, book in ((1, "buy", "sell", ask_bps), (-1, "sell", "buy", bid_bps)):
        held = pos * sign                          # this side's lots, in units
        if held < -flat:
            continue                               # the other side holds: no entry here
        level_bps = [mean - sign * lv * sd for lv in levels]
        exit_bps = [mean - sign * lv * sd + sign * capture * sd if capture else mean
                    for lv in levels]
        # the lots held, each an exit at its own level
        left, i = held, 0
        while left > flat and i < len(levels):
            lot = left if i == len(levels) - 1 else min(size, left)
            out.append((f"{back}-exit-{i + 1}", back, exit_bps[i], lot, "exit"))
            left -= lot
            i += 1
        # the next entry: the level of the first lot not yet full
        full = int((max(held, 0.0) + flat) // size)
        if full < len(levels):
            want = size * (full + 1) - max(held, 0.0)
            lvl = level_bps[full]
            crossed = book is not None and (book < lvl if sign > 0 else book > lvl)
            allowed = not zero_rule or (lvl < 0 if sign > 0 else lvl > 0)
            if (crossed or always) and allowed and want > flat:
                out.append((f"{side}-entry-{full + 1}", side, lvl, want, "entry"))
    return out


def history_spread(v: dict) -> Optional[float]:
    """A history row's spread (mid / reference - 1, bps), from its fair value
    and that fair value's distance from the mid; None without them."""
    try:
        fair, ref, gap = float(v["fair"]), float(v["reference"]), float(v["centre_vs_venue_bps"])
    except (KeyError, TypeError, ValueError):
        return None
    if not fair or not ref:
        return None
    return (fair / (1.0 + gap / 1e4) / ref - 1.0) * 1e4


def annotate_band(rows: list, window_min: int = 0, mult: float = 0.0, min_std: float = 0.0,
                  min_minutes: int = 0) -> int:
    """The band (``bb_lower_bps`` / ``bb_mean_bps`` / ``bb_upper_bps``, bps over
    the row's fair value) written into the history *rows* (``{"ts", "v"}``,
    oldest first) that have none, from the closes of the rows before them.
    How many were written."""
    window_min = int(window_min or BB_WINDOW_MIN)
    mult = float(mult or BB_STD_MULT)
    min_std = float(min_std if min_std else BB_MIN_STD_BPS)
    min_minutes = int(min_minutes or BB_MIN_MINUTES)
    closes, n = {}, 0
    for r in rows:
        v = r.get("v") or {}
        x = history_spread(v)
        m = int(float(r["ts"]) // 60 * 60)
        if x is not None:
            closes[m] = x
        if v.get("bb_mean_bps") is not None or x is None:
            continue
        b = band_of(closes, m, window_min, mult, min_std, min_minutes)
        if b is None:
            continue
        # the band is over the reference; the row's fair value may be centred
        # on the premium: put it in bps over that fair value, as the bot does
        shift = (float(v["reference"]) / float(v["fair"]) - 1.0) * 1e4
        v.update(bb_lower_bps=b[0] + shift, bb_mean_bps=b[1] + shift,
                 bb_upper_bps=b[2] + shift, bb_std_bps=b[3])
        n += 1
    return n


MONTH_CODES = "FGHJKMNQUVXZ"


def contract_expiry(symbol: str, nth_friday: int, today=None):
    """The *nth_friday* Friday of *symbol*'s contract month (``NIYH7``:
    March 2027), a date; None when the symbol carries no month code. A
    one-digit year is the nearest one not more than a year back."""
    import datetime as dt
    import re
    m = re.search(r"([FGHJKMNQUVXZ])(\d{1,2})$", str(symbol or "").strip().upper())
    if not m or not nth_friday:
        return None
    today = today or dt.datetime.now(dt.timezone.utc).date()
    month, d = MONTH_CODES.index(m.group(1)) + 1, int(m.group(2))
    if len(m.group(2)) == 2:
        year = 2000 + d
    else:
        year = today.year // 10 * 10 + d
        if year < today.year - 1:
            year += 10
    first = dt.date(year, month, 1)
    friday = first + dt.timedelta(days=(4 - first.weekday()) % 7)
    return friday + dt.timedelta(weeks=int(nth_friday) - 1)


def expiry_close_only(symbol: str, nth_friday: int, now_ts: float) -> str:
    """Why the bot is close-only for its reference's expiry ("" = it is
    not): from the Monday (UTC) of the week before the expiry week on, until
    the symbol is rolled to a later contract."""
    import datetime as dt
    today = dt.datetime.fromtimestamp(float(now_ts), dt.timezone.utc).date()
    exp = contract_expiry(symbol, nth_friday, today)
    if exp is None:
        return ""
    start = exp - dt.timedelta(days=11)          # expiry Friday - 4 = its week's Monday; - 7 more
    if today < start:
        return ""
    return (f"{symbol} expires {exp.isoformat()}: close-only since {start.isoformat()} "
            f"(roll REF_SYMBOL to the next contract)")


class OkxIndex:
    """An OKX index price, pushed by the public websocket's ``index-tickers``
    channel on a thread of its own, sampled on arrival (2026-12-16: it was
    read over REST once a second). While the socket is down the REST
    ``/api/v5/market/index-tickers`` is read instead, once a second, until
    it is back. Public, no keys."""

    #: a quiet socket is pinged this often (OKX drops one idle 30 s)
    PING_S = 20.0
    RECONNECT_S = 1.0

    def __init__(self, inst_id: str, host: str = "www.okx.com", on_quote=None,
                 poll_s: float = ORACLE_POLL_S) -> None:
        self.inst_id, self.host, self.poll_s = inst_id, host, poll_s
        self.name = f"the OKX {inst_id} index"
        self.on_quote = on_quote
        self.px: Optional[float] = None
        self.venue_ts: Optional[float] = None
        self.recv_t: Optional[float] = None
        #: counts the index's own updates (a new timestamp from OKX): the
        #: offset takes one sample per update (OracleMakerBot.model)
        self.seq = 0
        self.error = ""
        #: "websocket" or "rest": where the last price came from
        self.via = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def url(self) -> str:
        return f"https://{self.host}/api/v5/market/index-tickers?instId={self.inst_id}"

    #: the public websocket of each OKX site; any other REST host (my.okx.com,
    #: say: no websocket of its own) takes the global one, whose index is
    #: the same public price
    WS_HOSTS = {"www.okx.com": "ws.okx.com", "eea.okx.com": "wseea.okx.com",
                "us.okx.com": "wsus.okx.com"}

    def ws_url(self) -> str:
        return f"wss://{self.WS_HOSTS.get(self.host, 'ws.okx.com')}:8443/ws/v5/public"

    def _apply(self, row: dict, via: str) -> None:
        px = float(row["idxPx"])
        if not px > 0:
            raise ValueError(f"index price {px}")
        changed = px != self.px
        ts = float(row.get("ts") or 0) / 1000.0
        if ts != self.venue_ts or changed:
            self.seq += 1
        self.px, self.venue_ts, self.recv_t, self.via = px, ts, _now(), via
        self.error = ""
        if changed and self.on_quote is not None:
            self.on_quote()

    def read_once(self) -> None:
        req = urllib.request.Request(self.url(), headers={"User-Agent": "atjte-oracle-maker"})
        with urllib.request.urlopen(req, timeout=5) as r:
            doc = json.load(r)
        self._apply((doc.get("data") or [{}])[0], "rest")

    def take(self, msg: dict) -> None:
        """One websocket message: an ``index-tickers`` push of this index
        sets the price; anything else (the subscribe answer) is ignored."""
        arg = msg.get("arg") or {}
        if arg.get("channel") != "index-tickers" or arg.get("instId") not in (None, self.inst_id):
            return
        for row in msg.get("data") or []:
            try:
                self._apply(row, "websocket")
            except (KeyError, TypeError, ValueError):
                continue

    async def _session(self) -> None:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(self.ws_url(), heartbeat=None) as ws:
                await ws.send_json({"op": "subscribe", "args": [
                    {"channel": "index-tickers", "instId": self.inst_id}]})
                while not self._stop.is_set():
                    try:
                        m = await ws.receive(timeout=self.PING_S)
                    except TimeoutError:
                        await ws.send_str("ping")
                        continue
                    if m.type != aiohttp.WSMsgType.TEXT:
                        raise ConnectionError(f"socket {m.type.name.lower()}")
                    if m.data == "pong":
                        continue
                    try:
                        doc = json.loads(m.data)
                    except ValueError:
                        continue
                    if doc.get("event") == "error":
                        raise ConnectionError(f"OKX: {doc.get('msg') or doc}")
                    self.take(doc)

    def _poll_while_down(self, seconds: float) -> None:
        """The socket is down: the REST index once a second meanwhile."""
        end = _now() + seconds
        while not self._stop.is_set():
            try:
                self.read_once()
            except Exception as e:                             # noqa: BLE001
                self.error = f"{type(e).__name__}: {e}"[:160]
            if _now() >= end:
                return
            self._stop.wait(self.poll_s)

    def _run(self) -> None:
        import asyncio
        while not self._stop.is_set():
            try:
                asyncio.run(self._session())
            except Exception as e:                             # noqa: BLE001
                self.error = f"websocket: {type(e).__name__}: {e}"[:160]
            if not self._stop.is_set():
                self._poll_while_down(self.RECONNECT_S)

    def connect(self) -> None:
        self._thread = threading.Thread(target=self._run, name="oracle", daemon=True)
        self._thread.start()

    def disconnect(self) -> None:
        self._stop.set()

    def age_s(self) -> Optional[float]:
        return None if self.recv_t is None else _now() - self.recv_t

    def price(self, max_age_s: float) -> tuple[Optional[float], str]:
        if self.px is None:
            return None, (f"no {self.inst_id} index yet"
                          + (f" ({self.error})" if self.error else ""))
        age = self.age_s()
        if age is None or age > max_age_s:
            return None, (f"the {self.inst_id} index is stale (> {max_age_s:g} s)"
                          + (f": {self.error}" if self.error else ""))
        return self.px, ""


class HyperliquidOracle:
    """A Hyperliquid perp's oracle price (``oraclePx``), pushed by the public
    websocket's ``activeAssetCtx`` channel for *coin* (``xyz:SP500``: a HIP-3
    dex's market, ``dex:NAME``), on a thread of its own; reconnects after a
    drop. The same face as OkxIndex."""

    #: a quiet socket is pinged this often (Hyperliquid drops one idle 60 s)
    PING_S = 30.0
    RECONNECT_S = 3.0

    def __init__(self, coin: str, url: str = HL_WS_URL, on_quote=None) -> None:
        self.coin, self.url = coin, url
        self.name = f"the Hyperliquid {coin} oracle"
        self.on_quote = on_quote
        self.px: Optional[float] = None
        self.mark: Optional[float] = None
        self.recv_t: Optional[float] = None
        #: counts the oracle's updates (a new oraclePx: Hyperliquid's
        #: validators publish one about every 3 s; the channel also pushes
        #: when only the mark or funding moved): one offset sample each
        self.seq = 0
        self.error = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def take(self, msg: dict) -> None:
        """One websocket message: an ``activeAssetCtx`` of this coin sets the
        oracle; anything else is ignored."""
        if msg.get("channel") != "activeAssetCtx":
            return
        data = msg.get("data") or {}
        if data.get("coin") not in (None, self.coin):
            return
        ctx = data.get("ctx") or {}
        try:
            px = float(ctx["oraclePx"])
        except (KeyError, TypeError, ValueError):
            return
        if not px > 0:
            return
        try:
            self.mark = float(ctx.get("markPx"))
        except (TypeError, ValueError):
            self.mark = None
        changed = px != self.px
        if changed:
            self.seq += 1
        self.px, self.recv_t, self.error = px, _now(), ""
        if changed and self.on_quote is not None:
            self.on_quote()

    async def _session(self) -> None:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(self.url, heartbeat=None) as ws:
                await ws.send_json({"method": "subscribe", "subscription": {
                    "type": "activeAssetCtx", "coin": self.coin}})
                while not self._stop.is_set():
                    try:
                        m = await ws.receive(timeout=self.PING_S)
                    except TimeoutError:
                        await ws.send_json({"method": "ping"})
                        continue
                    if m.type != aiohttp.WSMsgType.TEXT:
                        raise ConnectionError(f"socket {m.type.name.lower()}")
                    try:
                        self.take(json.loads(m.data))
                    except ValueError:
                        continue

    def _run(self) -> None:
        import asyncio
        while not self._stop.is_set():
            try:
                asyncio.run(self._session())
            except Exception as e:                             # noqa: BLE001
                self.error = f"{type(e).__name__}: {e}"[:160]
            self._stop.wait(self.RECONNECT_S)

    def connect(self) -> None:
        self._thread = threading.Thread(target=self._run, name="oracle", daemon=True)
        self._thread.start()

    def disconnect(self) -> None:
        self._stop.set()

    def age_s(self) -> Optional[float]:
        return None if self.recv_t is None else _now() - self.recv_t

    def price(self, max_age_s: float) -> tuple[Optional[float], str]:
        if self.px is None:
            return None, (f"no {self.coin} oracle yet" + (f" ({self.error})" if self.error else ""))
        age = self.age_s()
        if age is None or age > max_age_s:
            return None, (f"the {self.coin} oracle is stale (> {max_age_s:g} s)"
                          + (f": {self.error}" if self.error else ""))
        return self.px, ""


#: the minutes before a start with no history row (the bot was not running)
#: are rebuilt once its offset is measured, as far back as HISTORY_FILL_MAX_S
HISTORY_GAP_S = 180.0
HISTORY_FILL_MAX_S = 86400.0
#: what the rebuild may cost at Databento (the future's 1 m bars), at most
HISTORY_FILL_MAX_COST_USD = 0.25


def gap_rows(candles, future_bars, offset: float, premium: float, after: float,
             until: float) -> list[dict]:
    """The bot's minute-history rows (``state_history.jsonl``) for minutes it
    did not run, strictly between *after* and *until*: the perp's 1 m close
    (``[t_ms, o, h, l, c, v]``) as the mid, and the reference rebuilt as the
    bot builds it — the future's 1 m close in the oracle's units plus the
    *offset* measured now — centred on the *premium* measured now. The
    oracle keeps no history: ``oracle`` is that reference (the offset pins it
    there), marked ``backfill``. A minute the future did not trade (its
    break, the weekend) is left out."""
    fut = {}
    for b in future_bars or ():
        try:
            fut[int(float(b[0]) / 1000.0 // 60) * 60] = float(b[4])
        except (TypeError, ValueError, IndexError):
            continue
    out = []
    for c in candles or ():
        try:
            minute, mid = int(float(c[0]) / 1000.0 // 60) * 60, float(c[4])
        except (TypeError, ValueError, IndexError):
            continue
        f = fut.get(minute)
        if not f or f <= 0 or mid <= 0 or not (after < minute + 30 < until):
            continue
        ref = future_price(f) + offset
        centre = ref * (1.0 + premium)
        out.append({"ts": float(minute + 30), "v": {
            "oracle": ref, "reference": ref, "fair": centre, "future_mid": future_price(f),
            "centre_vs_venue_bps": (centre / mid - 1.0) * 1e4, "backfill": 1}})
    return out


def history_holes(ts: list, lo: float, now: float) -> list[tuple[float, float]]:
    """The stretches of [*lo*, *now*] HISTORY_GAP_S or longer without one of
    the sorted row times *ts*: ``[(after, before)]``, oldest first."""
    edges = [lo] + [t for t in ts if lo <= t <= now] + [now]
    return [(a, b) for a, b in zip(edges, edges[1:]) if b - a >= HISTORY_GAP_S]


def future_price(mid: float) -> float:
    """The future's mid in the oracle's units: inverted (REF_INVERT), times
    REF_SCALE."""
    return (1.0 / mid if REF_INVERT else mid) * REF_SCALE


class FeedOracle:
    """The ATJ Feed gateway's fair value of *symbol* as the oracle (the
    same face as OkxIndex)."""

    def __init__(self, symbol: str, port: int, client: str, on_quote=None) -> None:
        from atjte.gateways.atjfeed.client import FeedReference
        self.name = f"the ATJ Feed's {symbol}"
        self.ref = FeedReference(symbol, port=port, client=client, on_quote=on_quote, log=log)

    def connect(self) -> None:
        self.ref.connect()

    def disconnect(self) -> None:
        self.ref.disconnect()

    def age_s(self) -> Optional[float]:
        return self.ref.age_s()

    def price(self, max_age_s: float) -> tuple[Optional[float], str]:
        px = self.ref.price(max_age_s)
        if px is None:
            return None, self.ref.problem(max_age_s) or "no feed price"
        return float(px), ""


class OracleMakerBot(SingleExchangeBot):

    # ── start / stop ─────────────────────────────────────────────────────────
    def startup(self) -> None:
        super().startup()
        from atjte.engines.arb.ref_feed import DatabentoRefFeed
        now = _now()
        client = f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}"
        self.offset = RollingMedian(OFFSET_WINDOW_S, OFFSET_MIN_S)
        self.premium = RollingMedian(PREMIUM_WINDOW_S, PREMIUM_MIN_S)
        saved = self._read(OFFSETS_FILE) or {}
        n = self.offset.load(saved.get("offset"), now)
        m = self.premium.load(saved.get("premium"), now)
        if n or m:
            log(f"reloaded {n} offset and {m} premium sample(s)")
        self.bstats = BandStats()
        if BB:
            k = self.bstats.load(saved.get("band"), now)
            k2 = self.bstats.seed(self._history_spreads(now))
            lv = ", ".join(f"{x:g}" for x in BB_LEVELS)
            log(f"band: {BB_WINDOW_MIN} min of 1-min closes of (perp mid / reference - 1), "
                f"sigma >= {BB_MIN_STD_BPS:g} bps; entries of {SIZE:g} at {lv} sigma from the "
                f"mean (the ask below a buy level, the bid above a sell level), each exiting "
                + (f"{BB_CAPTURE_STD:g} sigma back from its entry" if BB_CAPTURE_STD
                   else "at the mean")
                + ("; buys only below 0 bps, sells only above" if BB_ZERO_RULE else "")
                + f"; {k} close(s) reloaded, {k2} from the history")
        self._was_live = None
        self._cme_first = None
        self.cme = DatabentoRefFeed(REF_SYMBOL, host=REF_HOST, port=REF_PORT, client=client,
                                    on_ticker=self._wake.set, log=log)
        self.cme.connect()
        if ORACLE_SOURCE == "atj_feed":
            self.oracle = FeedOracle(ORACLE_SYMBOL, FEED_PORT, client, on_quote=self._wake.set)
        elif ORACLE_SOURCE == "hyperliquid":
            self.oracle = HyperliquidOracle(ORACLE_SYMBOL, on_quote=self._wake.set)
        else:
            self.oracle = OkxIndex(ORACLE_SYMBOL, ORACLE_HOST, on_quote=self._wake.set)
        self.oracle.connect()
        self._gap = self._history_gap(now)
        fut = (f"1 / {REF_SYMBOL}" if REF_INVERT else REF_SYMBOL) \
            + (f" x {REF_SCALE:g}" if REF_SCALE != 1.0 else "")
        per = "each update" if getattr(self.oracle, "seq", None) is not None else "each second"
        lag = f", it {ORACLE_LAG_S:g} s before" if ORACLE_LAG_S else ""
        log(f"reference: {fut} ({REF_HOST}:{REF_PORT}) + the median of ({self.oracle.name} "
            f"- it{lag}, sampled at {per} of the oracle) over {OFFSET_WINDOW_S:g} s; stale "
            f"after {REF_STALE_S:g} s"
            + ("; the oracle alone meanwhile" if ORACLE_BACKUP else "; no quotes meanwhile"))
        if not BB:
            log(f"quotes: entry {ENTRY * 1e4:g} bps, exit {EXIT * 1e4:g} bps from "
                + (f"the reference + the perp's median premium over {PREMIUM_WINDOW_S:g} s"
                   if CENTER_ON_PREMIUM else "the reference")
                + f", skew {SKEW * 1e4:g} bps a unit, size {SIZE:g}, {ORDER_TYPE}")

    def teardown(self) -> None:
        try:
            super().teardown()
        finally:
            for name in ("cme", "oracle"):
                x = self.__dict__.get(name)
                if x is not None:
                    try:
                        x.disconnect()
                    except Exception:                       # noqa: BLE001
                        pass
            self._save(force=True)

    # ── the history the bot missed ───────────────────────────────────────────
    def _history_gap(self, now: float):
        """The stretches of the last HISTORY_FILL_MAX_S with no row in the
        bot's minute history — before its first row (it never ran), between
        two (it was stopped), since its last (up to this start) — as
        ``[(after, before)]``; None when there is none to fill."""
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        lo = now - HISTORY_FILL_MAX_S
        ts = []
        try:
            for ln in f.read_text(encoding="utf-8").splitlines():
                try:
                    t = float(json.loads(ln)["ts"])
                except (ValueError, KeyError, TypeError):
                    continue
                if t >= lo:
                    ts.append(t)
        except OSError:
            pass
        return history_holes(sorted(ts), lo, now) or None

    def _history_spreads(self, now: float) -> dict:
        """``{minute: spread bps}`` from the bot's history over the band's
        window (the minutes before this start)."""
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        cut, out = now - (BB_WINDOW_MIN + 5) * 60, {}
        try:
            lines = f.read_text(encoding="utf-8").splitlines()[-(BB_WINDOW_MIN * 3 + 50):]
        except OSError:
            return out
        for ln in lines:
            try:
                d = json.loads(ln)
                t = float(d["ts"])
            except (ValueError, KeyError, TypeError):
                continue
            x = history_spread(d.get("v") or {})
            if t >= cut and x is not None:
                out[int(t // 60 * 60)] = x
        return out

    def _band_history(self) -> None:
        """The band written into the history rows that have none (rebuilt
        minutes, rows from before the band): the panel draws it from them.
        The file rewritten whole; a row the engine appends meanwhile kept."""
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        rows = []
        for ln in lines:
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
        rows.sort(key=lambda r: float(r.get("ts") or 0))
        n = annotate_band(rows)
        if not n:
            return
        try:
            more = f.read_text(encoding="utf-8").splitlines()[len(lines):]
            tmp = f.with_suffix(".band.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in rows)
                           + "".join(ln + "\n" for ln in more), encoding="utf-8")
            tmp.replace(f)
        except OSError as e:
            log(f"band history: cannot write {HISTORY_NAME}: {e}")
            return
        bs = self.__dict__.get("bstats")
        if bs is not None:
            bs.seed(self._history_spreads(_now()))
        log(f"band history: the band written into {n} minute row(s)")

    def _fill_when_ready(self) -> None:
        """Once the offset (and the premium, when centred on it) is measured:
        the gap rebuilt on a thread of its own (two gateway reads), once."""
        gap = self.__dict__.get("_gap")
        off, prem = self.__dict__.get("offset"), self.__dict__.get("premium")
        if BB and not gap and not self.__dict__.get("_banded"):
            self._banded = True
            threading.Thread(target=self._band_history, name="band-history", daemon=True).start()
            return
        if not gap or off is None or off.value is None:
            return
        p = 0.0
        if CENTER_ON_PREMIUM and not BB:
            if prem is None or prem.value is None:
                return
            p = prem.value
        self._gap = None
        threading.Thread(target=self._fill_history, args=(gap, off.value, p),
                         name="history-fill", daemon=True).start()

    def _fill_history(self, holes, offset: float, premium: float) -> None:
        """The perp's 1 m candles (its gateway) and the future's 1 m bars
        (the Databento gateway, priced first: no more than
        HISTORY_FILL_MAX_COST_USD) into history rows (:func:`gap_rows`).
        Never fatal: a failure is logged and the chart keeps its gap."""
        since, until = holes[0][0], holes[-1][1]
        start = int(since // 60 * 60 * 1000)
        try:
            candles, t = [], start
            while t < until * 1000 and len(candles) < 3000:
                page = [c for c in (self.venue.exchange.fetch_ohlcv(
                    SYMBOL_VENUE, "1m", since=t, limit=1000) or []) if c[0] >= t]
                if not page:
                    break
                candles += page
                t = int(page[-1][0]) + 60_000
        except Exception as e:                               # noqa: BLE001
            log(f"history gap: no {SYMBOL_VENUE} candles ({e}) - not filled")
            return
        from atjte.clients.gateway.base import gateway_token_for
        from atjte.gateways.databento.config import TOKEN_NAME
        from atjte.gateways.hyperliquid.client import HlGatewayClient
        lease = HlGatewayClient(f"{PROJECT_DIR.name}_{STRATEGY_DIR.name}_history", REF_SYMBOL,
                                "main", host=REF_HOST, port=REF_PORT,
                                token=gateway_token_for(REF_HOST, REF_PORT, TOKEN_NAME),
                                readonly=True, request_timeout_s=60.0)
        try:
            if not lease.start(wait_s=15.0):
                raise ConnectionError(lease.reason or "no answer")
            until_ms = int(until * 1000)
            cost = lease.read("ohlcv_cost", symbol=REF_SYMBOL, timeframe="1m", since=start,
                              until=until_ms, params={"price": "trades"}) or {}
            usd = float(cost.get("cost_usd") or 0.0)
            if usd > HISTORY_FILL_MAX_COST_USD:
                log(f"history gap: {REF_SYMBOL} bars would cost ${usd:.2f} (> "
                    f"${HISTORY_FILL_MAX_COST_USD:g}) - not filled")
                return
            bars = lease.read("fetch_ohlcv", symbol=REF_SYMBOL, timeframe="1m", since=start,
                              limit=int((until - since) // 60) + 2,
                              params={"max_cost_usd": HISTORY_FILL_MAX_COST_USD}) or []
        except Exception as e:                               # noqa: BLE001
            log(f"history gap: no {REF_SYMBOL} bars ({e}) - not filled")
            return
        finally:
            try:
                lease.stop()
            except Exception:                               # noqa: BLE001
                pass
        rows = [r for a, b in holes
                for r in gap_rows(candles, bars, offset, premium, a, min(b, _now() - 60))]
        if not rows:
            log(f"history gap: no minute with both {SYMBOL_VENUE} and {REF_SYMBOL} - not filled")
            return
        f = _reporting.report_dir(STRATEGY_DIR) / HISTORY_NAME
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps({"ts": round(r["ts"], 1), "v": r["v"]}) + "\n")
        except OSError as e:
            log(f"history gap: cannot write {HISTORY_NAME}: {e}")
            return
        if BB:
            self._banded = True
            self._band_history()
        log(f"history gap: {len(rows)} minute(s) from "
            + _dt_utc(rows[0]["ts"]) + " to " + _dt_utc(rows[-1]["ts"])
            + f" UTC rebuilt from {SYMBOL_VENUE} 1-min candles and {REF_SYMBOL} 1-min bars "
            f"+ the offset now ({offset:+.4g}; ${usd:.4f} of Databento data)")

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _save(self, force: bool = False) -> None:
        now = _now()
        if not force and now - self.__dict__.get("_saved_t", 0.0) < SAVE_S:
            return
        self._saved_t = now
        off, prem = self.__dict__.get("offset"), self.__dict__.get("premium")
        if off is None or prem is None:
            return
        try:
            from atjte.engines.single.single_engine import _atomic_write
            doc = {"offset": off.dump(), "premium": prem.dump()}
            bs = self.__dict__.get("bstats")
            if bs is not None and bs.closes:
                doc["band"] = bs.dump()
            _atomic_write(OFFSETS_FILE, doc)
        except Exception as e:                              # noqa: BLE001
            self.log_once("save", f"{OFFSETS_FILE.name} not saved ({e})")

    # ── the inputs ───────────────────────────────────────────────────────────
    def _future(self) -> tuple[Optional[float], str]:
        """The future's mid, or (None, why not). A quote handed over at a
        connect is the last one, however old: it counts once it changes."""
        cme = self.__dict__.get("cme")
        if cme is None:
            return None, f"{REF_SYMBOL} not connected"
        if cme.public_reason:
            return None, f"{REF_SYMBOL} down: {cme.public_reason}"
        tk = cme.get_ticker()
        if tk is None or not tk.bid or not tk.ask:
            return None, f"no {REF_SYMBOL} quote yet"
        if cme.ticker_age_s > REF_STALE_S:
            return None, f"{REF_SYMBOL} unchanged for > {REF_STALE_S:g} s (its break or the weekend?)"
        q = (float(tk.bid), float(tk.ask))
        first = self.__dict__.get("_cme_first")
        if first is None or first[0] is not cme:
            self._cme_first = first = (cme, q, False)
        if not first[2]:
            if q == first[1]:
                return None, f"{REF_SYMBOL} not ticking since the connect"
            self._cme_first = (cme, q, True)
        return future_price((q[0] + q[1]) / 2.0), ""

    def model(self) -> dict:
        """One look at the inputs (samples the offset): the reference, its
        source, or the problem."""
        now = _now()
        fut, fut_why = self._future()
        oracle = self.__dict__.get("oracle")
        ora, ora_why = oracle.price(ORACLE_MAX_AGE_S) if oracle is not None else (None, "no oracle")
        out = {"ref": None, "source": None, "problem": "", "future": fut, "oracle": ora,
               "future_problem": fut_why, "oracle_problem": ora_why, "backup_reason": ""}
        if ora is None:
            out["problem"] = ora_why
            return out
        off = self.__dict__.get("offset")
        if off is None:
            off = self.offset = RollingMedian(OFFSET_WINDOW_S, OFFSET_MIN_S)
        why = fut_why
        tape = self.__dict__.get("ftape")
        if tape is None:
            tape = self.ftape = FutureTape(ORACLE_LAG_S + 10.0)
        if fut is None:
            tape.clear()                       # a stale stretch: nothing to pair with
        else:
            tape.add(now, fut)
        if fut is not None:
            # one sample per oracle UPDATE, against the future's mid of that
            # moment (the oracle wakes the bot): a second-by-second sample
            # paired one oracle print with several futures mids, the later
            # ones a stale oracle against a future that had moved. An oracle
            # with no update count (the ATJ Feed, streaming) keeps one a second
            seq = getattr(oracle, "seq", None)
            then = tape.at(now - ORACLE_LAG_S) if ORACLE_LAG_S > 0 else fut
            if then is not None and (seq is None or seq != self.__dict__.get("_offset_seq")) \
                    and off.add(now, ora - then):
                self._offset_seq = seq
                self._save()
            if off.value is None:
                why = (f"measuring the {REF_SYMBOL} -> {ORACLE_SYMBOL} offset "
                       f"({off.span_s():.0f} of {OFFSET_MIN_S:g} s)")
            else:
                ref = fut + off.value
                out.update(ref=ref, source="future")
                if abs(ref / ora - 1.0) > MAX_BASIS:
                    out["problem"] = (f"the {REF_SYMBOL} reference is more than "
                                      f"{MAX_BASIS * 1e4:g} bps from the oracle (state: basis_bps)")
                return out
        if not ORACLE_BACKUP:
            out["problem"] = why
            return out
        out.update(ref=ora, source="oracle", backup_reason=why)
        return out

    def centre(self) -> tuple[Optional[dict], str]:
        """The quotes' centre (samples the premium), or (None, why not)."""
        now = _now()
        m = self.model()
        if m["ref"] is None:
            return None, m["problem"]
        vmid = self.mid()
        if vmid is None:
            return None, "no venue quote"
        prem = self.__dict__.get("premium")
        if prem is None:
            prem = self.premium = RollingMedian(PREMIUM_WINDOW_S, PREMIUM_MIN_S)
        if prem.add(now, vmid / m["ref"] - 1.0):
            self._save()
        if m["problem"]:
            return None, m["problem"]
        if CENTER_ON_PREMIUM and prem.value is None:
            return None, (f"measuring the perp's premium ({prem.span_s():.0f} of "
                          f"{PREMIUM_MIN_S:g} s)")
        p = prem.value if CENTER_ON_PREMIUM else 0.0
        c = m["ref"] * (1.0 + p)
        if abs(c / vmid - 1.0) > MAX_GAP:
            return None, (f"the centre is more than {MAX_GAP * 1e4:g} bps from the venue's "
                          f"mid (state: centre_vs_venue_bps)")
        return {**m, "premium": p, "centre": c, "venue_mid": vmid}, ""

    # ── quoting ──────────────────────────────────────────────────────────────
    def quotes(self):
        qs = self.band_quotes() if BB else self.fixed_quotes()
        why = expiry_close_only(REF_SYMBOL, EXPIRY_CLOSE_ONLY_FRIDAY, _now())
        if why:
            self.log_once("expiry", f"CLOSE-ONLY: {why}")
            qs = [q for q in qs if q.purpose == "exit"]
        return qs

    def fixed_quotes(self):
        c, why = self.centre()
        if c is None:
            self.log_once("fair", f"not quoting: {why.split(' (')[0]}")
            return []
        if c["source"] == "oracle":
            self.log_once("fair", "quoting off the oracle alone - "
                          + str(c["backup_reason"]).split(" (")[0])
        else:
            self.log_once("fair", f"reference live ({REF_SYMBOL}): quoting")
        pos = self.position()
        fair = c["centre"] * (1.0 - SKEW * pos)
        buy_exit, sell_exit = pos < -FLAT, pos > FLAT
        buy = fair * (1.0 - (EXIT if buy_exit else ENTRY))
        sell = fair * (1.0 + (EXIT if sell_exit else ENTRY))
        if POST_ONLY:
            # a post-only price through the book is refused, and ten refusals
            # in a row stop the bot (2026-12-16: every exit sell refused,
            # "would have immediately matched"): see post_only_px
            buy, sell = self.post_only_px("buy", buy), self.post_only_px("sell", sell)
        return [self.quote("buy", buy, SIZE,
                           purpose="exit" if buy_exit else "entry", post_only=POST_ONLY),
                self.quote("sell", sell, SIZE,
                           purpose="exit" if sell_exit else "entry", post_only=POST_ONLY)]

    def post_only_px(self, side: str, px: float) -> float:
        """A post-only price that would cross put one tick inside the other
        side (a buy at or over the best ask at the ask less a tick, a sell
        at or under the best bid at the bid plus a tick); one that would not
        cross kept, inside the spread too. On the tick: a buy rounded down,
        a sell up, so the rounding cannot cross either (2026-12-16: it
        joined the bid / the ask)."""
        bid, ask, t = self.best_bid(), self.best_ask(), self.tick_size or 0.0
        if side == "buy" and ask and px >= ask:
            px = ask - t if t and ask - t > 0 else (bid or px)
        elif side == "sell" and bid and px <= bid:
            px = bid + t if t else (ask or px)
        if t:
            n = px / t
            px = (math.floor(n + 1e-6) if side == "buy" else math.ceil(n - 1e-6)) * t
            px = round(px, 12)
        return px

    def band_now(self) -> dict:
        """The band's inputs now (samples the spread): ``ref``, ``mid``,
        ``bid_bps``, ``ask_bps``, ``band`` (or None), and ``why`` not."""
        now = _now()
        m = self.model()
        out = {"ref": m["ref"], "mid": None, "bid_bps": None, "ask_bps": None, "band": None,
               "why": m["problem"]}
        if m["ref"] is None:
            return out
        bid, ask, mid = self.best_bid(), self.best_ask(), self.mid()
        if not bid or not ask or not mid:
            out["why"] = "no venue quote"
            return out
        ref = m["ref"]
        bs = self.__dict__.get("bstats")
        if bs is None:
            bs = self.bstats = BandStats()
        if bs.add(now, (mid / ref - 1.0) * 1e4):
            self._save()
        out.update(mid=mid, bid_bps=(bid / ref - 1.0) * 1e4, ask_bps=(ask / ref - 1.0) * 1e4,
                   band=bs.band(now))
        if not out["why"] and abs(ref / mid - 1.0) > MAX_GAP:
            out["why"] = (f"the reference is more than {MAX_GAP * 1e4:g} bps from the venue's "
                          f"mid (state: centre_vs_venue_bps)")
        if not out["why"] and out["band"] is None:
            out["why"] = (f"building the band ({len(bs.closes)} of {BB_MIN_MINUTES} "
                          f"one-minute closes)")
        return out

    def band_quotes(self):
        """QUOTE_MODE bollinger: maker orders at the band's levels, only
        when :func:`band_orders` wants one. A level through the book goes one
        tick inside the other side (:meth:`post_only_px`): post-only, never
        crossing."""
        b = self.band_now()
        if b["why"]:
            self.log_once("fair", f"not quoting: {str(b['why']).split(' (')[0]}")
            return []
        self.log_once("fair", f"band live ({REF_SYMBOL}): watching the book against it")
        pos = self.position()
        want = band_orders(b["bid_bps"], b["ask_bps"], b["band"], pos, FLAT)
        out = []
        for key, side, bps, size, purpose in want:
            px = b["ref"] * (1.0 + bps / 1e4)
            if POST_ONLY:
                px = self.post_only_px(side, px)
            out.append(self.quote(side, px, size, key=key, purpose=purpose,
                                  post_only=POST_ONLY))
        return out

    def price_age_s(self):
        oracle = self.__dict__.get("oracle")
        return oracle.age_s() if oracle is not None else None

    def _centre(self, ref):
        """The fair value the bot quotes around: the reference, plus the
        premium when it centres on it (never with the band)."""
        prem = self.__dict__.get("premium")
        p = prem.value if prem is not None and prem.value is not None and CENTER_ON_PREMIUM else 0.0
        if BB:
            p = 0.0                                 # the band is over the reference itself
        return ref * (1.0 + p) if ref else None

    def fill_fair(self):
        """The fair value at a fill (the panel's markers, 2026-12-17)."""
        return self._centre(self.model()["ref"])

    def state(self):
        self._fill_when_ready()
        m = self.model()
        off, prem = self.__dict__.get("offset"), self.__dict__.get("premium")
        mid = self.mid()
        ref, ora = m["ref"], m["oracle"]
        centre = self._centre(ref)
        bps = lambda a, b: (a / b - 1.0) * 1e4 if a and b else None   # noqa: E731
        return {"fair": centre, "reference": ref, "source": m["source"],
                "problem": m["problem"], "backup_reason": m["backup_reason"] or None,
                "future_symbol": REF_SYMBOL, "future_invert": REF_INVERT, "future_scale": REF_SCALE, "future_mid": m["future"],
                "future_problem": m["future_problem"] or None,
                "oracle_source": ORACLE_SOURCE, "oracle_symbol": ORACLE_SYMBOL, "oracle": ora,
                "oracle_problem": m["oracle_problem"] or None,
                "oracle_age_s": self.price_age_s(),
                "offset": None if off is None else off.value,
                "offset_samples": 0 if off is None else len(off.samples),
                "oracle_lag_s": ORACLE_LAG_S,
                "offset_sampling": "each oracle update"
                if getattr(self.__dict__.get("oracle"), "seq", None) is not None else "each second",
                "premium_bps": None if prem is None or prem.value is None else prem.value * 1e4,
                "basis_bps": bps(ref, ora), "centre_vs_venue_bps": bps(centre, mid),
                "entry_bps": None if BB else ENTRY * 1e4, "exit_bps": None if BB else EXIT * 1e4,
                "skew_bps_per_unit": None if BB else SKEW * 1e4,
                "order_type": ORDER_TYPE, "position": self.position(),
                "quote_mode": QUOTE_MODE, **self._band_state()}

    def _band_state(self) -> dict:
        if not BB:
            return {}
        b = self.band_now()
        band = b["band"]
        return {"bb_lower_bps": band[0] if band else None,
                "bb_mean_bps": band[1] if band else None,
                "bb_upper_bps": band[2] if band else None,
                "bb_std_bps": band[3] if band else None,
                "bb_levels": BB_LEVELS, "bb_capture_std": BB_CAPTURE_STD,
                "expiry_close_only": expiry_close_only(REF_SYMBOL, EXPIRY_CLOSE_ONLY_FRIDAY,
                                                       _now()) or None,
                "bb_zero_rule": BB_ZERO_RULE,
                "bb_minutes": len(self.bstats.closes) if self.__dict__.get("bstats") else 0,
                "bid_vs_ref_bps": b["bid_bps"], "ask_vs_ref_bps": b["ask_bps"]}
