"""Pure helpers for the RECORDED spread series (no I/O, no engine state).

- :class:`SpikeFilter` — the engine's 1 s sample filter: a sample far from
  the median of the last kept ones is a spike, unless the move lasts long
  enough to be a new level.
- :func:`drop_spikes` — the same rule over a finished series (backfilled
  1-min closes): a close far from the median of its neighbours.
- :func:`bridged_cutoff` — how far back a window of TRADED time reaches when
  gaps in the series (a weekend, the daily break) do not count as time.
"""

from __future__ import annotations

import statistics
from collections import deque
from typing import Iterable, Optional, Sequence


class SpikeFilter:
    """``check(t, v)`` says whether a sample is a spike: further than
    ``max_dev`` from the median of the last ``window`` KEPT samples. A run of
    spikes that lasts ``confirm_s`` is a new level: the reference restarts
    from it and it is kept from then on. ``keep(t, v)`` records a kept
    sample (called at the sampling cadence only, so the reference is ``window``
    samples, not passes). ``max_dev`` 0 = off: nothing is a spike."""

    def __init__(self, max_dev: float, window: int = 60, confirm_s: float = 30.0) -> None:
        self.max_dev = float(max_dev or 0.0)
        self.confirm_s = float(confirm_s)
        self.ref: deque[float] = deque(maxlen=max(int(window), 3))
        self.since: Optional[float] = None       # start of the current spike run
        self._median: Optional[float] = None     # cached until ref changes

    def seed(self, values: Iterable[float]) -> None:
        """Start from known-good history (the reloaded samples)."""
        for v in values:
            self.ref.append(float(v))
        self._median = None

    def median(self) -> Optional[float]:
        if not self.ref:
            return None
        if self._median is None:
            self._median = statistics.median(self.ref)
        return self._median

    def check(self, t: float, v: float) -> bool:
        """True when ``v`` is a spike to leave out."""
        if not self.max_dev:
            return False
        med = self.median()
        if med is None or abs(v - med) <= self.max_dev:
            self.since = None
            return False
        if self.since is None:
            self.since = t
        if t - self.since < self.confirm_s:
            return True
        # it lasted: a new level, the reference restarts from here
        self.ref.clear()
        self._median = None
        self.since = None
        return False

    def keep(self, v: float) -> None:
        self.ref.append(float(v))
        self._median = None


def drop_spikes(series: Sequence[tuple[float, float]], max_dev: float,
                half_window: int = 15) -> tuple[list[tuple[float, float]], int]:
    """``(kept, dropped)``: each ``(ts, value)`` further than ``max_dev`` from
    the median of up to ``half_window`` neighbours on each side is dropped.
    ``max_dev`` 0 = keep all."""
    pts = list(series)
    if not max_dev or len(pts) < 3:
        return pts, 0
    vals = [v for _, v in pts]
    kept = []
    for i, (ts, v) in enumerate(pts):
        nb = vals[max(0, i - half_window):i] + vals[i + 1:i + 1 + half_window]
        if nb and abs(v - statistics.median(nb)) > max_dev:
            continue
        kept.append((ts, v))
    return kept, len(pts) - len(kept)


def bridged_cutoff(stamps_newest_first: Iterable[float], now: float, span_s: float,
                   gap_s: float, max_gap_s: float) -> float:
    """The oldest timestamp a window of ``span_s`` seconds of TRADED time
    reaches back to. Walking from ``now`` through the series' timestamps
    (newest first), a step longer than ``gap_s`` is a gap in the data (the
    market closed): it does not count as time, so Friday's samples still
    belong to Monday's window. A single gap longer than ``max_gap_s`` ends
    the window there (data that old is not bridged). Returns ``-inf`` when
    the whole series fits."""
    prev = float(now)
    active = 0.0
    for ts in stamps_newest_first:
        d = prev - float(ts)
        if d > gap_s:
            if d > max_gap_s:
                return prev
        else:
            active += max(d, 0.0)
        if active >= span_s:
            return float(ts)
        prev = float(ts)
    return float("-inf")
