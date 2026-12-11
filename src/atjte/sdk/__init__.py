"""The STRATEGY SDK: the bases an imported (custom) strategy type subclasses
(:mod:`atjte.custom_types`).

- :mod:`atjte.sdk.cross_exchange` — ``CrossExchangeBot``: a venue leg quoted
  off a hedge leg (MT5 / cTrader / IBKR hedge), every fill hedged at once.
  The arb engine underneath (fills, hedging, reconcile, risk limits,
  sessions, reporting) is the library types' own.
- :mod:`atjte.sdk.single_exchange` — ``SingleExchangeBot``: one venue, no
  hedge.

Import the one your strategy.json's ``base`` names, and only inside the
strategy's entry module: each binds the strategy's settings when imported,
which only :func:`atjte.runtime.run_strategy` sets up. This package itself
imports nothing.
"""
