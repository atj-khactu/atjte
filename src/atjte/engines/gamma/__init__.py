"""The GAMMA engine (``ENGINE = 'gamma'``): long COMEX gold options (OG) on
the Bollinger fair-basis signal of the GC future, delta-hedged on an MT5
symbol (gamma scalping) — :mod:`.gamma_bot`. The pure parts are
:mod:`.logic` (the book, the delta, the hedge and order pricing),
:mod:`atjte.engines.common.options` (Black-76) and
:mod:`atjte.engines.common.bollinger_signal` (the futures bot's ladder)."""
