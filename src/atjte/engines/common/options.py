"""Options on futures, pure: Black-76 prices and Greeks, the implied
volatility of a quoted price, and the realized volatility of a price series.

Black-76 prices a EUROPEAN option on a future. COMEX gold options (OG) are
American; on a future, early exercise is worth little while the option is
not deep in the money, so Black-76's delta and gamma are the standard
hedging approximation (the price itself is a lower bound).

Units: ``F`` and ``K`` in the future's price, ``t`` in YEARS, ``r`` and
``sigma`` as fractions (0.04, 0.20). Greeks are per ONE unit of the
underlying (an OG contract is 100 oz: multiply by 100 per contract):
``delta`` per unit of F, ``gamma`` per unit of F per unit of F, ``vega``
per 1.00 of sigma (divide by 100 for one vol point), ``theta`` per YEAR
(divide by 365 for a calendar day).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional

#: the implied-volatility search range (fractions)
IV_MIN, IV_MAX = 1e-4, 5.0
SECONDS_PER_YEAR = 365.0 * 86400.0


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _right(right: str) -> str:
    r = str(right or "").strip().lower()[:1]
    if r not in ("c", "p"):
        raise ValueError(f"option right {right!r}: call / put (C / P)")
    return r


@dataclass(frozen=True)
class Greeks:
    price: float
    delta: float
    gamma: float
    vega: float
    theta: float


def black76(F: float, K: float, t: float, sigma: float, r: float = 0.0,
            right: str = "call") -> Greeks:
    """Price and Greeks of a European option on a future. At or past expiry
    (``t`` <= 0) or with no volatility: the discounted intrinsic value, delta
    0 / ±1, no gamma, vega or theta."""
    rt = _right(right)
    F, K, t, sigma, r = float(F), float(K), float(t), float(sigma), float(r)
    if F <= 0 or K <= 0:
        raise ValueError(f"black76: F {F} and K {K} must be > 0")
    if t <= 0 or sigma <= 0:
        df = math.exp(-r * max(t, 0.0))
        itm = (F > K) if rt == "c" else (F < K)
        intrinsic = max(F - K, 0.0) if rt == "c" else max(K - F, 0.0)
        delta = (df if itm else 0.0) * (1.0 if rt == "c" else -1.0)
        return Greeks(df * intrinsic, delta, 0.0, 0.0, 0.0)
    df = math.exp(-r * t)
    st = sigma * math.sqrt(t)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * t) / st
    d2 = d1 - st
    pdf = _norm_pdf(d1)
    if rt == "c":
        price = df * (F * _norm_cdf(d1) - K * _norm_cdf(d2))
        delta = df * _norm_cdf(d1)
    else:
        price = df * (K * _norm_cdf(-d2) - F * _norm_cdf(-d1))
        delta = -df * _norm_cdf(-d1)
    gamma = df * pdf / (F * st)
    vega = df * F * pdf * math.sqrt(t)
    theta = -df * F * pdf * sigma / (2.0 * math.sqrt(t)) + r * price
    return Greeks(price, delta, gamma, vega, theta)


def implied_vol(price: float, F: float, K: float, t: float, r: float = 0.0,
                right: str = "call", tol: float = 1e-7) -> Optional[float]:
    """The sigma at which Black-76 prices ``price``; None when no sigma in
    [IV_MIN, IV_MAX] does (a price at or under the discounted intrinsic
    value, or above the discounted forward / strike)."""
    rt = _right(right)
    if price is None or not price > 0 or t <= 0 or F <= 0 or K <= 0:
        return None
    lo, hi = IV_MIN, IV_MAX
    p_lo = black76(F, K, t, lo, r, rt).price
    p_hi = black76(F, K, t, hi, r, rt).price
    if not p_lo < price < p_hi:
        return None
    for _ in range(200):                    # bisection: monotone in sigma
        mid = 0.5 * (lo + hi)
        if black76(F, K, t, mid, r, rt).price < price:
            lo = mid
        else:
            hi = mid
        if hi - lo < tol:
            break
    return 0.5 * (lo + hi)


def years_to(expiry_ts: float, now_ts: float) -> float:
    """Calendar years from ``now_ts`` to ``expiry_ts`` (epoch seconds), >= 0."""
    return max(float(expiry_ts) - float(now_ts), 0.0) / SECONDS_PER_YEAR


def nearest_strike(strikes: Iterable[float], F: float) -> Optional[float]:
    """The listed strike closest to ``F`` (the lower one on a tie)."""
    best = None
    for k in strikes:
        k = float(k)
        if best is None or abs(k - F) < abs(best - F) - 1e-12 or (
                abs(abs(k - F) - abs(best - F)) <= 1e-12 and k < best):
            best = k
    return best


def realized_vol(prices: list[tuple[float, float]], min_points: int = 10) -> Optional[float]:
    """Annualized realized volatility of ``[(ts, price), ...]`` (oldest
    first): the root mean square of log returns, scaled by each return's own
    interval (a series with gaps is not inflated or shrunk by them). None
    with fewer than ``min_points`` returns."""
    var_sum, time_sum, n = 0.0, 0.0, 0
    prev = None
    for ts, p in prices:
        if p is None or p <= 0:
            continue
        if prev is not None and ts > prev[0]:
            ret = math.log(p / prev[1])
            var_sum += ret * ret
            time_sum += ts - prev[0]
            n += 1
        prev = (ts, p)
    if n < min_points or time_sum <= 0:
        return None
    return math.sqrt(var_sum / time_sum * SECONDS_PER_YEAR)
