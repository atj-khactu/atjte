"""Line charts in the terminal: a series drawn in braille (2 × 4 dots a
cell), with a value axis on the left, a time axis under it and optional
MARKERS (▲ buys, ▼ sells) on the line. Pure: ``(values, width, height) →``
a Rich :class:`Text`.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Optional

from rich.text import Text

BRAILLE = 0x2800
# dot bits by (x 0..1, y 0..3), y from the top
_DOT = {(0, 0): 0x01, (0, 1): 0x02, (0, 2): 0x04, (0, 3): 0x40,
        (1, 0): 0x08, (1, 1): 0x10, (1, 2): 0x20, (1, 3): 0x80}


def fmt(v: float) -> str:
    a = abs(v)
    if a >= 1e6:
        return f"{v / 1e6:,.2f}M"
    if a >= 1e4:
        return f"{v:,.0f}"
    if a >= 100:
        return f"{v:,.1f}"
    if a >= 1:
        return f"{v:,.2f}"
    return f"{v:.4g}"


def _resample(ts: list[float], vs: list[float], n: int) -> tuple[list[float], list[float]]:
    """At most *n* points: the last value of each of *n* equal time slices."""
    if len(vs) <= n:
        return ts, vs
    t0, t1 = ts[0], ts[-1]
    span = (t1 - t0) or 1.0
    out_t, out_v = [], []
    j = 0
    for i in range(n):
        edge = t0 + span * (i + 1) / n
        last = None
        while j < len(ts) and ts[j] <= edge + 1e-9:
            last = vs[j]
            j += 1
        if last is not None:
            out_t.append(edge)
            out_v.append(last)
    return out_t, out_v


def line(ts: list[float], vs: list[float], width: int, height: int, *,
         color: str = "#00ffc2", markers: Optional[list[tuple[float, float, str]]] = None,
         zero: bool = False, title: str = "",
         x_range: Optional[tuple[float, float]] = None,
         y_range: Optional[tuple[float, float]] = None) -> Text:
    """*vs* over *ts* in a ``width`` × ``height`` cell box (axes included).
    ``markers``: ``(ts, value, 'buy' | 'sell')``; ``zero`` draws the 0 line.
    ``x_range`` / ``y_range`` fix the axes (a replay drawn up to its cursor
    keeps the whole period's scale)."""
    pts = [(t, v) for t, v in zip(ts, vs) if v is not None and math.isfinite(v)]
    if len(pts) < 2 or width < 20 or height < 4:
        return Text("not enough data to draw" if len(pts) < 2 else "", style="#9e9e9e")
    ts, vs = [p[0] for p in pts], [p[1] for p in pts]
    lo, hi = (min(vs), max(vs)) if y_range is None else (min(y_range), max(y_range))
    if zero:
        lo, hi = min(lo, 0.0), max(hi, 0.0)
    if hi - lo < 1e-12:
        hi, lo = hi + 1, lo - 1
    pad = (hi - lo) * 0.04
    lo, hi = lo - pad, hi + pad
    axis_w = max(len(fmt(hi)), len(fmt(lo)), len(fmt((hi + lo) / 2))) + 1
    cols = max(8, width - axis_w - 1)
    rows = max(2, height - 1 - (1 if title else 0))
    dots_w, dots_h = cols * 2, rows * 4
    t0, t1 = (ts[0], ts[-1]) if x_range is None else (x_range[0], max(x_range[1], ts[-1]))
    span = (t1 - t0) or 1.0
    rts, rvs = _resample(ts, vs, max(2, int(round(dots_w * (ts[-1] - t0) / span))))
    cells = [[0] * cols for _ in range(rows)]

    def to_xy(t, v):
        x = int(round((t - t0) / span * (dots_w - 1)))
        y = int(round((hi - v) / (hi - lo) * (dots_h - 1)))
        return min(max(x, 0), dots_w - 1), min(max(y, 0), dots_h - 1)

    def dot(x, y):
        cells[y // 4][x // 2] |= _DOT[(x % 2, y % 4)]

    prev = None
    for t, v in zip(rts, rvs):
        x, y = to_xy(t, v)
        if prev is not None:                       # join to the previous point
            px, py = prev
            steps = max(abs(x - px), abs(y - py), 1)
            for s in range(1, steps + 1):
                dot(px + (x - px) * s // steps, py + (y - py) * s // steps)
        else:
            dot(x, y)
        prev = (x, y)
    zero_row = None
    if lo < 0 < hi:
        zero_row = to_xy(t0, 0.0)[1] // 4
    marks: dict[tuple[int, int], str] = {}
    for mt, mv, side in markers or []:
        if mt < t0 or mt > t1 or mv is None:
            continue
        x, y = to_xy(mt, mv)
        key = (y // 4, x // 2)
        marks[key] = side if marks.get(key, side) == side else "both"
    out = Text()
    if title:
        out.append(title + "\n", style="bold #b3b3b3")
    for r in range(rows):
        label = ""
        if r == 0:
            label = fmt(hi)
        elif r == rows - 1:
            label = fmt(lo)
        elif r == rows // 2:
            label = fmt(hi - (hi - lo) * (r + 0.5) / rows)
        out.append(label.rjust(axis_w - 1) + " ", style="#6f6f6f")
        out.append("│" if r != zero_row else "┤", style="#3a3a3a")
        for c in range(cols):
            m = marks.get((r, c))
            if m:
                out.append({"buy": "▲", "sell": "▼"}.get(m, "◆"),
                           style={"buy": "bold #00ffc2", "sell": "bold #ff6b6b"}.get(m, "#fbbf24"))
            elif cells[r][c]:
                out.append(chr(BRAILLE + cells[r][c]), style=color)
            elif r == zero_row:
                out.append("·", style="#3a3a3a")
            else:
                out.append(" ")
        out.append("\n")
    # the time axis: first, middle, last
    out.append(" " * axis_w + "└", style="#3a3a3a")
    axis = [" "] * cols
    for short in (False, True):                  # the long form, else a shorter one
        labels = [_tlabel(t, span, short) for t in (t0, t0 + span / 2, t1)]
        if len(labels[0]) + len(labels[2]) + 2 <= cols or short:
            break
    placed = [(0, labels[0])]
    if len(labels[0]) + len(labels[2]) + 2 <= cols:
        placed.append((cols - len(labels[2]), labels[2]))
        mid = cols // 2 - len(labels[1]) // 2      # the middle one only with room around it
        if mid >= len(labels[0]) + 2 and mid + len(labels[1]) + 2 <= cols - len(labels[2]):
            placed.append((mid, labels[1]))
    for pos, lab in placed:
        for i, ch in enumerate(lab):
            if 0 <= pos + i < cols:
                axis[pos + i] = ch
    out.append("".join(axis), style="#6f6f6f")
    return out


def _tlabel(ts: float, span: float, short: bool = False) -> str:
    d = datetime.fromtimestamp(ts, timezone.utc)
    if span < 5 * 86400:
        return d.strftime("%H:%M" if short else "%d %b %H:%M")
    return d.strftime("%d %b" if short else "%Y-%m-%d")
