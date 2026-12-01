"""OKX connector (CCXT ``okx`` — USDT / USDC-margined perpetual swaps such as
``XAU/USDT:USDT`` = ``XAU-USDT-SWAP``).

Reached through the CCXT gateway only (``atjte-gateway --new NAME --venue
okx``): the gateway's venue side and the bot's ``CcxtGatewayClient`` are both
built on this class (:func:`atjte.clients.client_class_for`), so the margin
read below is served by the gateway's ``fetch_balance``.

Credentials: an OKX API key, its secret AND its passphrase (``okx_key`` /
``okx_secret`` / ``okx_password`` in the gateway's ``gateway.env``), with
Read + Trade permission — never Withdraw.

Units: ``amount`` / ``size`` are CONTRACTS of ``ctVal`` base units (CCXT's
``contractSize``: XAU-USDT-SWAP 0.001 oz, BTC-USDT-SWAP 0.01 BTC, measured
2026-11-20); the engine converts (:class:`atjte.engines.arb.venue.Venue`).
The account must be in ONE-WAY position mode (the gateway refuses to start
otherwise: :func:`atjte.gateways.ccxt.upstream.check_okx_account`).

Margin: :meth:`flex_account` maps OKX's balance (``GET
/api/v5/account/balance``) to the flex-account names the engine speaks. The
figures of the SETTLEMENT currency's row (``details``) are used: its
``availEq`` (available equity: what new margin can draw on — present in the
futures / multi-currency / portfolio modes), else ``availBal``; its ``imr`` /
``mmr``; ``eq`` as the margin equity. ``totalEq`` (USD) is the portfolio
value. UNVERIFIED against a funded account (no keys on 2026-11-20): the
field names are OKX's documented ones.
"""

from __future__ import annotations

from typing import Optional

from .base import Account, Margin
from .ccxt_client import CCXTClient


def _num(v) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


#: what a USD-settled OKX contract's margin is drawn in, in this order
USD_SETTLE = ("USDC", "USDT")


def okx_margin_block(balance: dict, ccy: str) -> dict:
    """CCXT's ``fetch_balance`` of an OKX trading account -> the engine's
    flex-account names, for the settlement currency ``ccy`` (USDT / USDC).
    Pure, so it is tested on recorded shapes."""
    info = (balance or {}).get("info") or {}
    rows = info.get("data") or [{}]
    acct = rows[0] if rows and isinstance(rows[0], dict) else {}
    details = {str(d.get("ccy") or "").upper(): d for d in acct.get("details") or []
               if isinstance(d, dict)}
    ccy = (ccy or "").upper()
    if ccy == "USD" and "USD" not in details:
        # a USD-settled ("UM") contract — the EEA X-Perp — settles in a
        # stablecoin per ACCOUNT: USDC on an EEA account (its account
        # instruments, 2026-11-20), else USDT
        ccy = next((c for c in USD_SETTLE if c in details),
                   next((c for c in USD_SETTLE
                         if ((balance or {}).get("total") or {}).get(c)), ccy))
    det = details.get(ccy, {})
    free = (balance.get("free") or {}).get(ccy)
    total = (balance.get("total") or {}).get(ccy)
    used = (balance.get("used") or {}).get(ccy)
    avail = _num(det.get("availEq"))
    if avail is None:
        avail = _num(det.get("availBal"))
    if avail is None:
        avail = _num(free)
    equity = _num(det.get("eq"))
    if equity is None:
        equity = _num(total)
    im = _num(det.get("imr"))
    if im is None:
        im = _num(acct.get("imr"))
    if im is None:
        im = _num(used)
    return {"availableMargin": avail, "marginEquity": equity,
            "portfolioValue": _num(acct.get("totalEq")) or equity,
            "initialMargin": im,
            "maintenanceMargin": _num(det.get("mmr")) if det.get("mmr") not in (None, "")
            else _num(acct.get("mmr")),
            "totalUnrealized": _num(det.get("upl")) if det.get("upl") not in (None, "")
            else _num(acct.get("upl")),
            "balanceValue": _num(det.get("cashBal")),
            "currency": ccy, "_unified": balance}


class OkxClient(CCXTClient):
    exchange_id = "okx"

    def flex_account(self) -> dict:
        """The margin figures of the settlement currency: the engine's
        :class:`~atjte.engines.arb.venue.Venue` sets ``quote_currency`` to
        the market's quote (USDT / USDC) once the markets are loaded."""
        return okx_margin_block(self.exchange.fetch_balance(), self.quote_currency)

    def get_account(self) -> Account:
        flex = self.flex_account()
        unified = flex.get("_unified") or {}
        totals = {k: v for k, v in (unified.get("total") or {}).items() if v}
        bal = flex.get("balanceValue")
        return Account(
            exchange=self.name,
            currency=self.quote_currency,
            balance=float(bal if bal is not None else totals.get(self.quote_currency, 0.0)),
            equity=flex.get("marginEquity"),
            balances=totals,
            raw={k: v for k, v in flex.items() if k != "_unified"},
        )

    def get_margin(self) -> Margin:
        flex = self.flex_account()
        used, equity = flex.get("initialMargin"), flex.get("marginEquity")
        return Margin(
            used=used,
            free=flex.get("availableMargin"),
            level=(equity / used * 100.0) if (used and equity is not None) else None,
            raw={k: v for k, v in flex.items() if k != "_unified"},
        )
