"""The Overview's FAIR VALUE charts for a strategy priced off the ATJ Feed
(its type has a FEED_GATEWAY_PORT input, :func:`atjte.panel.bars.feed_of`):
the strategy's market against the feed's fair value, and its premium in bps,
with the market's public trades.

The panel server (``/api/feed``) reads them from the ATJ Feed gateway over
a read-only lease per port, held for the server's life (one connection
however many pages poll). The page picks a RANGE and a TIMEFRAME: up to 15
minutes from the gateway's fine history (a sample every 0.2 s,
:data:`atjte.gateways.atjfeed.upstream.HISTORY_S`), longer ones (to 24 h)
from its one-a-minute history; each series is cut to the timeframe (the
last sample of each bar). Nothing is written.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from typing import Optional

from .. import credentials
from ..gateways.atjfeed.config import TOKEN_NAME
from . import bars, data

#: the ranges the page offers (seconds)
WINDOWS = (60, 300, 900, 3600, 7200, 21600, 43200, 86400)
#: the timeframes (seconds; 0 = every sample)
TIMEFRAMES = (0, 1, 5, 15, 60)
#: past this range the fine history is not kept: one sample a minute
FINE_S = 900
#: the bot's levels, one a minute, kept this long
LEVELS_MIN_KEPT_S = 86400.0
#: the bot's own figures, one row a minute (the engine's HISTORY_NAME)
HISTORY_NAME = "state_history.jsonl"
#: a band bot's own premium samples (venue mid / its fair value - 1, bps),
#: one a second over its band's period, saved by the bot every ~30 s
BAND_SAMPLES_NAME = "bb_samples.json"
#: the panel's per-minute means of those samples, kept past the bot's period
PREMIUM_1M_NAME = "panel_premium_1m.json"
#: at most this many samples go to the page (every n-th beyond it)
MAX_POINTS = 1500
#: the bot's wanted orders, read from its heartbeat at each page poll: kept
#: this long per strategy (only while a page polls: a gap otherwise)
LEVELS_KEPT_S = 900.0
#: a heartbeat older than this: the bot is not running, no levels
LEVELS_FRESH_S = 30.0


class FeedReader:
    def __init__(self, lease_factory=None) -> None:
        self._lock = threading.Lock()
        self._leases: dict[tuple[int, str], object] = {}
        self._factory = lease_factory or _lease
        #: strategy key -> deque of (t_ms, buy (price, purpose) | None, sell ... | None)
        self._levels: dict[str, deque] = {}
        self._levels_seen: dict[str, float] = {}
        #: the same rows, the last of each minute, for LEVELS_MIN_KEPT_S
        self._levels_min: dict[str, deque] = {}
        #: strategy -> ((mtime, size) of its state_history.jsonl, its model rows)
        self._model_cache: dict[str, tuple] = {}
        #: strategy -> ((mtime, size) of its bb_samples.json, samples, minutes)
        self._prem_cache: dict[str, tuple] = {}
        self._prem_ts: dict[str, tuple] = {}
        #: a bot priced off its own oracle (no ATJ Feed): (t_ms, oracle, bid,
        #: ask) from its heartbeat at each poll, LEVELS_KEPT_S of them, and
        #: the last of each minute for LEVELS_MIN_KEPT_S
        self._own: dict[str, deque] = {}
        self._own_min: dict[str, deque] = {}

    def _lease(self, port: int, token: str, host: str = "127.0.0.1"):
        with self._lock:
            lease = self._leases.get((host, port, token))
            if lease is None:
                lease = self._leases[(host, port, token)] = (
                    self._factory(port, token) if host == "127.0.0.1"
                    else self._factory(port, token, host))
                lease.start(wait_s=2.0)
            return lease

    def close(self) -> None:
        with self._lock:
            leases, self._leases = list(self._leases.values()), {}
        for lease in leases:
            try:
                lease.stop()
            except Exception:                                # noqa: BLE001
                pass

    def levels(self, s: data.Strategy, since_ms: int, now: Optional[float] = None, *,
               fine: bool = True, tf_ms: int = 0) -> dict:
        """The bot's entry and exit levels: its wanted orders (heartbeat
        ``intended``), sampled at each call while the bot runs, since
        *since_ms*; with its quoting state now. Not *fine*: from the
        one-a-minute rows (24 h); *tf_ms*: the last row of each bar."""
        now = time.time() if now is None else now
        age, hb = data.heartbeat(s)
        hb = hb if isinstance(hb, dict) else {}
        fresh = age is not None and age <= LEVELS_FRESH_S
        with self._lock:
            q = self._levels.setdefault(s.key, deque(maxlen=int(LEVELS_KEPT_S * 4)))
            try:                                     # the heartbeat's own time: once each
                stamp = (s.dir / data.STATE_NAME).stat().st_mtime
            except OSError:
                stamp = None
            if fresh and stamp is not None and stamp != self._levels_seen.get(s.key):
                self._levels_seen[s.key] = stamp
                side = {}
                for o in hb.get("intended") or []:
                    if isinstance(o, dict) and o.get("side") in ("buy", "sell") \
                            and o["side"] not in side and bars._num(o.get("price")):
                        side[o["side"]] = (float(o["price"]), str(o.get("purpose") or "entry"),
                                           bars._num(o.get("size")))
                row = (int(stamp * 1000), side.get("buy"), side.get("sell"), _model(hb))
                q.append(row)
                own = own_sample(hb, row[0])
                if own is not None:
                    oq = self._own.setdefault(s.key, deque(maxlen=int(LEVELS_KEPT_S * 4)))
                    oq.append(own)
                    while oq and oq[0][0] < (now - LEVELS_KEPT_S) * 1000:
                        oq.popleft()
                    om = self._own_min.setdefault(
                        s.key, deque(maxlen=int(LEVELS_MIN_KEPT_S / 60) + 2))
                    if om and om[-1][0] // 60000 == own[0] // 60000:
                        om[-1] = own
                    else:
                        om.append(own)
                mq = self._levels_min.setdefault(
                    s.key, deque(maxlen=int(LEVELS_MIN_KEPT_S / 60) + 2))
                if mq and mq[-1][0] // 60000 == row[0] // 60000:
                    mq[-1] = row
                else:
                    mq.append(row)
            while q and q[0][0] < (now - LEVELS_KEPT_S) * 1000:
                q.popleft()
            src = q if fine else self._levels_min.get(s.key, ())
            rows = [r for r in src if r[0] >= since_ms]
        # before what this panel saw itself (it was not open; a web session
        # is a process of its own): the model from the bot's own history,
        # one row a minute — no levels in it
        rows = fill_gaps(rows, [r for r in self._model_rows(s) if r[0] >= since_ms],
                         int(now * 1000))
        if tf_ms > 0:
            rows = [rows[i] for i in _bars([r[0] for r in rows], tf_ms)]
        quoting, message = data.quoting_state(hb)       # close-only counted
        model = {}
        if any(len(r) > 3 and r[3] for r in rows):
            for k in MODEL_KEYS:
                model[k] = [(r[3] or {}).get(k) if len(r) > 3 else None for r in rows]
        return {"t": [r[0] for r in rows], "model": model,
                "buy": [r[1][0] if r[1] else None for r in rows],
                "buy_purpose": [r[1][1] if r[1] else None for r in rows],
                "sell": [r[2][0] if r[2] else None for r in rows],
                "sell_purpose": [r[2][1] if r[2] else None for r in rows],
                "buy_size": [r[1][2] if r[1] and len(r[1]) > 2 else None for r in rows],
                "sell_size": [r[2][2] if r[2] and len(r[2]) > 2 else None for r in rows],
                "running": fresh, "quoting": bool(quoting) if fresh else False,
                "message": message if fresh else "",
                "live_trading": bool(hb.get("live_trading")),
                # the strategy's bands (bps from the fair value), where it says
                "bands": _bands(hb) if fresh else None}

    def premium(self, s: data.Strategy, since_ms: int, bar_ms: int) -> Optional[dict]:
        """``{"t": [bar end ms], "v": [mean bps]}`` of the bot's own premium
        samples, per bar of *bar_ms*; minutes past the samples' hour from the
        panel's per-minute file. None: the bot keeps no such samples."""
        f = s.dir / BAND_SAMPLES_NAME
        try:
            st = f.stat()
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._prem_cache.get(s.key)
        if hit is None or hit[0] != sig:
            try:
                raw = json.loads(f.read_text(encoding="utf-8")).get("samples") or []
                samples = [(float(t), float(x)) for t, x in raw]
            except (OSError, ValueError, TypeError, AttributeError):
                samples = []
            minutes = self._premium_minutes(s, samples)
            hit = (sig, samples, minutes)
            with self._lock:
                self._prem_cache[s.key] = hit
        _sig, samples, minutes = hit
        first = samples[0][0] * 1000 if samples else None   # none yet (a restart)
        bars: dict[int, list] = {}
        if bar_ms >= 60_000:           # whole minutes: the kept means, then the samples'
            minutes = dict(minutes)
            # minutes nobody had the chart open for: the bot's own minute history
            for row in self._model_rows(s):
                mm = row[0] // 60_000
                x = (row[3] or {}).get("prem")
                if x is not None and mm not in minutes:
                    minutes[mm] = (x, 1)
            for m, (tot, n) in minutes.items():
                if m * 60_000 >= since_ms - bar_ms:
                    bars.setdefault(m * 60_000 // bar_ms, [0.0, 0])
                    b = bars[m * 60_000 // bar_ms]
                    b[0] += tot; b[1] += n
        else:
            for t, x in samples:
                if t * 1000 >= since_ms:
                    b = bars.setdefault(int(t * 1000) // bar_ms, [0.0, 0])
                    b[0] += x; b[1] += 1
        keys = sorted(k for k in bars if bars[k][1])
        return {"t": [min((k + 1) * bar_ms - 1, int(time.time() * 1000)) for k in keys],
                "v": [bars[k][0] / bars[k][1] for k in keys],
                "from_ms": first, "bar_ms": bar_ms}

    def fill_premium(self, s: data.Strategy, f: list) -> Optional[float]:
        """A fill's premium over the bot's fair value AT the fill: the bot's
        1 s sample of that second (else that minute's mean) plus the fill's
        distance from the venue mid booked with it. None without either."""
        mid = f[6] if len(f) > 6 else None
        with self._lock:
            hit = self._prem_cache.get(s.key)
        if not mid or hit is None:
            return None
        sig, samples, minutes = hit
        t = f[0] / 1000.0
        x = None
        if samples:
            import bisect
            ts = self._prem_ts.get(s.key)
            if ts is None or ts[0] != sig:
                ts = self._prem_ts[s.key] = (sig, [u for u, _ in samples])
            i = bisect.bisect_right(ts[1], t)
            near = [samples[j] for j in (i - 1, i) if 0 <= j < len(samples)]
            near = [p for p in near if abs(p[0] - t) <= 2.0]
            if near:
                x = min(near, key=lambda p: abs(p[0] - t))[1]
        if x is None:
            m = minutes.get(int(t // 60))
            x = m[0] / m[1] if m and m[1] else None
        return None if x is None else x + (f[2] / mid - 1.0) * 1e4

    def _premium_minutes(self, s: data.Strategy, samples: list) -> dict:
        """``{minute: (sum, n)}``: the panel's file of past minutes, updated
        with the whole minutes of *samples* (the newest, still filling, not)."""
        from .. import reporting
        f = reporting.report_dir(s.dir) / PREMIUM_1M_NAME
        try:
            kept = {int(k): tuple(v) for k, v in json.loads(f.read_text(encoding="utf-8")).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            kept = {}
        fresh: dict[int, list] = {}
        for t, x in samples:
            b = fresh.setdefault(int(t // 60), [0.0, 0])
            b[0] += x; b[1] += 1
        if fresh:
            newest = max(fresh)
            for m, (tot, n) in fresh.items():
                if m != newest and n >= 30:          # a whole minute of samples
                    kept[m] = (tot, n)
            cut = newest - int(LEVELS_MIN_KEPT_S // 60)
            kept = {m: v for m, v in kept.items() if m >= cut}
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.with_suffix(".tmp")
                tmp.write_text(json.dumps({str(m): list(v) for m, v in kept.items()}),
                               encoding="utf-8")
                os.replace(tmp, f)
            except OSError:
                pass
        out = dict(kept)
        if fresh:                                    # the minute under way too, as it is
            out[max(fresh)] = tuple(fresh[max(fresh)])
        return out

    def _model_rows(self, s: data.Strategy) -> list:
        """``(t_ms, None, None, model)`` from the bot's ``state_history.jsonl``
        (its figures, one row a minute), read again only when it changed."""
        from .. import reporting
        f = reporting.report_dir(s.dir) / HISTORY_NAME
        try:
            st = f.stat()
        except OSError:
            return []
        sig = (st.st_mtime_ns, st.st_size)
        hit = self._model_cache.get(s.key)
        if hit is not None and hit[0] == sig:
            return hit[1]
        cut = (time.time() - LEVELS_MIN_KEPT_S) * 1000
        out = []
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        docs = []
        for ln in lines:
            try:
                d = json.loads(ln)
                t = int(float(d["ts"]) * 1000)
                v = d.get("v") or {}
            except (ValueError, KeyError, TypeError):
                continue
            if t >= cut and isinstance(v, dict):
                docs.append((t, v))
        inverted = feed_inverted(v for _t, v in docs)
        for t, v in docs:
            m = model_of(v, inverted)
            # the minute's premium (bps over its fair value): fills the
            # premium chart's minutes the panel kept none of
            spread, fair = bars._num(v.get("spread")), m.get("fair")
            if spread is not None and fair:
                m["prem"] = spread / fair * 1e4
            if any(x is not None for x in m.values()):
                out.append((t, None, None, m))
        out.sort(key=lambda r: r[0])
        self._model_cache[s.key] = (sig, out)
        return out

    def history(self, ws, s: data.Strategy, window_s: int, tf_s: int = 0) -> dict:
        """What the page draws: ``{"feed": False}`` for a strategy not priced
        off the feed, else the gateway's history of the strategy's market
        (or ``error`` naming why there is none)."""
        f = bars.feed_of(s)
        if f is None:
            own = bars.own_model(s)
            if own is None:
                return {"feed": False}
            return self._own_history(s, own, window_s, tf_s)
        fine = window_s <= FINE_S
        tf_s = max(int(tf_s or 0), 0 if fine else 60)
        out = {"feed": True, "port": f["port"], "fair_symbol": f["symbol"],
               "venue": s.exchange, "symbol": s.symbol, "window": window_s, "tf": tf_s,
               "panel": bars.panel_options(s)}
        out["levels"] = self.levels(s, int((time.time() - window_s) * 1000),
                                    fine=fine, tf_ms=tf_s * 1000)
        out["fills"] = fills_since(s, time.time() - window_s)
        # a band bot's OWN premium, averaged per bar: the series its band is
        # made of, each sample taken with the fair value of that same moment
        # (the page's own mid / a fair value sampled up to a minute apart
        # jumps by CME's ticks: measured 0.67 bps sd vs 0.24)
        out["premium"] = self.premium(s, int((time.time() - window_s) * 1000),
                                      max(tf_s, 1 if fine else 60) * 1000)
        host = f.get("host") or "127.0.0.1"
        token = _token(ws, host, f["port"])
        lease = self._lease(f["port"], token, host)
        if not lease.connected:
            where = f"port {f['port']}" if host == "127.0.0.1" else f"{host}:{f['port']}"
            out["error"] = (f"the ATJ Feed gateway on {where} is not reachable "
                            f"({lease.reason or 'connecting'}): start it on the Gateways tab"
                            + ("" if host == "127.0.0.1" else " of its gateway host"))
            return out
        since = int((time.time() - window_s) * 1000)
        try:
            doc = lease.read("history", venue=s.exchange, symbol=s.symbol, since_ms=since,
                             minutes=not fine)
        except Exception as e:                               # noqa: BLE001
            out["error"] = f"the feed refused: {e}"
            return out
        # each fill's fair value 1 s later, from the FULL history (the page's
        # thinned samples shift as the window moves: an arrow would jump)
        # [t, side, px, size, fee, liq, fair 1 s later, premium over the bot's
        # fair value at the fill (bps, a band bot: its own 1 s sample of that
        # second plus the fill's distance from the mid it was booked against)]
        out["fills"] = [f[:6] + [fair_at(doc, f[0] + 1000), self.fill_premium(s, f[:8]),
                                 f[7], f[6]]
                        for f in out["fills"]]
        if tf_s > 0 and doc.get("t"):                       # the timeframe's bars
            keep = _bars(doc["t"], tf_s * 1000)
            for k in ("t", "fair", "bid", "ask"):
                col = doc.get(k) or []
                doc[k] = [col[i] for i in keep]
        n = len(doc.get("t") or [])
        step = max(1, -(-n // MAX_POINTS))
        for k in ("t", "fair", "bid", "ask"):
            col = doc.get(k) or []
            out[k] = col[::step] if step > 1 else col
            if step > 1 and n and (n - 1) % step:          # the latest sample always
                out[k].append(col[-1])
        out["trades"] = doc.get("trades") or []
        out["quote"] = doc.get("quote")
        out["n_used"] = doc.get("n_used")
        return out


    def _own_history(self, s: data.Strategy, own: dict, window_s: int, tf_s: int) -> dict:
        """:meth:`history` for a bot priced off its own oracle (no feed): the
        market's bid / ask and the oracle from the bot's heartbeat, sampled
        while a page polls; before that (and over 15 min) one row a minute
        from its own minute history (the mid only: no bid / ask kept)."""
        now = time.time()
        fine = window_s <= FINE_S
        tf_s = max(int(tf_s or 0), 0 if fine else 60)
        since = int((now - window_s) * 1000)
        out = {"feed": True, "own": True, "fair_symbol": own.get("symbol"),
               "fair_label": own.get("label"), "venue": s.exchange, "symbol": s.symbol,
               "window": window_s, "tf": tf_s, "panel": bars.panel_options(s)}
        out["levels"] = self.levels(s, since, fine=fine, tf_ms=tf_s * 1000)
        out["bb_levels"] = bb_levels(s)
        with self._lock:
            src = list(self._own.get(s.key, ()) if fine else self._own_min.get(s.key, ()))
        rows = [r for r in src if r[0] >= since]
        hist = [r for r in own_rows(self._history_docs(s)) if r[0] >= since]
        rows = merge_own(rows, hist)
        if tf_s > 0 and rows:
            rows = [rows[i] for i in _bars([r[0] for r in rows], tf_s * 1000)]
        step = max(1, -(-len(rows) // MAX_POINTS))
        if step > 1:
            rows = rows[::step] + ([rows[-1]] if (len(rows) - 1) % step else [])
        out.update({"t": [r[0] for r in rows], "fair": [r[1] for r in rows],
                    "bid": [r[2] for r in rows], "ask": [r[3] for r in rows],
                    "trades": [], "quote": s.symbol.split("/")[-1].split(":")[0]
                    if "/" in s.symbol else None, "n_used": None})
        doc = {"t": out["t"], "fair": out["fair"]}
        # the bot's fair value at the fill, where it booked one (bps over it:
        # the chart's frame); else the page estimates from its samples
        out["fills"] = [f[:6] + [fair_at(doc, f[0] + 1000),
                                 (f[2] / f[8] - 1.0) * 1e4 if len(f) > 8 and f[8] else None,
                                 f[7], f[6]]
                        for f in fills_since(s, now - window_s)]
        out["premium"] = None
        return out

    def _history_docs(self, s: data.Strategy) -> list:
        """``[(t_ms, values)]`` of the bot's ``state_history.jsonl`` (24 h),
        cached on the file's size and time."""
        from .. import reporting
        f = reporting.report_dir(s.dir) / HISTORY_NAME
        try:
            st = f.stat()
        except OSError:
            return []
        sig = (st.st_mtime_ns, st.st_size)
        hit = self._model_cache.get(("own", s.key))
        if hit is not None and hit[0] == sig:
            return hit[1]
        cut = (time.time() - LEVELS_MIN_KEPT_S) * 1000
        docs = []
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for ln in lines:
            try:
                d = json.loads(ln)
                t = int(float(d["ts"]) * 1000)
                v = d.get("v") or {}
            except (ValueError, KeyError, TypeError):
                continue
            if t >= cut and isinstance(v, dict):
                docs.append((t, v))
        docs.sort(key=lambda r: r[0])
        self._model_cache[("own", s.key)] = (sig, docs)
        return docs

    def usd_price(self, ws, s: data.Strategy) -> Optional[float]:
        """The feed's USD fair value of the strategy's coin, or None (not a
        feed strategy, the gateway down)."""
        f = bars.feed_of(s)
        if f is None:
            return None
        lease = self._lease(f["port"], _token(ws))
        if not lease.connected:
            return None
        base = str(f.get("symbol") or s.symbol or "").split("/")[0]
        try:
            snap = lease.read("snapshot", base=base)
        except Exception:                                    # noqa: BLE001
            return None
        px = snap.get("price") if isinstance(snap, dict) else None
        return float(px) if px else None


#: what a bot with its own fair value model reports in its state (``custom``),
#: kept beside its levels: its fair value in the market's terms and its
#: Bollinger band (premium of the market over that fair value, bps)
MODEL_KEYS = ("fair", "bb_lower_bps", "bb_mean_bps", "bb_upper_bps", "bb_std_bps")


#: a stretch longer than this with no row is a gap (the history is a row a
#: minute); one longer than BREAK_MS (half an hour) with none in the
#: history either is an outage: the lines stop there. Shorter: drawn across
GAP_MS = 90_000
BREAK_MS = 30 * 60_000


def fill_gaps(rows: list, history: list, now_ms: int) -> list:
    """*rows* (what this panel saw itself) with the bot's own minute *history*
    put in every stretch it did not see: before it opened, and any gap after
    (the panel busy, the bot restarted). Where neither has anything for over
    BREAK_MS, a row of no model and no orders, so the chart breaks there."""
    out, hist = [], sorted(history, key=lambda r: r[0])
    edges = [r[0] for r in rows] + [now_ms + 1]
    prev = None
    i = 0
    for k, edge in enumerate(edges):
        lo = float("-inf") if prev is None else prev + GAP_MS // 3
        if prev is None or edge - prev > GAP_MS:
            while i < len(hist) and hist[i][0] < edge - 30_000:
                if hist[i][0] > lo:
                    out.append(hist[i])
                i += 1
        if k < len(rows):
            out.append(rows[k])
        prev = edge
    out.sort(key=lambda r: r[0])
    broken = []
    for r in out:
        if broken and r[0] - broken[-1][0] > BREAK_MS:
            broken.append((broken[-1][0] + 1, None, None, {}))
        broken.append(r)
    return broken


def _bars(ts: list, tf_ms: int) -> list[int]:
    """The index of each bar's LAST sample (bars of *tf_ms*, on the clock)."""
    out = []
    for i, t in enumerate(ts):
        if out and ts[out[-1]] // tf_ms == t // tf_ms:
            out[-1] = i
        else:
            out.append(i)
    return out


def model_of(c: dict, inverted: Optional[bool] = None) -> dict:
    """The band's figures from a bot's state. With no reference (CME closed,
    the bot not on the feed backup then) its band is still kept: in bps of
    the ATJ Feed's price, so the chart draws it on. The feed is in its own
    terms: *inverted* (the state's own flag first) says whether the venue's
    are the other way round; not known: no fair value (never a wrong one)."""
    out = {k: bars._num(c.get(k)) for k in MODEL_KEYS}
    inv = c.get("inverted") if c.get("inverted") is not None else inverted
    if out["fair"] is None and inv is not None:
        feed = bars._num(c.get("feed"))
        if feed:
            fair = 1.0 / feed if inv else feed
            out["fair"] = fair
            for k in ("bb_lower", "bb_mean", "bb_upper"):
                x = bars._num(c.get(k))
                if x is not None and out[k + "_bps"] is None:
                    out[k + "_bps"] = x / fair * 1e4
    return out


def feed_inverted(rows) -> Optional[bool]:
    """Whether the feed is quoted the other way round from the venue, from
    states that carry both a fair value and the feed (their product is ~1
    when inverted); None: none does."""
    for v in rows:
        if v.get("inverted") is not None:
            return bool(v["inverted"])
        fair, feed = bars._num(v.get("fair")), bars._num(v.get("feed"))
        if fair and feed:
            return abs(fair * feed - 1.0) < abs(fair / feed - 1.0)
    return None


def own_sample(hb: dict, t_ms: int) -> Optional[tuple]:
    """``(t_ms, oracle, bid, ask)`` from a heartbeat of a bot priced off its
    own oracle (its state's ``oracle``, the venue's top of book), or None."""
    c = hb.get("custom") if isinstance(hb.get("custom"), dict) else {}
    ora = bars._num(c.get("oracle"))
    v = hb.get("venue") if isinstance(hb.get("venue"), dict) else {}
    top = v.get("top") if isinstance(v.get("top"), dict) else v      # the engine's: at its top
    bid, ask = bars._num(top.get("bid")), bars._num(top.get("ask"))
    if not ora or not bid or not ask:
        return None
    return (int(t_ms), ora, bid, ask)


def merge_own(live: list, hist: list, gap_ms: int = GAP_MS) -> list:
    """The panel's own samples (*live*) with the bot's minute history put in
    every stretch they miss: before the first, and wherever no page polled
    for over *gap_ms* (the lines were drawn flat across it)."""
    import bisect
    ts = sorted(r[0] for r in live)
    out = list(live)
    for r in hist:
        i = bisect.bisect_left(ts, r[0])
        before = ts[i - 1] if i > 0 else None
        after = ts[i] if i < len(ts) else None
        if (before is None or r[0] - before > 60_000) and \
                (after is None or after - r[0] > 60_000) and \
                (before is None or after is None or after - before > gap_ms):
            out.append(r)
    out.sort(key=lambda r: r[0])
    return out


def bb_levels(s: data.Strategy) -> list:
    """The sigma multiples a band bot enters at (its state's ``bb_levels``,
    e.g. ``[1, 2]``): the page draws mean +/- each, beside its band."""
    _age, hb = data.heartbeat(s)
    c = hb.get("custom") if isinstance(hb, dict) and isinstance(hb.get("custom"), dict) else {}
    out = []
    for x in c.get("bb_levels") or []:
        v = bars._num(x)
        if v and v > 0:
            out.append(v)
    return out


def own_rows(docs) -> list:
    """``[(t_ms, oracle, mid, mid)]`` from the bot's minute history rows: the
    oracle, and the venue's mid from its fair value and the fair value's
    distance from the mid (``centre_vs_venue_bps``) — no bid / ask kept."""
    out = []
    for t, v in docs:
        ora, fair = bars._num(v.get("oracle")), bars._num(v.get("fair"))
        gap = bars._num(v.get("centre_vs_venue_bps"))
        if not ora or not fair or gap is None:
            continue
        mid = fair / (1.0 + gap / 1e4)
        out.append((t, ora, mid, mid))
    return out


def _model(hb: dict) -> Optional[dict]:
    c = hb.get("custom") if isinstance(hb.get("custom"), dict) else {}
    out = model_of(c)
    return out if any(v is not None for v in out.values()) else None


def _bands(hb: dict) -> Optional[dict]:
    """``{"entry": bps, "exit": bps}`` from the bot's own state, or None."""
    c = hb.get("custom") if isinstance(hb.get("custom"), dict) else {}
    entry, exit_ = bars._num(c.get("entry_bps")), bars._num(c.get("exit_bps"))
    if entry is None and exit_ is None:
        half = bars._num(c.get("half_spread_bps"))          # an older feed maker
        entry = exit_ = half
    return None if entry is None else {"entry": entry, "exit": exit_ if exit_ is not None else entry}


def fair_at(doc: dict, t_ms: int) -> Optional[float]:
    """The fair value of the last sample at or before *t_ms* (None before the
    first, or past the last: not yet known)."""
    import bisect
    ts, fair = doc.get("t") or [], doc.get("fair") or []
    if not ts or t_ms > ts[-1]:
        return None
    i = bisect.bisect_right(ts, t_ms) - 1
    return fair[i] if i >= 0 else None


def fills_since(s: data.Strategy, since_ts: float) -> list:
    """The strategy's own fills on its market since *since_ts*:
    ``[t_ms, side, price, amount, fee_usd, maker|taker, venue mid at the fill,
    venue mid 1 s later]`` each (either mid None where not recorded)."""
    from .. import reporting
    try:
        rows = reporting.Report(s.dir).fills(since_ts)
    except Exception:                                        # noqa: BLE001
        return []
    out = []
    for f in rows:
        px, amt, ts = bars._num(f.get("price")), bars._num(f.get("amount")), bars._num(f.get("ts"))
        side = str(f.get("side") or "").lower()
        if px is None or amt is None or ts is None or side not in ("buy", "sell"):
            continue
        if f.get("symbol") and f.get("symbol") != s.symbol:
            continue
        out.append([int(ts * 1000), side, px, abs(amt), bars._num(f.get("fee_usd")),
                    str(f.get("taker_or_maker") or ""), bars._num(f.get("mark_venue")),
                    bars._num(f.get("mark_venue_1s")), bars._num(f.get("fair"))])
    return out


def _token(ws, host: str = "127.0.0.1", port: int = 0) -> str:
    """The feed gateway's token, by NAME from the workspace's env file (a
    REMOTE gateway's own, :mod:`atjte.gateways.remote`); never logged,
    never sent to the page."""
    try:
        env = credentials.parse_env_text(ws.env_file.read_text(encoding="utf-8"))
    except OSError:
        env = {}
    from ..gateways import remote
    if not remote.is_loopback(host):
        r = remote.find(host, port, ws)
        if r is not None:
            return env.get(r.token_name, "") or os.environ.get(r.token_name, "")
    return env.get(TOKEN_NAME, "") or os.environ.get(TOKEN_NAME, "")


def _lease(port: int, token: str, host: str = "127.0.0.1"):
    from ..gateways.hyperliquid.client import HlGatewayClient
    return HlGatewayClient(f"panel_feed_{os.getpid()}", "", "", host=host, port=port,
                           token=token,
                           dms_s=60.0, readonly=True, request_timeout_s=5.0)


READER: Optional[FeedReader] = None


def reader() -> FeedReader:
    global READER
    if READER is None:
        READER = FeedReader()
    return READER
