"""The BACKTESTER: the Strategy Panel's templates backtested on bars, with
LAMBDA — an AI assistant (Claude, ported from Lambda by ATJ) — at your side.

    atjte backtester                 # in the terminal
    atjte backtester --web [--open]  # in the browser, http://127.0.0.1:8071
    atjte backtest TEMPLATE --bars ID [--set NAME=V ...] [--sweep NAME=1,2,3]

``pip install atjte[backtester]`` (Textual, textual-serve, the Anthropic SDK).

Compatible with the Strategy Panel BOTH WAYS:

- every template the panel has (the workspace's ``packages/``, its installed
  types) is backtested here with ITS OWN CODE — the same
  :class:`atjte.sdk.single_exchange.SingleExchangeBot` subclass the panel
  runs, its engine base swapped for the simulator in a process of its own
  (:mod:`.harness`, :mod:`.sim`; the live engine's limits applied);
- a backtested run goes back as a template + PRESET (:func:`.library.to_panel`):
  the panel's New Strategy adds it in DRY RUN. The backtester's own built-in
  templates (``templates/``) are ordinary Single-Exchange packages.

Modules:

- :mod:`.sim` — the bar-by-bar simulator and the figures (pure)
- :mod:`.harness` — a template's class in the simulator, in its own process
- :mod:`.library` — the templates, and the way back to the panel
- :mod:`.bars` — bar sets: a gateway (read-only) or a CSV
- :mod:`.notebook` — the backtest files, their layouts and blocks
- :mod:`.actions` — what Lambda can do (a fixed registry: no code)
- :mod:`.agent` — Lambda's tool loop on the Claude API
- :mod:`.app`, :mod:`.run_screen`, :mod:`.charts` — the Textual app
- :mod:`.web` — the browser version (textual-serve, loopback only)

It never starts a bot, never sends an order and opens no venue connection
of its own: candles come through a workspace gateway on a READ-ONLY lease.
"""
