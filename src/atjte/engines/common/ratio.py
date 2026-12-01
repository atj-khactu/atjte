"""The HEDGE_RATIO sanity check: the configured k must match the prices.

k (``HEDGE_RATIO``) sizes every MT5 hedge — k MT5 units per venue unit — and
prices every quote at k × MT5 + level. The prices themselves say what k must
be: ``venue mid ÷ MT5 mid`` (a GLDX share at 397.6 against XAUUSD at 4,340 is
k ≈ 0.0916). A k typed a decimal place off, or inverted (10.9 for 0.0916),
would hedge every fill 10× too much or too little, so both the engine (at
start, and on every pass) and the control panel (before it saves a k) ask
:func:`mismatch` the same question.

The tolerance is wide on purpose — ±10% by default
(``HEDGE_RATIO_TOLERANCE``): an ETF's premium or discount, a perp's basis and
a token's premium all stay well inside it, while the mistakes it exists for
(10×, 1/10×, an inversion, ounces for grams at 31×) are 90% to thousands of
percent off. It is a guard against a wrong UNIT, not a fine calibration: the
strategies' own spread windows do that.

Pure: no I/O, no engine import — the panel imports it too.
"""

from __future__ import annotations

import math
from typing import Optional

#: the default ``HEDGE_RATIO_TOLERANCE`` (a fraction of the implied ratio)
DEFAULT_TOLERANCE = 0.10


def implied(venue_px, mt5_px) -> Optional[float]:
    """``venue_px / mt5_px`` — the k the prices imply — or None when either
    price is missing, not a number, or not positive."""
    try:
        v, m = float(venue_px), float(mt5_px)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(v) and math.isfinite(m)) or v <= 0 or m <= 0:
        return None
    return v / m


def deviation(k: float, implied_k: float) -> float:
    """``k / implied − 1`` — +0.05 is 5% above the prices."""
    return float(k) / float(implied_k) - 1.0


def mismatch(k, implied_k: Optional[float], tolerance: Optional[float],
             prices: str = "") -> Optional[str]:
    """None when ``k`` is within ``tolerance`` of ``implied_k`` (or the check
    is off: tolerance None), else the operator's message — what k is, what
    the prices imply, how far off and which way, and the likely slip (an
    inversion, a decimal place). ``prices`` is an optional
    ``"GLDX 397.6 / XAUUSD 4,340.1"`` to quote in it. An unknown
    ``implied_k`` is not a match: the caller decides what "cannot verify"
    means for it."""
    if tolerance is None:
        return None
    if implied_k is None or not implied_k > 0:
        return "the prices needed to check it are not available"
    k = float(k)
    dev = deviation(k, implied_k)
    if abs(dev) <= float(tolerance):
        return None
    factor = k / implied_k
    how = (f"{factor:.3g}× too high" if factor > 1 else f"{1 / factor:.3g}× too low")
    hint = ""
    if abs(deviation(1.0 / k, implied_k)) <= tolerance:
        hint = f" — it looks INVERTED (1/k = {1 / k:.4g})"
    else:
        for n in (-3, -2, -1, 1, 2, 3):
            if abs(deviation(k * 10.0 ** n, implied_k)) <= tolerance:
                hint = f" — a decimal place slip ({abs(n)} place{'s' if abs(n) > 1 else ''})"
                break
    src = f" ({prices})" if prices else ""
    return (f"HEDGE_RATIO {k:g} does not match the prices: they imply "
            f"{implied_k:.4g}{src}, so k is {how}{hint}. Did you mean "
            f"{implied_k:.4g}? (tolerance ±{float(tolerance) * 100:g}%)")


def describe(k, implied_k: Optional[float]) -> str:
    """One line for a log or a dialog: ``k 0.0916 vs implied 0.0917 (−0.1%)``."""
    if implied_k is None:
        return f"k {float(k):g} (no prices to compare)"
    return (f"k {float(k):g} vs implied {implied_k:.4g} "
            f"({deviation(k, implied_k) * 100:+.1f}%)")


# ── the FITTED ratio (HEDGE_RATIO_FIT_SYMBOL) ────────────────────────────────
def _closes(bars) -> dict:
    """``{bar time: close}`` of MT5-shaped bars (``time`` in s, ``close``),
    keeping only finite, positive closes."""
    out = {}
    for b in bars or ():
        try:
            t, c = int(b["time"]), float(b["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(c) and c > 0:
            out[t] = c
    return out


def fit_through_origin(y_bars, x_bars, min_points: int = 2) -> Optional[dict]:
    """The least-squares k in ``y ≈ k × x`` over the bars both series have
    (joined by bar time): ``k = Σxy / Σx²``. Returns ``{"k", "n", "rmse",
    "rel_rmse", "first", "last"}`` (rmse in y's units, rel_rmse = rmse / mean
    y, first / last the joined bar times), or None with fewer than
    ``min_points`` joined bars."""
    ys, xs = _closes(y_bars), _closes(x_bars)
    ts = sorted(set(ys) & set(xs))
    if len(ts) < max(2, int(min_points)):
        return None
    sxy = sum(ys[t] * xs[t] for t in ts)
    sxx = sum(xs[t] * xs[t] for t in ts)
    if not sxx > 0:
        return None
    k = sxy / sxx
    sse = sum((ys[t] - k * xs[t]) ** 2 for t in ts)
    rmse = math.sqrt(sse / len(ts))
    mean_y = sum(ys[t] for t in ts) / len(ts)
    return {"k": k, "n": len(ts), "rmse": rmse,
            "rel_rmse": rmse / mean_y if mean_y > 0 else None,
            "first": ts[0], "last": ts[-1]}


def fit_change_ok(new_k: float, old_k: float, max_change: Optional[float]) -> bool:
    """True when a new fit is within ``max_change`` (a fraction) of the
    running k — or the check is off (None / 0)."""
    if not max_change:
        return True
    return abs(float(new_k) / float(old_k) - 1.0) <= float(max_change)
