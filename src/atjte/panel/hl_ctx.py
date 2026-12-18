"""Hyperliquid's public market figures for a perp: the current FUNDING rate
and the ORACLE price (2026-12-18, for the POSITIONS table: the funding next
to the futures' implied rate).

One ``metaAndAssetCtxs`` read of Hyperliquid's public info API gives every
perp of a dex (the main one, or a HIP-3 dex such as ``xyz``): ``funding`` is
the rate of the coming hourly payment (a fraction of the position's value;
longs pay when > 0) and ``oraclePx`` the index the perp is held to. Public,
no keys, nothing about the account is sent.

Read on a thread of its own, at most every :data:`TTL_S` per dex: :func:`get`
never waits on the network; it returns the last figures (None until the
first read, or once they are older than :data:`MAX_AGE_S`).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Callable, Optional

INFO_URL = "https://api.hyperliquid.xyz/info"
#: how often a dex is read while the panel asks for it
TTL_S = 30.0
#: older figures are not shown
MAX_AGE_S = 300.0
TIMEOUT_S = 5.0
#: hourly payments: the funding rate x this = the rate a year
HOURS_A_YEAR = 24 * 365

_lock = threading.Lock()
#: dex -> {"t": read at, "coins": {coin: ctx}}
_cache: dict[str, dict] = {}
#: dex -> when its last read started (one read in flight per dex)
_asked: dict[str, float] = {}


def _post(dex: str) -> dict:
    """{coin: {"funding": fraction an hour, "oracle": price}} of one dex."""
    body = {"type": "metaAndAssetCtxs"}
    if dex:
        body["dex"] = dex
    req = urllib.request.Request(INFO_URL, json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:     # noqa: S310 (fixed https)
        meta, ctxs = json.loads(r.read())
    out = {}
    for u, c in zip(meta.get("universe") or (), ctxs or ()):
        try:
            out[str(u["name"])] = {"funding": float(c["funding"]),
                                   "oracle": float(c["oraclePx"])}
        except (KeyError, TypeError, ValueError):
            continue
    return out


#: the reader (tests replace it)
fetch: Callable[[str], dict] = _post


def coin_of(symbol: str) -> tuple[str, str]:
    """``XYZ-SP500/USDC:USDC`` -> (``xyz``, ``xyz:SP500``); ``BTC/USDC:USDC``
    -> ("", ``BTC``): the dex and Hyperliquid's coin name."""
    base = str(symbol or "").split("/")[0].strip()
    if "-" in base:
        dex, name = base.split("-", 1)
        return dex.lower(), f"{dex.lower()}:{name.upper()}"
    return "", base.upper()


def _read(dex: str) -> None:
    try:
        coins = fetch(dex)
    except Exception:                                     # noqa: BLE001 (offline: keep the last)
        return
    with _lock:
        _cache[dex] = {"t": time.time(), "coins": coins}


def get(symbol: str, now: Optional[float] = None) -> Optional[dict]:
    """``{"funding_h", "funding_yr", "oracle", "age_s"}`` of a Hyperliquid
    perp, from the last read; a new read starts in the background when it
    is due. None while nothing recent is known."""
    dex, coin = coin_of(symbol)
    if not coin:
        return None
    now = time.time() if now is None else now
    with _lock:
        c = _cache.get(dex)
        due = (c is None or now - c["t"] >= TTL_S) and now - _asked.get(dex, 0.0) >= TTL_S
        if due:
            _asked[dex] = now
    if due:
        threading.Thread(target=_read, args=(dex,), name=f"hl-ctx-{dex or 'main'}",
                         daemon=True).start()
    if c is None or now - c["t"] > MAX_AGE_S:
        return None
    x = c["coins"].get(coin)
    if x is None:
        return None
    return {"funding_h": x["funding"], "funding_yr": x["funding"] * HOURS_A_YEAR,
            "oracle": x["oracle"], "age_s": max(now - c["t"], 0.0)}


def reset() -> None:
    """Forget every read (tests)."""
    with _lock:
        _cache.clear()
        _asked.clear()
