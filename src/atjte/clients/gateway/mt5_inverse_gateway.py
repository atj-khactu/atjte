"""An INVERSE hedge on MT5 (2026-12-01): an MT5 pair quoted the other way
round from the venue: OKX's spot USDC/EUR (euros per dollar, ~0.86)
hedged on EURUSD (dollars per euro, ~1.16).

``MT5_CLIENT = 'atjte.clients.gateway.MT5InverseGatewayClient'`` with
``MT5_CLIENT_OPTIONS = {..., 'inverse_symbols': ['EURUSD']}``. To the engine
the listed symbols are a SYNTHETIC instrument priced like the venue
(:mod:`.inverse`). The venue settles in the pair's BASE currency (EUR), so
one lot of ``M`` base covers ``M x p`` venue units (100,000 EUR x 1.16 =
116,000 USDC) and the synthetic's profit currency is EUR: ``Q`` lots long
earn ``Q x M x dp`` USD = ``-Q x M x dS / S**2`` USD = ``-Q x M x p x dS``
EUR, a synthetic short of ``Q x M x p`` venue units. Everything else is
:class:`~.mt5_gateway.MT5GatewayClient`'s.
"""
from __future__ import annotations

from .inverse import InverseHedgeMixin
from .mt5_gateway import MT5GatewayClient


class MT5InverseGatewayClient(InverseHedgeMixin, MT5GatewayClient):
    name = "mt5-inverse"
    GATEWAY_LABEL = "MT5 gateway (inverse)"
    INVERSE_POWER = 1
