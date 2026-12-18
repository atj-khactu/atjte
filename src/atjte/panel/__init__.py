"""The Strategy Panel: a browser view of the workspace's
SINGLE-EXCHANGE strategies (the ``single`` engine,
:class:`atjte.engines.single.SingleExchangeEngine`), and the way to add one
from a strategy package.

    atjte panel [--open]             # http://127.0.0.1:8069
    atjte panel --tailscale --allow-user you@example.com

``pip install atjte[panel]`` (aiohttp and aiohttp-jinja2).

It reads only what atjte itself writes in the workspace — each bot's
``bot_state.json`` heartbeat and ``report/`` (:mod:`atjte.reporting`),
the gateways' ``gateway.json`` / ``gateway_state.json`` /
``account_state.json`` / ``markets.json`` — and opens no venue or gateway
connection. Its one write is IMPORTING a strategy package
(:mod:`atjte.panel.importer`: the code into the workspace's type library,
:mod:`atjte.custom_types`, and a new project in DRY RUN). Starting and
stopping bots is not here: run them with ``atjte bot <strategy_dir>`` (or
any supervisor).

- :mod:`.data` — the workspace as the screens show it (pure reads)
- :mod:`.importer` — strategy packages: list, check, import
- :mod:`.prefs` — the panel's own preferences (font size, packages folder)
- :mod:`.packages` — the workspace's strategy packages: listed, copied in
- :mod:`.web` — the server (loopback only): the page and its API
- :mod:`.webapp` / :mod:`.webactions` — what the page reads / changes
"""
