"""An INVERSE hedge on Interactive Brokers: a future quoted the other way
round from the venue (2026-11-30: Hyperliquid's xyz:JPY is USDJPY-style,
~155 yen per dollar; CME's yen futures, MJY and 6J, are dollars per yen,
~0.0065).

``MT5_CLIENT = 'atjte.clients.gateway.IbkrHedgeInverseGatewayClient'`` with
``MT5_CLIENT_OPTIONS = {..., 'inverse_symbols': ['MJYH7']}``. To the engine
the listed hedge symbols are a SYNTHETIC instrument priced like the venue
(:mod:`.inverse`). The venue is a USD perp, so a contract of ``M`` units of
the base currency covers ``M x p**2`` venue units (1,250,000 yen x
0.0065**2 = 52.8 xyz:JPY at 154).

PnL is right to first order: ``Q`` contracts long earn ``Q x M x dp``, and
with ``S = 1/p``, ``dp = -dS / S**2``, so they are a synthetic short of
``Q x M / S**2`` venue units earning ``-units x dS``. Everything else (the
account, margin, the wire, the magic) is the IBKR hedge side's, as
:class:`~.ibkr_hedge_gateway.IbkrHedgeGatewayClient`.
"""
from __future__ import annotations

from .ibkr_hedge_gateway import IbkrHedgeGatewayClient
from .inverse import InverseHedgeMixin


class IbkrHedgeInverseGatewayClient(InverseHedgeMixin, IbkrHedgeGatewayClient):
    name = "ibkr-inverse"
    GATEWAY_LABEL = "IBKR gateway (hedge, inverse)"
    INVERSE_POWER = 2
